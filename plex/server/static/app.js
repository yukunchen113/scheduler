(() => {
  "use strict";

  const state = {
    datestr: localIsoDate(new Date()),
    dayData: null,
    activeTasks: [],
    pendingPlan: null,
  };

  const els = {
    loginView: document.getElementById("login-view"),
    appView: document.getElementById("app-view"),
    loginForm: document.getElementById("login-form"),
    tokenInput: document.getElementById("token-input"),
    loginError: document.getElementById("login-error"),
    datePicker: document.getElementById("date-picker"),
    prevDay: document.getElementById("prev-day"),
    nextDay: document.getElementById("next-day"),
    todayBtn: document.getElementById("today-btn"),
    pullTasksBtn: document.getElementById("pull-tasks-btn"),
    pushCalBtn: document.getElementById("push-cal-btn"),
    logoutBtn: document.getElementById("logout-btn"),
    statusBanner: document.getElementById("status-banner"),
    approvalPanel: document.getElementById("approval-panel"),
    approvalSummary: document.getElementById("approval-summary"),
    approvalDigest: document.getElementById("approval-digest"),
    approvalPreview: document.getElementById("approval-preview"),
    confirmApprovalBtn: document.getElementById("confirm-approval-btn"),
    cancelApprovalBtn: document.getElementById("cancel-approval-btn"),
    nowCard: document.getElementById("now-card"),
    nowTitle: document.getElementById("now-title"),
    nowCountdown: document.getElementById("now-countdown"),
    nowRange: document.getElementById("now-range"),
    timelineContainer: document.getElementById("timeline-container"),
    rawEditor: document.getElementById("raw-editor"),
    saveRawBtn: document.getElementById("save-raw-btn"),
    reloadDayBtn: document.getElementById("reload-day-btn"),
    gtasksPanel: document.getElementById("google-tasks-panel"),
    gtasksList: document.getElementById("google-tasks-list"),
    closeGtasks: document.getElementById("close-gtasks"),
  };

  function localIsoDate(d) {
    const pad = (n) => String(n).padStart(2, "0");
    return `${d.getFullYear()}-${pad(d.getMonth() + 1)}-${pad(d.getDate())}`;
  }

  function shiftDate(datestr, days) {
    const [y, m, d] = datestr.split("-").map(Number);
    const dt = new Date(y, m - 1, d + days);
    return localIsoDate(dt);
  }

  function fmtTime(iso) {
    if (!iso) return "";
    const d = new Date(iso);
    return d.toLocaleTimeString([], { hour: "2-digit", minute: "2-digit", hour12: false });
  }

  function showStatus(msg, kind = "ok") {
    els.statusBanner.textContent = msg;
    els.statusBanner.className = `banner ${kind}`;
    els.statusBanner.classList.remove("hidden");
    clearTimeout(showStatus._t);
    showStatus._t = setTimeout(() => els.statusBanner.classList.add("hidden"), 4500);
  }

  async function api(method, path, body) {
    const headers = {};
    if (method !== "GET") {
      headers["X-Plex-CSRF"] = "1";
    }
    if (body !== undefined) {
      headers["Content-Type"] = "application/json";
    }
    const resp = await fetch(path, {
      method,
      credentials: "same-origin",
      headers,
      body: body !== undefined ? JSON.stringify(body) : undefined,
    });
    const data = await resp.json().catch(() => ({}));
    if (resp.status === 401 && path !== "/auth/login") {
      showLogin();
      throw new Error("Session expired — please sign in again.");
    }
    if (!resp.ok) {
      const errMsg = data?.error?.message || `HTTP ${resp.status}`;
      throw new Error(errMsg);
    }
    return data;
  }

  function showLogin() {
    els.appView.classList.add("hidden");
    els.loginView.classList.remove("hidden");
  }

  function showApp() {
    els.loginView.classList.add("hidden");
    els.appView.classList.remove("hidden");
  }

  function flattenTasks(taskgroups) {
    const out = [];
    for (const tg of taskgroups || []) {
      for (const t of tg.tasks || []) {
        out.push(t);
        out.push(...flattenTasks(t.subtaskgroups || []));
      }
    }
    return out;
  }

  function updateNowCard() {
    const now = Date.now();
    const active = state.activeTasks.filter((t) => {
      if (!t.start || !t.end) return false;
      const s = new Date(t.start).getTime();
      const e = new Date(t.end).getTime();
      return s <= now && now < e;
    });
    active.sort((a, b) => (b.indentation_level || 0) - (a.indentation_level || 0));
    const current = active[0];
    if (!current) {
      els.nowCard.classList.add("hidden");
      return;
    }
    const remSec = Math.max(0, Math.floor((new Date(current.end).getTime() - now) / 1000));
    const mins = Math.floor(remSec / 60);
    const secs = remSec % 60;
    els.nowTitle.textContent = current.name;
    els.nowCountdown.textContent = `${mins}m ${String(secs).padStart(2, "0")}s left`;
    els.nowRange.textContent = `${fmtTime(current.start)} – ${fmtTime(current.end)} (${current.time}m)`;
    els.nowCard.classList.remove("hidden");
  }

  function renderTask(task, isSubtask) {
    const now = Date.now();
    const isNow =
      task.start &&
      task.end &&
      new Date(task.start).getTime() <= now &&
      now < new Date(task.end).getTime();

    const card = document.createElement("div");
    card.className = `task-card${isSubtask ? " subtask" : ""}${isNow ? " active-now" : ""}`;

    const row = document.createElement("div");
    row.className = "task-row";

    const timeEl = document.createElement("span");
    timeEl.className = "task-time";
    timeEl.textContent = `${fmtTime(task.start)}-${fmtTime(task.end)}`;

    const nameEl = document.createElement("span");
    nameEl.className = "task-name";
    nameEl.textContent = task.name;

    const meta = document.createElement("div");
    meta.className = "task-meta";

    const durBadge = document.createElement("span");
    durBadge.className = "badge";
    durBadge.textContent = `${task.time}m`;
    meta.appendChild(durBadge);

    if (task.end_diff) {
      const diffBadge = document.createElement("span");
      diffBadge.className = `badge ${task.end_diff > 0 ? "diff-pos" : "diff-neg"}`;
      diffBadge.textContent = `${task.end_diff > 0 ? "+" : ""}${task.end_diff}m`;
      meta.appendChild(diffBadge);
    }

    const minusBtn = document.createElement("button");
    minusBtn.className = "btn small";
    minusBtn.textContent = "-10m";
    minusBtn.addEventListener("click", () => adjustDiff(task.uuid, -10));

    const plusBtn = document.createElement("button");
    plusBtn.className = "btn small";
    plusBtn.textContent = "+10m";
    plusBtn.addEventListener("click", () => adjustDiff(task.uuid, 10));

    const noteBtn = document.createElement("button");
    noteBtn.className = "btn small";
    noteBtn.textContent = task.notes && task.notes.length ? "Edit Note" : "+ Note";

    meta.append(minusBtn, plusBtn, noteBtn);
    row.append(timeEl, nameEl, meta);
    card.appendChild(row);

    if (task.notes && task.notes.length) {
      const notesEl = document.createElement("div");
      notesEl.className = "task-notes";
      notesEl.textContent = task.notes.join("\n");
      card.appendChild(notesEl);
    }

    const noteEditor = document.createElement("div");
    noteEditor.className = "note-editor hidden";
    const ta = document.createElement("textarea");
    ta.value = (task.notes || []).join("\n");
    ta.placeholder = "Add task or retro note...";
    const saveRow = document.createElement("div");
    saveRow.className = "actions";
    const saveNoteBtn = document.createElement("button");
    saveNoteBtn.className = "btn small primary";
    saveNoteBtn.textContent = "Save Note";
    const cancelNoteBtn = document.createElement("button");
    cancelNoteBtn.className = "btn small";
    cancelNoteBtn.textContent = "Cancel";
    saveRow.append(saveNoteBtn, cancelNoteBtn);
    noteEditor.append(ta, saveRow);
    card.appendChild(noteEditor);

    noteBtn.addEventListener("click", () => noteEditor.classList.toggle("hidden"));
    cancelNoteBtn.addEventListener("click", () => noteEditor.classList.add("hidden"));
    saveNoteBtn.addEventListener("click", async () => {
      try {
        const updated = await api("POST", `/api/v1/days/${state.datestr}/note`, {
          uuid: task.uuid,
          note: ta.value,
          mode: "replace",
        });
        applyDayData(updated);
        showStatus("Note saved.");
      } catch (err) {
        showStatus(err.message, "err");
      }
    });

    const wrapper = document.createElement("div");
    wrapper.appendChild(card);

    for (const subtg of task.subtaskgroups || []) {
      for (const st of subtg.tasks || []) {
        wrapper.appendChild(renderTask(st, true));
      }
    }
    return wrapper;
  }

  function applyDayData(data) {
    state.dayData = data;
    state.activeTasks = flattenTasks(data.taskgroups || []);
    els.rawEditor.value = data.raw || "";
    els.timelineContainer.textContent = "";

    if (!data.exists || !(data.taskgroups || []).length) {
      const empty = document.createElement("div");
      empty.className = "panel muted";
      empty.textContent = `No tasks scheduled for ${data.datestr}. Switch to "Raw .ans" to add timings.`;
      els.timelineContainer.appendChild(empty);
    } else {
      for (const tg of data.taskgroups) {
        const groupEl = document.createElement("div");
        groupEl.className = "taskgroup";
        for (const t of tg.tasks || []) {
          groupEl.appendChild(renderTask(t, false));
        }
        els.timelineContainer.appendChild(groupEl);
      }
    }
    updateNowCard();
  }

  async function loadDay(datestr) {
    state.datestr = datestr;
    state.pendingPlan = null;
    els.approvalPanel.classList.add("hidden");
    els.datePicker.value = datestr;
    try {
      const data = await api("GET", `/api/v1/days/${datestr}`);
      applyDayData(data);
    } catch (err) {
      showStatus(err.message, "err");
    }
  }

  async function adjustDiff(uuid, delta) {
    try {
      const updated = await api("POST", `/api/v1/days/${state.datestr}/diff`, {
        uuid,
        field: "end_diff",
        delta,
      });
      applyDayData(updated);
      showStatus(`Updated duration (${delta > 0 ? "+" : ""}${delta}m).`);
    } catch (err) {
      showStatus(err.message, "err");
    }
  }

  async function loadGoogleTasks() {
    try {
      const data = await api("GET", "/api/v1/tasks/google");
      els.gtasksList.textContent = "";
      const tasks = data.tasks || [];
      if (!tasks.length) {
        const li = document.createElement("li");
        li.className = "muted";
        li.textContent = "No open tasks in Google Tasks 'plex' list.";
        els.gtasksList.appendChild(li);
      } else {
        for (const t of tasks) {
          const li = document.createElement("li");
          const span = document.createElement("span");
          span.textContent = t.title;
          const addBtn = document.createElement("button");
          addBtn.className = "btn small";
          addBtn.textContent = "+ Add [30]";
          addBtn.addEventListener("click", async () => {
            const currentRaw = els.rawEditor.value;
            const splitIdx = currentRaw.indexOf("-------------");
            const line = `${t.title} [30]\n`;
            const nextRaw =
              splitIdx >= 0
                ? currentRaw.slice(0, splitIdx) + line + currentRaw.slice(splitIdx)
                : currentRaw + (currentRaw.endsWith("\n") || !currentRaw ? "" : "\n") + line;
            try {
              const updated = await api("PUT", `/api/v1/days/${state.datestr}`, {
                raw: nextRaw,
                process: true,
              });
              applyDayData(updated);
              showStatus(`Added "${t.title}" to ${state.datestr}.`);
            } catch (err) {
              showStatus(err.message, "err");
            }
          });
          li.append(span, addBtn);
          els.gtasksList.appendChild(li);
        }
      }
      els.gtasksPanel.classList.remove("hidden");
    } catch (err) {
      showStatus(err.message, "err");
    }
  }

  // Tabs
  document.querySelectorAll(".tab").forEach((btn) => {
    btn.addEventListener("click", () => {
      document.querySelectorAll(".tab").forEach((b) => b.classList.remove("active"));
      document.querySelectorAll(".tab-panel").forEach((p) => p.classList.add("hidden"));
      btn.classList.add("active");
      const name = btn.getAttribute("data-tab");
      document.getElementById(`tab-${name}`).classList.remove("hidden");
    });
  });

  // Event bindings
  els.loginForm.addEventListener("submit", async (e) => {
    e.preventDefault();
    els.loginError.classList.add("hidden");
    try {
      await api("POST", "/auth/login", { token: els.tokenInput.value.trim() });
      els.tokenInput.value = "";
      showApp();
      await loadDay(state.datestr);
    } catch (err) {
      els.loginError.textContent = err.message;
      els.loginError.classList.remove("hidden");
    }
  });

  els.logoutBtn.addEventListener("click", async () => {
    try {
      await api("POST", "/auth/logout", {});
    } finally {
      showLogin();
    }
  });

  els.prevDay.addEventListener("click", () => loadDay(shiftDate(state.datestr, -1)));
  els.nextDay.addEventListener("click", () => loadDay(shiftDate(state.datestr, 1)));
  els.todayBtn.addEventListener("click", () => loadDay(localIsoDate(new Date())));
  els.datePicker.addEventListener("change", () => {
    if (els.datePicker.value) loadDay(els.datePicker.value);
  });

  els.saveRawBtn.addEventListener("click", async () => {
    try {
      const updated = await api("PUT", `/api/v1/days/${state.datestr}`, {
        raw: els.rawEditor.value,
        process: true,
      });
      applyDayData(updated);
      showStatus("Saved and recalculated schedule.");
    } catch (err) {
      showStatus(err.message, "err");
    }
  });
  els.reloadDayBtn.addEventListener("click", () => loadDay(state.datestr));
  els.pullTasksBtn.addEventListener("click", loadGoogleTasks);
  els.closeGtasks.addEventListener("click", () => els.gtasksPanel.classList.add("hidden"));

  // Two-step digest approval for Google Calendar push (S32)
  els.pushCalBtn.addEventListener("click", async () => {
    try {
      const plan = await api("POST", `/api/v1/days/${state.datestr}/calendar/plan`, {});
      state.pendingPlan = plan;
      els.approvalSummary.textContent =
        `Sync ${plan.task_count} event(s) to Google Calendar for ${plan.datestr}?`;
      els.approvalDigest.textContent = `SHA-256 Digest: ${plan.digest.slice(0, 24)}…`;
      els.approvalPreview.textContent = "";
      for (const item of plan.preview || []) {
        const li = document.createElement("li");
        li.textContent = `${fmtTime(item.start)}-${fmtTime(item.end)}  ${item.name}`;
        els.approvalPreview.appendChild(li);
      }
      els.approvalPanel.classList.remove("hidden");
    } catch (err) {
      showStatus(err.message, "err");
    }
  });

  els.cancelApprovalBtn.addEventListener("click", () => {
    state.pendingPlan = null;
    els.approvalPanel.classList.add("hidden");
  });

  els.confirmApprovalBtn.addEventListener("click", async () => {
    if (!state.pendingPlan) return;
    const { plan_id, digest, datestr } = state.pendingPlan;
    try {
      const res = await api("POST", `/api/v1/days/${datestr}/calendar/commit`, {
        plan_id,
        digest,
      });
      state.pendingPlan = null;
      els.approvalPanel.classList.add("hidden");
      showStatus(`Committed ${res.synced_count} events to Google Calendar.`);
    } catch (err) {
      showStatus(err.message, "err");
    }
  });

  // Boot
  (async () => {
    try {
      const status = await api("GET", "/auth/status");
      if (status.authenticated) {
        showApp();
        await loadDay(state.datestr);
      } else {
        showLogin();
      }
    } catch {
      showLogin();
    }
    setInterval(updateNowCard, 1000);
  })();
})();
