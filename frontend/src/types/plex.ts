/**
 * TypeScript schemas mirroring `plex/server/schemas.py` (Pydantic + gRPC / REST models).
 */

export interface TaskModel {
  name: string;
  uuid: string | null;
  time: number | null;
  start: string | null;
  end: string | null;
  start_diff: number | null;
  end_diff: number | null;
  notes: string[];
  indentation_level: number;
  subtaskgroups: TaskGroupModel[];
}

export interface TaskGroupModel {
  start: string | null;
  end: string | null;
  user_specified_start: string | null;
  user_specified_end: string | null;
  notes: string[];
  tasks: TaskModel[];
}

export interface DayResponse {
  datestr: string;
  exists: boolean;
  raw: string;
  taskgroups: TaskGroupModel[];
}

export interface DayListResponse {
  days: string[];
}

export interface GoogleTaskItem {
  title: string;
  notes?: string | null;
  due?: string | null;
  status?: string | null;
  id?: string | null;
}

export interface GoogleTasksResponse {
  tasks: GoogleTaskItem[];
}

export interface CalendarPlanResponse {
  plan_id: string;
  digest: string;
  datestr?: string;
  summary?: Record<string, unknown>;
  [key: string]: unknown;
}

export interface LiveActivitySnapshot {
  status: "active" | "upcoming" | "completed" | "empty";
  previousTask: TaskModel | null;
  currentTask: TaskModel | null;
  nextTask: TaskModel | null;
  remainingSeconds: number;
  totalSeconds: number;
  progress: number; // 0..1
  startsInSeconds: number;
}
