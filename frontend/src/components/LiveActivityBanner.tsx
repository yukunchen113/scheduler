import React from "react";
import { Pressable, StyleSheet, Text, View } from "react-native";

import {
  formatClockTime,
  formatCountdown,
  isNativeActivityKitAvailable,
} from "../native/liveActivity";
import type { LiveActivitySnapshot } from "../types/plex";

interface Props {
  snapshot: LiveActivitySnapshot;
  busy: boolean;
  onQuickDiff: (uuid: string, delta: number) => void;
}

export const LiveActivityBanner: React.FC<Props> = ({
  snapshot,
  busy,
  onQuickDiff,
}) => {
  const nativeActive = isNativeActivityKitAvailable();

  return (
    <View style={styles.capsule}>
      <View style={styles.topRow}>
        <View style={styles.badgeRow}>
          <View
            style={[
              styles.dot,
              snapshot.status === "active"
                ? styles.dotLive
                : snapshot.status === "upcoming"
                  ? styles.dotUpcoming
                  : styles.dotIdle,
            ]}
          />
          <Text style={styles.badgeText}>
            {snapshot.status === "active"
              ? "LIVE ACTIVITY"
              : snapshot.status === "upcoming"
                ? "UP NEXT"
                : snapshot.status === "completed"
                  ? "DAY COMPLETE"
                  : "NO SCHEDULE"}
          </Text>
          <Text style={styles.modeChip}>
            {nativeActive ? "ActivityKit" : "Expo Preview"}
          </Text>
        </View>

        {snapshot.status === "active" && (
          <Text style={styles.timer}>
            {formatCountdown(snapshot.remainingSeconds)} left
          </Text>
        )}
        {snapshot.status === "upcoming" && (
          <Text style={styles.timer}>
            in {formatCountdown(snapshot.startsInSeconds)}
          </Text>
        )}
      </View>

      {snapshot.status === "active" && snapshot.currentTask && (
        <>
          <Text style={styles.currentTitle} numberOfLines={1}>
            {snapshot.currentTask.name}
          </Text>
          <Text style={styles.timeMeta}>
            {formatClockTime(snapshot.currentTask.start)} –{" "}
            {formatClockTime(snapshot.currentTask.end)}
            {snapshot.currentTask.end_diff
              ? `  (${snapshot.currentTask.end_diff > 0 ? "+" : ""}${snapshot.currentTask.end_diff}m)`
              : ""}
          </Text>

          <View style={styles.progressTrack}>
            <View
              style={[
                styles.progressFill,
                { width: `${Math.round(snapshot.progress * 100)}%` },
              ]}
            />
          </View>

          {snapshot.currentTask.uuid && (
            <View style={styles.quickActions}>
              {[-5, 5, 15].map((delta) => (
                <Pressable
                  key={delta}
                  disabled={busy}
                  onPress={() => onQuickDiff(snapshot.currentTask!.uuid!, delta)}
                  style={({ pressed }) => [
                    styles.diffChip,
                    pressed && styles.diffChipPressed,
                    busy && styles.disabled,
                  ]}
                >
                  <Text style={styles.diffChipText}>
                    {delta > 0 ? `+${delta}m` : `${delta}m`}
                  </Text>
                </Pressable>
              ))}
            </View>
          )}
        </>
      )}

      {snapshot.status === "upcoming" && snapshot.nextTask && (
        <>
          <Text style={styles.currentTitle} numberOfLines={1}>
            {snapshot.nextTask.name}
          </Text>
          <Text style={styles.timeMeta}>
            Starts at {formatClockTime(snapshot.nextTask.start)}
          </Text>
        </>
      )}

      {(snapshot.previousTask || (snapshot.status === "active" && snapshot.nextTask)) && (
        <View style={styles.footerRow}>
          <Text style={styles.footerItem} numberOfLines={1}>
            Prev: {snapshot.previousTask ? snapshot.previousTask.name : "—"}
          </Text>
          {snapshot.status === "active" && (
            <Text style={styles.footerItemRight} numberOfLines={1}>
              Next:{" "}
              {snapshot.nextTask
                ? `${snapshot.nextTask.name} (${formatClockTime(snapshot.nextTask.start)})`
                : "Done"}
            </Text>
          )}
        </View>
      )}
    </View>
  );
};

const styles = StyleSheet.create({
  capsule: {
    backgroundColor: "#111827",
    borderRadius: 22,
    borderWidth: 1,
    borderColor: "#1F2937",
    padding: 16,
    marginBottom: 14,
  },
  topRow: {
    flexDirection: "row",
    justifyContent: "space-between",
    alignItems: "center",
    marginBottom: 8,
  },
  badgeRow: {
    flexDirection: "row",
    alignItems: "center",
    gap: 8,
  },
  dot: {
    width: 8,
    height: 8,
    borderRadius: 4,
  },
  dotLive: {
    backgroundColor: "#34D399",
  },
  dotUpcoming: {
    backgroundColor: "#60A5FA",
  },
  dotIdle: {
    backgroundColor: "#6B7280",
  },
  badgeText: {
    color: "#9CA3AF",
    fontSize: 11,
    fontWeight: "700",
    letterSpacing: 1,
  },
  modeChip: {
    color: "#818CF8",
    backgroundColor: "#1E1B4B",
    paddingHorizontal: 8,
    paddingVertical: 2,
    borderRadius: 999,
    fontSize: 10,
    fontWeight: "600",
    overflow: "hidden",
  },
  timer: {
    color: "#34D399",
    fontSize: 15,
    fontWeight: "700",
    fontVariant: ["tabular-nums"],
  },
  currentTitle: {
    color: "#F9FAFB",
    fontSize: 19,
    fontWeight: "700",
    marginBottom: 2,
  },
  timeMeta: {
    color: "#9CA3AF",
    fontSize: 13,
    marginBottom: 10,
  },
  progressTrack: {
    height: 6,
    borderRadius: 999,
    backgroundColor: "#1F2937",
    overflow: "hidden",
    marginBottom: 12,
  },
  progressFill: {
    height: "100%",
    backgroundColor: "#6366F1",
    borderRadius: 999,
  },
  quickActions: {
    flexDirection: "row",
    gap: 8,
    marginBottom: 10,
  },
  diffChip: {
    backgroundColor: "#1E293B",
    borderWidth: 1,
    borderColor: "#334155",
    paddingHorizontal: 12,
    paddingVertical: 6,
    borderRadius: 10,
  },
  diffChipPressed: {
    backgroundColor: "#334155",
  },
  diffChipText: {
    color: "#E2E8F0",
    fontSize: 12,
    fontWeight: "600",
  },
  disabled: {
    opacity: 0.5,
  },
  footerRow: {
    flexDirection: "row",
    justifyContent: "space-between",
    borderTopWidth: 1,
    borderTopColor: "#1F2937",
    paddingTop: 8,
    gap: 12,
  },
  footerItem: {
    color: "#94A3B8",
    fontSize: 12,
    flex: 1,
  },
  footerItemRight: {
    color: "#CBD5E1",
    fontSize: 12,
    flex: 1,
    textAlign: "right",
  },
});
