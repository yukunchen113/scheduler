import React, { useEffect, useState } from "react";
import {
  ActivityIndicator,
  Modal,
  Platform,
  Pressable,
  ScrollView,
  StyleSheet,
  Text,
  TextInput,
  View,
} from "react-native";

import type {
  CalendarPlanResponse,
  GoogleTaskItem,
  TaskModel,
} from "../types/plex";

interface ModalShellProps {
  visible: boolean;
  title: string;
  onClose: () => void;
  children: React.ReactNode;
}

const ModalShell: React.FC<ModalShellProps> = ({
  visible,
  title,
  onClose,
  children,
}) => (
  <Modal visible={visible} transparent animationType="fade" onRequestClose={onClose}>
    <View style={styles.backdrop}>
      <View style={styles.card}>
        <View style={styles.header}>
          <Text style={styles.title}>{title}</Text>
          <Pressable onPress={onClose} style={styles.closeBtn}>
            <Text style={styles.closeText}>Close</Text>
          </Pressable>
        </View>
        {children}
      </View>
    </View>
  </Modal>
);

export const RawEditorModal: React.FC<{
  visible: boolean;
  datestr: string;
  initialRaw: string;
  saving: boolean;
  onSave: (raw: string, process: boolean) => void;
  onClose: () => void;
}> = ({ visible, datestr, initialRaw, saving, onSave, onClose }) => {
  const [text, setText] = useState(initialRaw);

  useEffect(() => {
    if (visible) setText(initialRaw);
  }, [visible, initialRaw]);

  return (
    <ModalShell visible={visible} title={`Edit ${datestr}`} onClose={onClose}>
      <TextInput
        value={text}
        onChangeText={setText}
        multiline
        autoCapitalize="none"
        autoCorrect={false}
        style={styles.codeInput}
        placeholder="wake up [20] (7am)\n-------------\n"
        placeholderTextColor="#64748B"
      />
      <View style={styles.rowEnd}>
        <Pressable
          disabled={saving}
          onPress={() => onSave(text, false)}
          style={styles.secondaryBtn}
        >
          <Text style={styles.secondaryBtnText}>Save Raw</Text>
        </Pressable>
        <Pressable
          disabled={saving}
          onPress={() => onSave(text, true)}
          style={styles.primaryBtn}
        >
          <Text style={styles.primaryBtnText}>
            {saving ? "Saving..." : "Save & Process"}
          </Text>
        </Pressable>
      </View>
    </ModalShell>
  );
};

export const NoteModal: React.FC<{
  visible: boolean;
  task: TaskModel | null;
  saving: boolean;
  onSave: (uuid: string, note: string, mode: "replace" | "append") => void;
  onClose: () => void;
}> = ({ visible, task, saving, onSave, onClose }) => {
  const [note, setNote] = useState("");

  useEffect(() => {
    if (visible && task) {
      setNote((task.notes || []).join("\n"));
    }
  }, [visible, task]);

  return (
    <ModalShell
      visible={visible}
      title={task ? `Notes — ${task.name}` : "Task Notes"}
      onClose={onClose}
    >
      <TextInput
        value={note}
        onChangeText={setNote}
        multiline
        style={styles.noteInput}
        placeholder="Add notes (one bullet per line)..."
        placeholderTextColor="#64748B"
      />
      <View style={styles.rowEnd}>
        <Pressable
          disabled={saving || !task?.uuid}
          onPress={() => task?.uuid && onSave(task.uuid, note, "replace")}
          style={styles.primaryBtn}
        >
          <Text style={styles.primaryBtnText}>
            {saving ? "Saving..." : "Save Notes"}
          </Text>
        </Pressable>
      </View>
    </ModalShell>
  );
};

export const GoogleTasksModal: React.FC<{
  visible: boolean;
  loading: boolean;
  tasks: GoogleTaskItem[];
  error: string | null;
  onRefresh: () => void;
  onClose: () => void;
}> = ({ visible, loading, tasks, error, onRefresh, onClose }) => (
  <ModalShell visible={visible} title="Google Tasks (via Broker)" onClose={onClose}>
    {loading ? (
      <ActivityIndicator color="#818CF8" style={{ marginVertical: 24 }} />
    ) : error ? (
      <Text style={styles.errorText}>{error}</Text>
    ) : (
      <ScrollView style={styles.listScroll}>
        {tasks.length === 0 ? (
          <Text style={styles.muted}>No open Google Tasks.</Text>
        ) : (
          tasks.map((t, idx) => (
            <View key={t.id ?? `${t.title}-${idx}`} style={styles.taskRow}>
              <Text style={styles.taskTitle}>{t.title}</Text>
              {t.notes ? <Text style={styles.muted}>{t.notes}</Text> : null}
              {t.due ? <Text style={styles.dueText}>Due: {t.due}</Text> : null}
            </View>
          ))
        )}
      </ScrollView>
    )}
    <View style={styles.rowEnd}>
      <Pressable onPress={onRefresh} style={styles.secondaryBtn}>
        <Text style={styles.secondaryBtnText}>Refresh</Text>
      </Pressable>
    </View>
  </ModalShell>
);

export const CalendarPushModal: React.FC<{
  visible: boolean;
  datestr: string;
  loading: boolean;
  plan: CalendarPlanResponse | null;
  result: string | null;
  error: string | null;
  onConfirm: (planId: string, digest: string) => void;
  onClose: () => void;
}> = ({ visible, datestr, loading, plan, result, error, onConfirm, onClose }) => (
  <ModalShell
    visible={visible}
    title={`Calendar Push Approval — ${datestr}`}
    onClose={onClose}
  >
    {loading ? (
      <ActivityIndicator color="#818CF8" style={{ marginVertical: 24 }} />
    ) : error ? (
      <Text style={styles.errorText}>{error}</Text>
    ) : result ? (
      <Text style={styles.successText}>{result}</Text>
    ) : plan ? (
      <View>
        <Text style={styles.muted}>
          Two-step digest approval (S32): verify the exact plan digest before
          plex-broker writes to Google Calendar.
        </Text>
        <View style={styles.digestBox}>
          <Text style={styles.digestLabel}>PLAN ID</Text>
          <Text style={styles.digestValue}>{plan.plan_id}</Text>
          <Text style={[styles.digestLabel, { marginTop: 8 }]}>SHA-256 DIGEST</Text>
          <Text style={styles.digestValue} numberOfLines={2}>
            {plan.digest}
          </Text>
        </View>
        <View style={styles.rowEnd}>
          <Pressable
            onPress={() => onConfirm(plan.plan_id, plan.digest)}
            style={styles.primaryBtn}
          >
            <Text style={styles.primaryBtnText}>Approve & Commit Push</Text>
          </Pressable>
        </View>
      </View>
    ) : null}
  </ModalShell>
);

export const SettingsModal: React.FC<{
  visible: boolean;
  currentUrl: string;
  onSaveUrl: (url: string) => void;
  onClose: () => void;
}> = ({ visible, currentUrl, onSaveUrl, onClose }) => {
  const [url, setUrl] = useState(currentUrl);

  useEffect(() => {
    if (visible) setUrl(currentUrl);
  }, [visible, currentUrl]);

  return (
    <ModalShell visible={visible} title="Tailscale Gateway Settings" onClose={onClose}>
      <Text style={styles.muted}>
        Enter your private Tailscale Serve URL (no trailing slash). Ensure the
        Tailscale app is connected on this device.
      </Text>
      <TextInput
        value={url}
        onChangeText={setUrl}
        autoCapitalize="none"
        autoCorrect={false}
        keyboardType="url"
        placeholder="https://plex-ingress.<your-tailnet>.ts.net"
        placeholderTextColor="#64748B"
        style={styles.urlInput}
      />
      <Text style={styles.hintText}>
        iOS Lock Screen Live Activities (ActivityKit) are pre-configured in
        app.json (NSSupportsLiveActivities). Expo Go renders the live preview bar;
        run `npx expo prebuild --platform ios` for a signed Dev Build.
      </Text>
      <View style={styles.rowEnd}>
        <Pressable
          onPress={() => {
            onSaveUrl(url);
            onClose();
          }}
          style={styles.primaryBtn}
        >
          <Text style={styles.primaryBtnText}>Save & Connect</Text>
        </Pressable>
      </View>
    </ModalShell>
  );
};

const styles = StyleSheet.create({
  backdrop: {
    flex: 1,
    backgroundColor: "rgba(2, 6, 23, 0.78)",
    justifyContent: "center",
    alignItems: "center",
    padding: 16,
  },
  card: {
    width: "100%",
    maxWidth: 680,
    backgroundColor: "#0F172A",
    borderRadius: 18,
    borderWidth: 1,
    borderColor: "#1E293B",
    padding: 18,
  },
  header: {
    flexDirection: "row",
    justifyContent: "space-between",
    alignItems: "center",
    marginBottom: 12,
  },
  title: {
    color: "#F8FAFC",
    fontSize: 17,
    fontWeight: "700",
  },
  closeBtn: {
    paddingHorizontal: 10,
    paddingVertical: 5,
    borderRadius: 8,
    backgroundColor: "#1E293B",
  },
  closeText: {
    color: "#CBD5E1",
    fontSize: 13,
    fontWeight: "600",
  },
  codeInput: {
    minHeight: 280,
    maxHeight: 420,
    backgroundColor: "#020617",
    color: "#E2E8F0",
    borderRadius: 12,
    borderWidth: 1,
    borderColor: "#1E293B",
    padding: 12,
    fontFamily: Platform.OS === "ios" ? "Menlo" : "monospace",
    fontSize: 13,
    textAlignVertical: "top",
    marginBottom: 12,
  },
  noteInput: {
    minHeight: 140,
    backgroundColor: "#020617",
    color: "#E2E8F0",
    borderRadius: 12,
    borderWidth: 1,
    borderColor: "#1E293B",
    padding: 12,
    fontSize: 14,
    textAlignVertical: "top",
    marginBottom: 12,
  },
  urlInput: {
    backgroundColor: "#020617",
    color: "#F8FAFC",
    borderRadius: 10,
    borderWidth: 1,
    borderColor: "#334155",
    padding: 12,
    fontSize: 14,
    marginTop: 10,
    marginBottom: 10,
  },
  rowEnd: {
    flexDirection: "row",
    justifyContent: "flex-end",
    gap: 10,
    marginTop: 8,
  },
  primaryBtn: {
    backgroundColor: "#4F46E5",
    paddingHorizontal: 16,
    paddingVertical: 10,
    borderRadius: 10,
  },
  primaryBtnText: {
    color: "#FFFFFF",
    fontWeight: "700",
    fontSize: 13,
  },
  secondaryBtn: {
    backgroundColor: "#1E293B",
    borderWidth: 1,
    borderColor: "#334155",
    paddingHorizontal: 14,
    paddingVertical: 10,
    borderRadius: 10,
  },
  secondaryBtnText: {
    color: "#E2E8F0",
    fontWeight: "600",
    fontSize: 13,
  },
  listScroll: {
    maxHeight: 320,
    marginBottom: 8,
  },
  taskRow: {
    paddingVertical: 10,
    borderBottomWidth: 1,
    borderBottomColor: "#1E293B",
  },
  taskTitle: {
    color: "#F1F5F9",
    fontSize: 14,
    fontWeight: "600",
  },
  dueText: {
    color: "#93C5FD",
    fontSize: 12,
    marginTop: 2,
  },
  muted: {
    color: "#94A3B8",
    fontSize: 13,
    lineHeight: 19,
  },
  hintText: {
    color: "#64748B",
    fontSize: 12,
    lineHeight: 17,
    marginBottom: 6,
  },
  errorText: {
    color: "#FCA5A5",
    fontSize: 13,
    marginVertical: 12,
  },
  successText: {
    color: "#6EE7B7",
    fontSize: 14,
    fontWeight: "600",
    marginVertical: 12,
  },
  digestBox: {
    backgroundColor: "#020617",
    borderRadius: 10,
    borderWidth: 1,
    borderColor: "#334155",
    padding: 12,
    marginVertical: 12,
  },
  digestLabel: {
    color: "#94A3B8",
    fontSize: 10,
    fontWeight: "700",
    letterSpacing: 0.8,
  },
  digestValue: {
    color: "#A5B4FC",
    fontFamily: Platform.OS === "ios" ? "Menlo" : "monospace",
    fontSize: 12,
    marginTop: 2,
  },
});
