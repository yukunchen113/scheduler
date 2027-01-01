import { StatusBar } from "expo-status-bar";
import React, { useCallback, useEffect, useMemo, useState } from "react";
import {
  ActivityIndicator,
  Pressable,
  RefreshControl,
  SafeAreaView,
  ScrollView,
  StyleSheet,
  Text,
  useWindowDimensions,
  View,
} from "react-native";

import {
  loadSavedBaseUrl,
  PlexApiError,
  PlexClient,
  saveBaseUrl,
} from "./src/api/plexClient";
import { LiveActivityBanner } from "./src/components/LiveActivityBanner";
import {
  CalendarPushModal,
  GoogleTasksModal,
  NoteModal,
  RawEditorModal,
  SettingsModal,
} from "./src/components/Modals";
import {
  computeLiveActivity,
  formatClockTime,
  syncNativeLiveActivity,
} from "./src/native/liveActivity";
import type {
  CalendarPlanResponse,
  DayResponse,
  GoogleTaskItem,
  TaskGroupModel,
  TaskModel,
} from "./src/types/plex";

function todayStr(): string {
  const d = new Date();
  const y = d.getFullYear();
  const m = String(d.getMonth() + 1).padStart(2, "0");
  const day = String(d.getDate()).padStart(2, "0");
  return `${y}-${m}-${day}`;
}

export default function App() {
  const { width } = useWindowDimensions();
  const isDesktop = width >= 900;

  const [baseUrl, setBaseUrl] = useState<string>("");
  const [urlLoaded, setUrlLoaded] = useState(false);

  const [days, setDays] = useState<string[]>([]);
  const [selectedDay, setSelectedDay] = useState<string>(todayStr());
  const [dayData, setDayData] = useState<DayResponse | null>(null);

  const [loading, setLoading] = useState(false);
  const [refreshing, setRefreshing] = useState(false);
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const [nowMs, setNowMs] = useState<number>(() => Date.now());

  // Modals
  const [settingsOpen, setSettingsOpen] = useState(false);
  const [rawOpen, setRawOpen] = useState(false);
  const [noteTask, setNoteTask] = useState<TaskModel | null>(null);

  const [gtasksOpen, setGtasksOpen] = useState(false);
  const [gtasksLoading, setGtasksLoading] = useState(false);
  const [gtasks, setGtasks] = useState<GoogleTaskItem[]>([]);
  const [gtasksError, setGtasksError] = useState<string | null>(null);

  const [calOpen, setCalOpen] = useState(false);
  const [calLoading, setCalLoading] = useState(false);
  const [calPlan, setCalPlan] = useState<CalendarPlanResponse | null>(null);
  const [calResult, setCalResult] = useState<string | null>(null);
  const [calError, setCalError] = useState<string | null>(null);

  const client = useMemo(() => new PlexClient(baseUrl), [baseUrl]);

  // 1-second ticker for Live Activity countdown & progress bar
  useEffect(() => {
    const id = setInterval(() => setNowMs(Date.now()), 1000);
    return () => clearInterval(id);
  }, []);

  // Load saved Gateway URL on boot
  useEffect(() => {
    loadSavedBaseUrl().then((saved) => {
      setBaseUrl(saved);
      setUrlLoaded(true);
      if (!saved) {
        setSettingsOpen(true);
      }
    });
  }, []);

  const fetchDay = useCallback(
    async (datestr: string) => {
      if (!baseUrl) return;
      setLoading(true);
      setError(null);
      try {
        const res = await client.getDay(datestr);
        setDayData(res);
      } catch (err) {
        const msg = err instanceof Error ? err.message : "Failed to load day";
        setError(msg);
      } finally {
        setLoading(false);
      }
    },
    [baseUrl, client]
  );

  const fetchDaysAndCurrent = useCallback(
    async (preferredDay?: string) => {
      if (!baseUrl) return;
      setLoading(true);
      setError(null);
      try {
        const list = await client.listDays();
        const available = list.days || [];
        setDays(available);
        const today = todayStr();
        const closestDay = (() => {
          if (available.includes(today)) return today;
          if (available.length === 0) return today;
          const todayMs = Date.parse(today);
          return [...available].sort(
            (a, b) => Math.abs(Date.parse(a) - todayMs) - Math.abs(Date.parse(b) - todayMs)
          )[0];
        })();
        const target =
          preferredDay ||
          (available.includes(selectedDay) ? selectedDay : closestDay);
        setSelectedDay(target);
        const res = await client.getDay(target);
        setDayData(res);
      } catch (err) {
        if (err instanceof PlexApiError && err.code === "unconfigured") {
          setSettingsOpen(true);
        }
        setError(err instanceof Error ? err.message : "Connection failed");
      } finally {
        setLoading(false);
        setRefreshing(false);
      }
    },
    [baseUrl, client, selectedDay]
  );

  useEffect(() => {
    if (urlLoaded && baseUrl) {
      fetchDaysAndCurrent();
    }
  }, [urlLoaded, baseUrl]);

  const liveSnapshot = useMemo(
    () => computeLiveActivity(dayData?.taskgroups ?? [], nowMs),
    [dayData, nowMs]
  );

  useEffect(() => {
    syncNativeLiveActivity(liveSnapshot);
  }, [liveSnapshot]);

  const handleSelectDay = (d: string) => {
    setSelectedDay(d);
    fetchDay(d);
  };

  const handleDiffTask = async (uuid: string, delta: number) => {
    if (!baseUrl || busy) return;
    setBusy(true);
    setError(null);
    try {
      const updated = await client.diffTask(selectedDay, uuid, delta, "end_diff");
      setDayData(updated);
    } catch (err) {
      setError(err instanceof Error ? err.message : "Failed to update duration");
    } finally {
      setBusy(false);
    }
  };

  const handleSaveRaw = async (raw: string, process: boolean) => {
    setBusy(true);
    setError(null);
    try {
      const updated = await client.saveDay(selectedDay, raw, process);
      setDayData(updated);
      setRawOpen(false);
      if (!days.includes(selectedDay)) {
        setDays([selectedDay, ...days]);
      }
    } catch (err) {
      setError(err instanceof Error ? err.message : "Failed to save schedule");
    } finally {
      setBusy(false);
    }
  };

  const handleSaveNote = async (
    uuid: string,
    note: string,
    mode: "replace" | "append"
  ) => {
    setBusy(true);
    setError(null);
    try {
      const updated = await client.addNote(selectedDay, uuid, note, mode);
      setDayData(updated);
      setNoteTask(null);
    } catch (err) {
      setError(err instanceof Error ? err.message : "Failed to save note");
    } finally {
      setBusy(false);
    }
  };

  const openGoogleTasks = async () => {
    setGtasksOpen(true);
    setGtasksLoading(true);
    setGtasksError(null);
    try {
      const res = await client.listGoogleTasks();
      setGtasks(res.tasks || []);
    } catch (err) {
      setGtasksError(
        err instanceof Error ? err.message : "Failed to fetch Google Tasks"
      );
    } finally {
      setGtasksLoading(false);
    }
  };

  const openCalendarPush = async () => {
    setCalOpen(true);
    setCalLoading(true);
    setCalPlan(null);
    setCalResult(null);
    setCalError(null);
    try {
      const plan = await client.planCalendarPush(selectedDay);
      setCalPlan(plan);
    } catch (err) {
      setCalError(
        err instanceof Error ? err.message : "Failed to plan calendar push"
      );
    } finally {
      setCalLoading(false);
    }
  };

  const confirmCalendarPush = async (planId: string, digest: string) => {
    setCalLoading(true);
    setCalError(null);
    try {
      await client.commitCalendarPush(selectedDay, planId, digest);
      setCalResult(`Calendar push committed for ${selectedDay}.`);
    } catch (err) {
      setCalError(
        err instanceof Error ? err.message : "Failed to commit calendar push"
      );
    } finally {
      setCalLoading(false);
    }
  };

  const handleSaveUrl = async (newUrl: string) => {
    const saved = await saveBaseUrl(newUrl);
    setBaseUrl(saved);
  };

  const renderTask = (task: TaskModel, depth = 0, idx = 0) => {
    const isActive =
      liveSnapshot.currentTask?.uuid &&
      task.uuid &&
      liveSnapshot.currentTask.uuid === task.uuid;

    return (
      <View
        key={`${task.uuid ?? task.name}-${depth}-${idx}`}
        style={[
          styles.taskCard,
          depth > 0 && { marginLeft: Math.min(depth * 18, 54), backgroundColor: "#0B1220" },
          isActive && styles.taskCardActive,
        ]}
      >
        <View style={styles.taskHeader}>
          <View style={{ flex: 1 }}>
            <Text style={styles.taskName}>{task.name}</Text>
            <Text style={styles.taskTime}>
              {formatClockTime(task.start)} – {formatClockTime(task.end)}
              {task.time ? `  ·  ${task.time}m` : ""}
              {task.end_diff
                ? `  (${task.end_diff > 0 ? "+" : ""}${task.end_diff}m)`
                : ""}
            </Text>
          </View>
          {isActive && (
            <View style={styles.nowPill}>
              <Text style={styles.nowPillText}>NOW</Text>
            </View>
          )}
        </View>

        {task.notes && task.notes.length > 0 && (
          <View style={styles.notesBlock}>
            {task.notes.map((n, ni) => (
              <Text key={ni} style={styles.noteLine}>
                • {n}
              </Text>
            ))}
          </View>
        )}

        {task.uuid && (
          <View style={styles.taskActions}>
            {[-15, -5, 5, 15].map((delta) => (
              <Pressable
                key={delta}
                disabled={busy}
                onPress={() => handleDiffTask(task.uuid!, delta)}
                style={styles.miniBtn}
              >
                <Text style={styles.miniBtnText}>
                  {delta > 0 ? `+${delta}` : `${delta}`}
                </Text>
              </Pressable>
            ))}
            <Pressable
              disabled={busy}
              onPress={() => setNoteTask(task)}
              style={[styles.miniBtn, styles.noteBtn]}
            >
              <Text style={styles.noteBtnText}>Notes</Text>
            </Pressable>
          </View>
        )}

        {task.subtaskgroups && task.subtaskgroups.length > 0 && (
          <View style={styles.subtaskContainer}>
            {task.subtaskgroups.map((sg, sgi) =>
              sg.tasks.map((st, sti) => renderTask(st, depth + 1, sgi * 100 + sti))
            )}
          </View>
        )}
      </View>
    );
  };

  const renderGroup = (tg: TaskGroupModel, idx: number) => (
    <View key={idx} style={styles.groupBlock}>
      <Text style={styles.groupHeader}>
        {formatClockTime(tg.start)} – {formatClockTime(tg.end)}
      </Text>
      {tg.tasks.map((t, ti) => renderTask(t, 0, ti))}
    </View>
  );

  const sidebarContent = (
    <View style={isDesktop ? styles.sidebar : undefined}>
      <LiveActivityBanner
        snapshot={liveSnapshot}
        busy={busy}
        onQuickDiff={handleDiffTask}
      />

      <View style={styles.toolbar}>
        <Pressable onPress={() => setRawOpen(true)} style={styles.toolBtn}>
          <Text style={styles.toolBtnText}>Edit Raw</Text>
        </Pressable>
        <Pressable onPress={openGoogleTasks} style={styles.toolBtn}>
          <Text style={styles.toolBtnText}>Google Tasks</Text>
        </Pressable>
        <Pressable onPress={openCalendarPush} style={styles.toolBtn}>
          <Text style={styles.toolBtnText}>Push Cal</Text>
        </Pressable>
        <Pressable onPress={() => setSettingsOpen(true)} style={styles.toolBtn}>
          <Text style={styles.toolBtnText}>Gateway</Text>
        </Pressable>
      </View>

      <Text style={styles.sectionLabel}>SCHEDULED DAYS</Text>
      <ScrollView
        horizontal={!isDesktop}
        showsHorizontalScrollIndicator={false}
        style={isDesktop ? styles.dayListDesktop : styles.dayListMobile}
      >
        {(days.length > 0 ? days : [selectedDay]).slice(0, 20).map((d) => {
          const active = d === selectedDay;
          return (
            <Pressable
              key={d}
              onPress={() => handleSelectDay(d)}
              style={[
                styles.dayChip,
                active && styles.dayChipActive,
                isDesktop && styles.dayChipDesktop,
              ]}
            >
              <Text style={[styles.dayChipText, active && styles.dayChipTextActive]}>
                {d}
              </Text>
            </Pressable>
          );
        })}
      </ScrollView>
    </View>
  );

  return (
    <SafeAreaView style={styles.safe}>
      <StatusBar style="light" />
      <View style={styles.topBar}>
        <View>
          <Text style={styles.brand}>Plex</Text>
          <Text style={styles.subtitle} numberOfLines={1}>
            {baseUrl || "Not connected — tap Gateway"}
          </Text>
        </View>
        <Pressable
          onPress={() => fetchDaysAndCurrent(selectedDay)}
          style={styles.refreshBtn}
        >
          <Text style={styles.refreshBtnText}>Refresh</Text>
        </Pressable>
      </View>

      {error && (
        <View style={styles.errorBanner}>
          <Text style={styles.errorBannerText}>{error}</Text>
        </View>
      )}

      <View style={[styles.body, isDesktop && styles.bodyDesktop]}>
        {isDesktop && sidebarContent}

        <ScrollView
          style={styles.timelineScroll}
          contentContainerStyle={styles.timelineContent}
          refreshControl={
            <RefreshControl
              refreshing={refreshing}
              onRefresh={() => {
                setRefreshing(true);
                fetchDaysAndCurrent(selectedDay);
              }}
              tintColor="#818CF8"
            />
          }
        >
          {!isDesktop && sidebarContent}

          <View style={styles.dayHeadingRow}>
            <Text style={styles.dayHeading}>{selectedDay}</Text>
            {loading && <ActivityIndicator color="#818CF8" size="small" />}
          </View>

          {!dayData || dayData.taskgroups.length === 0 ? (
            <View style={styles.emptyCard}>
              <Text style={styles.emptyTitle}>
                {dayData && !dayData.exists
                  ? `No schedule yet for ${selectedDay}`
                  : "No timed tasks"}
              </Text>
              <Text style={styles.emptySub}>
                Tap Edit Raw to create or update this day&apos;s schedule.
              </Text>
            </View>
          ) : (
            dayData.taskgroups.map((tg, idx) => renderGroup(tg, idx))
          )}
        </ScrollView>
      </View>

      <RawEditorModal
        visible={rawOpen}
        datestr={selectedDay}
        initialRaw={dayData?.raw ?? ""}
        saving={busy}
        onSave={handleSaveRaw}
        onClose={() => setRawOpen(false)}
      />

      <NoteModal
        visible={noteTask !== null}
        task={noteTask}
        saving={busy}
        onSave={handleSaveNote}
        onClose={() => setNoteTask(null)}
      />

      <GoogleTasksModal
        visible={gtasksOpen}
        loading={gtasksLoading}
        tasks={gtasks}
        error={gtasksError}
        onRefresh={openGoogleTasks}
        onClose={() => setGtasksOpen(false)}
      />

      <CalendarPushModal
        visible={calOpen}
        datestr={selectedDay}
        loading={calLoading}
        plan={calPlan}
        result={calResult}
        error={calError}
        onConfirm={confirmCalendarPush}
        onClose={() => setCalOpen(false)}
      />

      <SettingsModal
        visible={settingsOpen}
        currentUrl={baseUrl}
        onSaveUrl={handleSaveUrl}
        onClose={() => setSettingsOpen(false)}
      />
    </SafeAreaView>
  );
}

const styles = StyleSheet.create({
  safe: {
    flex: 1,
    backgroundColor: "#020617",
  },
  topBar: {
    flexDirection: "row",
    justifyContent: "space-between",
    alignItems: "center",
    paddingHorizontal: 18,
    paddingVertical: 12,
    borderBottomWidth: 1,
    borderBottomColor: "#0F172A",
  },
  brand: {
    color: "#F8FAFC",
    fontSize: 22,
    fontWeight: "800",
    letterSpacing: -0.5,
  },
  subtitle: {
    color: "#64748B",
    fontSize: 12,
    maxWidth: 260,
  },
  refreshBtn: {
    backgroundColor: "#1E293B",
    paddingHorizontal: 12,
    paddingVertical: 7,
    borderRadius: 10,
  },
  refreshBtnText: {
    color: "#E2E8F0",
    fontSize: 12,
    fontWeight: "600",
  },
  errorBanner: {
    backgroundColor: "#450A0A",
    borderBottomWidth: 1,
    borderBottomColor: "#7F1D1D",
    paddingHorizontal: 16,
    paddingVertical: 10,
  },
  errorBannerText: {
    color: "#FECACA",
    fontSize: 13,
  },
  body: {
    flex: 1,
  },
  bodyDesktop: {
    flexDirection: "row",
    maxWidth: 1280,
    width: "100%",
    alignSelf: "center",
  },
  sidebar: {
    width: 360,
    padding: 16,
    borderRightWidth: 1,
    borderRightColor: "#0F172A",
  },
  timelineScroll: {
    flex: 1,
  },
  timelineContent: {
    padding: 16,
    paddingBottom: 48,
  },
  toolbar: {
    flexDirection: "row",
    flexWrap: "wrap",
    gap: 8,
    marginBottom: 14,
  },
  toolBtn: {
    backgroundColor: "#0F172A",
    borderWidth: 1,
    borderColor: "#1E293B",
    paddingHorizontal: 12,
    paddingVertical: 8,
    borderRadius: 10,
  },
  toolBtnText: {
    color: "#CBD5E1",
    fontSize: 12,
    fontWeight: "600",
  },
  sectionLabel: {
    color: "#64748B",
    fontSize: 11,
    fontWeight: "700",
    letterSpacing: 1,
    marginBottom: 8,
  },
  dayListMobile: {
    marginBottom: 16,
  },
  dayListDesktop: {
    maxHeight: 420,
  },
  dayChip: {
    backgroundColor: "#0F172A",
    borderWidth: 1,
    borderColor: "#1E293B",
    paddingHorizontal: 12,
    paddingVertical: 8,
    borderRadius: 10,
    marginRight: 8,
  },
  dayChipDesktop: {
    marginRight: 0,
    marginBottom: 6,
  },
  dayChipActive: {
    backgroundColor: "#312E81",
    borderColor: "#6366F1",
  },
  dayChipText: {
    color: "#94A3B8",
    fontSize: 13,
    fontWeight: "600",
  },
  dayChipTextActive: {
    color: "#FFFFFF",
  },
  dayHeadingRow: {
    flexDirection: "row",
    alignItems: "center",
    gap: 10,
    marginBottom: 12,
  },
  dayHeading: {
    color: "#F8FAFC",
    fontSize: 20,
    fontWeight: "700",
  },
  groupBlock: {
    marginBottom: 18,
  },
  groupHeader: {
    color: "#818CF8",
    fontSize: 12,
    fontWeight: "700",
    letterSpacing: 0.6,
    marginBottom: 8,
  },
  taskCard: {
    backgroundColor: "#0F172A",
    borderRadius: 14,
    borderWidth: 1,
    borderColor: "#1E293B",
    padding: 14,
    marginBottom: 8,
  },
  taskCardActive: {
    borderColor: "#6366F1",
    backgroundColor: "#131C31",
  },
  taskHeader: {
    flexDirection: "row",
    alignItems: "flex-start",
    justifyContent: "space-between",
    gap: 8,
  },
  taskName: {
    color: "#F8FAFC",
    fontSize: 15,
    fontWeight: "600",
  },
  taskTime: {
    color: "#94A3B8",
    fontSize: 12,
    marginTop: 3,
  },
  nowPill: {
    backgroundColor: "#065F46",
    paddingHorizontal: 8,
    paddingVertical: 3,
    borderRadius: 999,
  },
  nowPillText: {
    color: "#6EE7B7",
    fontSize: 10,
    fontWeight: "800",
    letterSpacing: 0.8,
  },
  notesBlock: {
    marginTop: 8,
    paddingTop: 8,
    borderTopWidth: 1,
    borderTopColor: "#1E293B",
  },
  noteLine: {
    color: "#CBD5E1",
    fontSize: 12,
    lineHeight: 18,
  },
  taskActions: {
    flexDirection: "row",
    flexWrap: "wrap",
    gap: 6,
    marginTop: 10,
  },
  miniBtn: {
    backgroundColor: "#1E293B",
    paddingHorizontal: 10,
    paddingVertical: 5,
    borderRadius: 8,
  },
  miniBtnText: {
    color: "#CBD5E1",
    fontSize: 12,
    fontWeight: "600",
  },
  noteBtn: {
    backgroundColor: "#1E1B4B",
    marginLeft: "auto",
  },
  noteBtnText: {
    color: "#A5B4FC",
    fontSize: 12,
    fontWeight: "600",
  },
  subtaskContainer: {
    marginTop: 10,
  },
  emptyCard: {
    backgroundColor: "#0F172A",
    borderRadius: 14,
    borderWidth: 1,
    borderColor: "#1E293B",
    padding: 24,
    alignItems: "center",
  },
  emptyTitle: {
    color: "#E2E8F0",
    fontSize: 15,
    fontWeight: "600",
    marginBottom: 4,
  },
  emptySub: {
    color: "#64748B",
    fontSize: 13,
  },
});
