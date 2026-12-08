// ─── Settings API (admin only) ──────────────────────────────────────
// frontend/src/services/settingsApi.ts

import { api } from "./api";

export interface HealthCheck {
  name: string;
  ok: boolean;
  detail: string;
  duration_ms: number;
}

export interface HealthResult {
  ok: boolean;
  checks: HealthCheck[];
}

/** Names of the mailbox checks, which only run when asked (mail = true). */
export const MAIL_CHECKS = ["PO mailbox (IMAP)", "Sending mailbox (SMTP)"];

export const settingsApi = {
  /** Live status of every backing service; with mail = true also logs in to both mailboxes. */
  async getHealth(mail = false): Promise<HealthResult> {
    const res = await api.get("/settings/health", { params: mail ? { mail: true } : {} });
    return res.data;
  },
};
