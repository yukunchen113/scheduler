/**
 * Plex API client targeting the standalone Tailscale Security Gateway.
 *
 * - On iOS / Android (with Tailscale connected), calls https://<tailnet-host>/api/v1/... directly.
 * - On Web (when served from the same Tailscale origin), uses window.location.origin by default.
 * - Includes X-Plex-CSRF: 1 on all mutating requests as required by plex-app.
 */

import AsyncStorage from "@react-native-async-storage/async-storage";
import { Platform } from "react-native";

import type {
  CalendarPlanResponse,
  DayListResponse,
  DayResponse,
  GoogleTasksResponse,
} from "../types/plex";

const STORAGE_KEY_URL = "plex.gateway.baseUrl";

export function defaultBaseUrl(): string {
  const envUrl = process.env.EXPO_PUBLIC_PLEX_URL;
  if (envUrl && envUrl.trim()) {
    return envUrl.trim().replace(/\/+$/, "");
  }
  if (Platform.OS === "web" && typeof window !== "undefined") {
    const origin = window.location.origin;
    if (origin && !origin.includes("localhost") && !origin.includes("127.0.0.1")) {
      return origin.replace(/\/+$/, "");
    }
  }
  return "";
}

export async function loadSavedBaseUrl(): Promise<string> {
  try {
    const saved = await AsyncStorage.getItem(STORAGE_KEY_URL);
    if (saved && saved.trim()) {
      return saved.trim().replace(/\/+$/, "");
    }
  } catch {
    // ignore storage errors
  }
  return defaultBaseUrl();
}

export async function saveBaseUrl(url: string): Promise<string> {
  const normalized = url.trim().replace(/\/+$/, "");
  try {
    await AsyncStorage.setItem(STORAGE_KEY_URL, normalized);
  } catch {
    // ignore storage errors
  }
  return normalized;
}

export class PlexApiError extends Error {
  status: number;
  code: string;

  constructor(status: number, code: string, message: string) {
    super(message);
    this.status = status;
    this.code = code;
  }
}

export class PlexClient {
  readonly baseUrl: string;

  constructor(baseUrl: string) {
    this.baseUrl = baseUrl.trim().replace(/\/+$/, "");
  }

  private async request<T>(
    method: string,
    path: string,
    body?: Record<string, unknown>
  ): Promise<T> {
    if (!this.baseUrl) {
      throw new PlexApiError(
        0,
        "unconfigured",
        "Set your Tailscale Gateway URL in Settings (e.g. https://plex-ingress.<tailnet>.ts.net)."
      );
    }
    const headers: Record<string, string> = {
      Accept: "application/json",
    };
    if (method !== "GET" && method !== "HEAD") {
      headers["Content-Type"] = "application/json";
      headers["X-Plex-CSRF"] = "1";
    }
    const resp = await fetch(`${this.baseUrl}${path}`, {
      method,
      headers,
      body: body !== undefined ? JSON.stringify(body) : undefined,
      credentials: Platform.OS === "web" ? "include" : "omit",
    });
    const text = await resp.text();
    let parsed: Record<string, unknown> = {};
    try {
      parsed = text ? (JSON.parse(text) as Record<string, unknown>) : {};
    } catch {
      parsed = { raw: text };
    }
    if (!resp.ok) {
      const errObj = (parsed.error ?? {}) as Record<string, unknown>;
      const code = typeof errObj.code === "string" ? errObj.code : `http_${resp.status}`;
      const msg =
        typeof errObj.message === "string"
          ? errObj.message
          : `Request failed (HTTP ${resp.status})`;
      throw new PlexApiError(resp.status, code, msg);
    }
    return parsed as T;
  }

  health(): Promise<{ status: string; service: string }> {
    return this.request("GET", "/health");
  }

  listDays(): Promise<DayListResponse> {
    return this.request("GET", "/api/v1/days");
  }

  getDay(datestr: string): Promise<DayResponse> {
    return this.request("GET", `/api/v1/days/${encodeURIComponent(datestr)}`);
  }

  saveDay(datestr: string, raw: string, process = true): Promise<DayResponse> {
    return this.request("PUT", `/api/v1/days/${encodeURIComponent(datestr)}`, {
      raw,
      process,
    });
  }

  diffTask(
    datestr: string,
    uuid: string,
    delta: number,
    field: "start_diff" | "end_diff" = "end_diff"
  ): Promise<DayResponse> {
    return this.request(
      "POST",
      `/api/v1/days/${encodeURIComponent(datestr)}/diff`,
      { uuid, delta, field }
    );
  }

  addNote(
    datestr: string,
    uuid: string,
    note: string,
    mode: "replace" | "append" = "replace"
  ): Promise<DayResponse> {
    return this.request(
      "POST",
      `/api/v1/days/${encodeURIComponent(datestr)}/note`,
      { uuid, note, mode }
    );
  }

  listGoogleTasks(): Promise<GoogleTasksResponse> {
    return this.request("GET", "/api/v1/tasks/google");
  }

  planCalendarPush(datestr: string): Promise<CalendarPlanResponse> {
    return this.request(
      "POST",
      `/api/v1/days/${encodeURIComponent(datestr)}/calendar/plan`,
      {}
    );
  }

  commitCalendarPush(
    datestr: string,
    planId: string,
    digest: string
  ): Promise<Record<string, unknown>> {
    return this.request(
      "POST",
      `/api/v1/days/${encodeURIComponent(datestr)}/calendar/commit`,
      { plan_id: planId, digest }
    );
  }
}
