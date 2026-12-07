// ─── Settings API (admin only) ──────────────────────────────────────
// frontend/src/services/settingsApi.ts

import { api } from "./api";

export interface SettingsOverview {
  companies: { id: string; code: string; name: string }[];
  inbound_mailbox: {
    host: string;
    port: number;
    username: string;
    mailbox: string;
    use_ssl: boolean;
    password_set: boolean;
    poll_interval_seconds: number;
  };
  dispatch_smtp: {
    host: string;
    port: number;
    username: string;
    sender: string;
    use_tls: boolean;
    password_set: boolean;
    source: "settings_page" | "server_env";
  };
  dispatch_recipient: string;
  environment: string;
}

export interface ConnectionTestResult {
  ok: boolean;
  message: string;
  duration_ms: number;
}

export interface HealthCheck {
  name: string;
  ok: boolean;
  detail: string;
  duration_ms: number;
}

export const settingsApi = {
  async getOverview(): Promise<SettingsOverview> {
    const res = await api.get("/settings/overview");
    return res.data;
  },

  async testImap(): Promise<ConnectionTestResult> {
    const res = await api.post("/settings/test-imap");
    return res.data;
  },

  async testSmtp(): Promise<ConnectionTestResult> {
    const res = await api.post("/settings/test-smtp");
    return res.data;
  },

  async getHealth(): Promise<{ ok: boolean; checks: HealthCheck[] }> {
    const res = await api.get("/settings/health");
    return res.data;
  },
};
