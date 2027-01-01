/**
 * Real-time schedule progress & iOS Live Activity (ActivityKit) bridge.
 *
 * - Computes Previous / Current / Up Next + remaining countdown every second.
 * - In Expo Go & Web/Desktop: powers the in-app Dynamic Island / Live Activity bar.
 * - In an Expo iOS Development Build (`npx expo prebuild --platform ios`):
 *   forwards the exact same payload to a native ActivityKit Widget Extension
 *   when registered under `NativeModules.PlexLiveActivity`.
 */

import { NativeModules, Platform } from "react-native";

import type {
  LiveActivitySnapshot,
  TaskGroupModel,
  TaskModel,
} from "../types/plex";

export function flattenTasks(groups: TaskGroupModel[]): TaskModel[] {
  const out: TaskModel[] = [];
  const visit = (tgList: TaskGroupModel[]) => {
    for (const tg of tgList) {
      for (const t of tg.tasks) {
        out.push(t);
        if (t.subtaskgroups && t.subtaskgroups.length > 0) {
          visit(t.subtaskgroups);
        }
      }
    }
  };
  visit(groups);
  return out;
}

export function computeLiveActivity(
  groups: TaskGroupModel[],
  nowMs: number = Date.now()
): LiveActivitySnapshot {
  // Prefer leaf/most-specific tasks when subtasks overlap parent containers
  const all = flattenTasks(groups).filter((t) => t.start && t.end);
  if (all.length === 0) {
    return {
      status: "empty",
      previousTask: null,
      currentTask: null,
      nextTask: null,
      remainingSeconds: 0,
      totalSeconds: 0,
      progress: 0,
      startsInSeconds: 0,
    };
  }

  const timed = all
    .map((task) => ({
      task,
      startMs: Date.parse(task.start as string),
      endMs: Date.parse(task.end as string),
    }))
    .filter((x) => !Number.isNaN(x.startMs) && !Number.isNaN(x.endMs))
    .sort((a, b) => a.startMs - b.startMs || b.task.indentation_level - a.task.indentation_level);

  const activeMatches = timed.filter((x) => x.startMs <= nowMs && nowMs < x.endMs);
  // Pick deepest-indented active task (e.g. "morning hotseat" inside "oncall")
  const active =
    activeMatches.length > 0
      ? activeMatches.sort((a, b) => b.task.indentation_level - a.task.indentation_level)[0]
      : null;

  const previousCandidates = timed.filter((x) => x.endMs <= nowMs);
  const previousTask =
    previousCandidates.length > 0
      ? previousCandidates[previousCandidates.length - 1].task
      : null;

  const nextCandidate = timed.find((x) => x.startMs > nowMs) ?? null;

  if (active) {
    const totalSeconds = Math.max(1, Math.round((active.endMs - active.startMs) / 1000));
    const remainingSeconds = Math.max(0, Math.round((active.endMs - nowMs) / 1000));
    const progress = Math.min(1, Math.max(0, (nowMs - active.startMs) / (active.endMs - active.startMs)));
    return {
      status: "active",
      previousTask,
      currentTask: active.task,
      nextTask: nextCandidate ? nextCandidate.task : null,
      remainingSeconds,
      totalSeconds,
      progress,
      startsInSeconds: nextCandidate
        ? Math.max(0, Math.round((nextCandidate.startMs - nowMs) / 1000))
        : 0,
    };
  }

  if (nextCandidate) {
    return {
      status: "upcoming",
      previousTask,
      currentTask: null,
      nextTask: nextCandidate.task,
      remainingSeconds: 0,
      totalSeconds: 0,
      progress: 0,
      startsInSeconds: Math.max(0, Math.round((nextCandidate.startMs - nowMs) / 1000)),
    };
  }

  return {
    status: "completed",
    previousTask,
    currentTask: null,
    nextTask: null,
    remainingSeconds: 0,
    totalSeconds: 0,
    progress: 1,
    startsInSeconds: 0,
  };
}

export function formatCountdown(totalSeconds: number): string {
  const s = Math.max(0, Math.floor(totalSeconds));
  const hrs = Math.floor(s / 3600);
  const mins = Math.floor((s % 3600) / 60);
  const secs = s % 60;
  if (hrs > 0) {
    return `${hrs}h ${String(mins).padStart(2, "0")}m`;
  }
  return `${String(mins).padStart(2, "0")}:${String(secs).padStart(2, "0")}`;
}

export function formatClockTime(iso: string | null): string {
  if (!iso) return "--:--";
  const d = new Date(iso);
  if (Number.isNaN(d.getTime())) return "--:--";
  return d.toLocaleTimeString([], { hour: "numeric", minute: "2-digit" });
}

export function isNativeActivityKitAvailable(): boolean {
  return Platform.OS === "ios" && Boolean(NativeModules?.PlexLiveActivity);
}

/**
 * Syncs the computed snapshot to iOS ActivityKit when running in an Expo Dev Build
 * with the native PlexLiveActivity widget module linked. Safe no-op in Expo Go / Web.
 */
export function syncNativeLiveActivity(snapshot: LiveActivitySnapshot): void {
  if (!isNativeActivityKitAvailable()) {
    return;
  }
  try {
    NativeModules.PlexLiveActivity.update({
      status: snapshot.status,
      currentTitle: snapshot.currentTask?.name ?? "",
      currentEndIso: snapshot.currentTask?.end ?? "",
      nextTitle: snapshot.nextTask?.name ?? "",
      nextStartIso: snapshot.nextTask?.start ?? "",
      progress: snapshot.progress,
    });
  } catch {
    // Non-fatal in case native activity was dismissed by user on Lock Screen
  }
}
