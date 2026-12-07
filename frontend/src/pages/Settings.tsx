// ─── Admin Settings ─────────────────────────────────────────────────
// frontend/src/pages/Settings.tsx
//
//  • ASN Dispatch  — the IUNGO / EDI address submitted ASN XML files are emailed to
//  • System Health — live checks of every backing service (every 30 s while the
//                    tab is open) and of both mailboxes (on open / "Re-check now")

import { useCallback, useEffect, useRef, useState } from "react";
import { Activity, AlertTriangle, CheckCircle2, RefreshCw, Save, Send, XCircle } from "lucide-react";
import { cn } from "@/utils/cn";
import { shipmentService } from "@/services/shipmentService";
import { MAIL_CHECKS, settingsApi, type HealthCheck } from "@/services/settingsApi";
import { getErrorMessage } from "@/services/apiError";
import PageHeader from "@/components/ui/PageHeader";

type TabType = "dispatch" | "health";

const HEALTH_REFRESH_MS = 30_000;
const EMAIL_RE = /^[^\s@]+@[^\s@]+\.[^\s@]+$/;

function StatusBadge({ ok, okLabel, badLabel }: { ok: boolean; okLabel: string; badLabel: string }) {
  return (
    <span
      className={cn(
        "inline-flex items-center gap-1.5 rounded-full border px-2.5 py-0.5 text-xs font-semibold",
        ok ? "border-emerald-200 bg-emerald-50 text-emerald-700" : "border-red-200 bg-red-50 text-red-700"
      )}
    >
      <span className={cn("h-1.5 w-1.5 rounded-full", ok ? "bg-emerald-500" : "bg-red-500")} />
      {ok ? okLabel : badLabel}
    </span>
  );
}

function HealthCard({ check, checkedAt }: { check: HealthCheck; checkedAt?: Date | null }) {
  return (
    <div
      className={cn(
        "min-w-0 rounded-xl border bg-white p-5 shadow-2xs",
        check.ok ? "border-slate-200" : "border-red-300 ring-1 ring-red-200"
      )}
    >
      <div className="flex items-center justify-between gap-2">
        <p className="truncate text-sm font-bold text-gray-900">{check.name}</p>
        <StatusBadge ok={check.ok} okLabel="OK" badLabel="Failed" />
      </div>
      <p className={cn("mt-2 break-words text-xs", check.ok ? "text-gray-500" : "text-red-700")}>{check.detail}</p>
      <p className="mt-1 text-[11px] text-gray-400">
        {check.duration_ms} ms{checkedAt ? ` · ${checkedAt.toLocaleTimeString()}` : ""}
      </p>
    </div>
  );
}

export default function Settings() {
  const [activeTab, setActiveTab] = useState<TabType>("dispatch");

  // ── ASN dispatch address ──
  const [savedEmail, setSavedEmail] = useState("");
  const [dispatchEmail, setDispatchEmail] = useState("");
  const [saving, setSaving] = useState(false);
  const [saved, setSaved] = useState(false);
  const [saveError, setSaveError] = useState<string | null>(null);

  useEffect(() => {
    shipmentService
      .getDispatchSettings()
      .then((res) => {
        const email = res?.recipient_email || "";
        setSavedEmail(email);
        setDispatchEmail(email);
        if (email) localStorage.setItem("asn_iungo_dispatch_recipient", email);
        else localStorage.removeItem("asn_iungo_dispatch_recipient");
      })
      .catch((e) => setSaveError(getErrorMessage(e, "Could not load the dispatch email.")));
  }, []);

  const handleSave = async (e: React.FormEvent) => {
    e.preventDefault();
    if (saving) return;
    const email = dispatchEmail.trim();
    if (!EMAIL_RE.test(email)) {
      setSaveError("Enter a valid email address.");
      return;
    }
    setSaving(true);
    setSaved(false);
    setSaveError(null);
    try {
      await shipmentService.updateDispatchSettings({ recipient_email: email });
      localStorage.setItem("asn_iungo_dispatch_recipient", email);
      setSavedEmail(email);
      setDispatchEmail(email);
      setSaved(true);
      setTimeout(() => setSaved(false), 3000);
    } catch (err) {
      setSaveError(getErrorMessage(err, "The dispatch email could not be saved."));
    } finally {
      setSaving(false);
    }
  };

  // ── System health ──
  // Services are re-checked every 30 s; the mailbox log-ins only on open and on
  // "Re-check now", so the mail accounts aren't logged into constantly.
  const [serviceChecks, setServiceChecks] = useState<HealthCheck[] | null>(null);
  const [servicesCheckedAt, setServicesCheckedAt] = useState<Date | null>(null);
  const [mailChecks, setMailChecks] = useState<HealthCheck[] | null>(null);
  const [mailCheckedAt, setMailCheckedAt] = useState<Date | null>(null);
  const [healthLoading, setHealthLoading] = useState(false);
  const [healthError, setHealthError] = useState<string | null>(null);
  const inFlight = useRef(false);

  const loadHealth = useCallback((withMail: boolean) => {
    if (inFlight.current) return; // never stack checks
    inFlight.current = true;
    setHealthLoading(true);
    settingsApi
      .getHealth(withMail)
      .then((h) => {
        const now = new Date();
        setServiceChecks(h.checks.filter((c) => !MAIL_CHECKS.includes(c.name)));
        setServicesCheckedAt(now);
        if (withMail) {
          setMailChecks(h.checks.filter((c) => MAIL_CHECKS.includes(c.name)));
          setMailCheckedAt(now);
        }
        setHealthError(null);
      })
      .catch((e) => {
        // The backend itself is unreachable: say so, and drop old results so they
        // can't be mistaken for the current state.
        setServiceChecks(null);
        setMailChecks(null);
        setHealthError(getErrorMessage(e, "Could not reach the backend."));
      })
      .finally(() => {
        setHealthLoading(false);
        inFlight.current = false;
      });
  }, []);

  // Once on page open (for the warning dot on the tab) …
  useEffect(() => {
    loadHealth(true);
  }, [loadHealth]);

  // … then services every 30 s while the System Health tab is open and visible.
  useEffect(() => {
    if (activeTab !== "health") return;
    const timer = window.setInterval(() => {
      if (document.visibilityState === "visible") loadHealth(false);
    }, HEALTH_REFRESH_MS);
    return () => window.clearInterval(timer);
  }, [activeTab, loadHealth]);

  const allChecks = [...(serviceChecks ?? []), ...(mailChecks ?? [])];
  const failed = allChecks.filter((c) => !c.ok);
  const healthProblem = Boolean(healthError) || failed.length > 0;

  return (
    <div className="w-full space-y-5 p-4 sm:p-6">
      <PageHeader title="Settings" />

      {/* Tabs: equal width, full page width */}
      <div role="tablist" className="grid grid-cols-2 gap-2 rounded-xl border border-slate-200 bg-slate-50 p-1">
        {[
          { id: "dispatch", label: "ASN Dispatch", icon: Send },
          { id: "health", label: "System Health", icon: Activity },
        ].map((tab) => {
          const Icon = tab.icon;
          const isActive = activeTab === tab.id;
          return (
            <button
              key={tab.id}
              role="tab"
              aria-selected={isActive}
              onClick={() => setActiveTab(tab.id as TabType)}
              className={cn(
                "flex w-full min-w-0 items-center justify-center gap-2 rounded-lg px-3 py-2.5 text-sm font-semibold transition-colors",
                isActive ? "bg-white text-brand-700 shadow-sm ring-1 ring-slate-200" : "text-slate-500 hover:bg-white/70 hover:text-slate-900"
              )}
            >
              <Icon className="h-4 w-4 shrink-0" />
              <span className="truncate">{tab.label}</span>
              {tab.id === "health" && healthProblem && (
                <span className="h-2 w-2 shrink-0 rounded-full bg-red-500" title="A service has a problem" />
              )}
            </button>
          );
        })}
      </div>

      {/* ── ASN Dispatch ── */}
      {activeTab === "dispatch" && (
        <form onSubmit={handleSave} className="space-y-4 rounded-xl border border-slate-200 bg-white p-6 shadow-2xs">
          <div className="flex items-center justify-between gap-3 border-b border-slate-100 pb-3">
            <h2 className="flex items-center gap-2 text-base font-semibold text-gray-900">
              <Send className="h-5 w-5 text-emerald-600" />
              IUNGO dispatch email
            </h2>
            <StatusBadge ok={Boolean(savedEmail)} okLabel="Active" badLabel="Not set" />
          </div>

          <div>
            <label htmlFor="dispatch-email" className="mb-1 block text-xs font-semibold text-gray-700">
              Recipient email
            </label>
            <div className="flex flex-col gap-3 sm:flex-row">
              <input
                id="dispatch-email"
                type="email"
                required
                value={dispatchEmail}
                onChange={(e) => {
                  setDispatchEmail(e.target.value);
                  setSaveError(null);
                }}
                placeholder="iungo@example.com"
                maxLength={254}
                aria-invalid={Boolean(saveError)}
                className={cn(
                  "w-full min-w-0 flex-1 rounded-lg border bg-slate-50 px-3.5 py-2 font-mono text-sm text-gray-900 focus:border-emerald-500 focus:bg-white focus:outline-none",
                  saveError ? "border-red-400" : "border-slate-200"
                )}
              />
              <button
                type="submit"
                disabled={saving || !dispatchEmail.trim() || dispatchEmail.trim() === savedEmail}
                className="flex shrink-0 items-center justify-center gap-2 rounded-lg bg-brand-600 px-4 py-2 text-sm font-semibold text-white shadow-sm transition-all hover:bg-brand-700 disabled:opacity-50"
              >
                {saving ? <RefreshCw className="h-4 w-4 animate-spin" /> : saved ? <CheckCircle2 className="h-4 w-4" /> : <Save className="h-4 w-4" />}
                {saved ? "Saved" : "Save"}
              </button>
            </div>
            {saveError && (
              <p role="alert" className="mt-1.5 text-sm text-red-600">
                {saveError}
              </p>
            )}
          </div>
        </form>
      )}

      {/* ── System Health ── */}
      {activeTab === "health" && (
        <div className="space-y-4">
          <div className="flex flex-col gap-3 sm:flex-row sm:items-center sm:justify-between">
            <div className="space-y-0.5 text-sm">
              {serviceChecks && !healthError && (
                failed.length === 0 ? (
                  <span className="flex items-center gap-1.5 font-semibold text-emerald-700">
                    <CheckCircle2 className="h-4 w-4" /> All systems operational
                  </span>
                ) : (
                  <span className="flex items-center gap-1.5 font-semibold text-red-700">
                    <AlertTriangle className="h-4 w-4" /> {failed.length} of {allChecks.length} checks failing
                  </span>
                )
              )}
              <p className="text-xs text-gray-400">
                {servicesCheckedAt ? `Updated ${servicesCheckedAt.toLocaleTimeString()}` : "Checking…"}
              </p>
            </div>
            <button
              type="button"
              onClick={() => loadHealth(true)}
              disabled={healthLoading}
              className="flex items-center justify-center gap-1.5 rounded-lg border border-slate-200 bg-white px-3 py-1.5 text-xs font-semibold text-slate-700 transition-colors hover:bg-slate-50 disabled:opacity-60"
            >
              <RefreshCw className={cn("h-3.5 w-3.5", healthLoading && "animate-spin")} />
              Re-check now
            </button>
          </div>

          {healthError && (
            <div role="alert" className="flex items-start gap-2 rounded-xl border border-red-200 bg-red-50 p-4 text-sm text-red-800">
              <XCircle className="h-5 w-5 shrink-0" />
              <span className="break-words">{healthError}</span>
            </div>
          )}

          {!healthError && failed.length > 0 && (
            <div role="alert" className="rounded-xl border border-red-200 bg-red-50 p-4 text-sm text-red-800">
              <ul className="space-y-1">
                {failed.map((c) => (
                  <li key={c.name} className="flex items-start gap-2 break-words">
                    <XCircle className="mt-0.5 h-4 w-4 shrink-0" />
                    <span>
                      <span className="font-semibold">{c.name}:</span> {c.detail}
                    </span>
                  </li>
                ))}
              </ul>
            </div>
          )}

          <div className="grid grid-cols-1 gap-4 sm:grid-cols-2 xl:grid-cols-4">
            {(serviceChecks ?? []).map((c) => (
              <HealthCard key={c.name} check={c} />
            ))}
            {(mailChecks ?? []).map((c) => (
              <HealthCard key={c.name} check={c} checkedAt={mailCheckedAt} />
            ))}
            {!serviceChecks && !healthError &&
              Array.from({ length: 8 }).map((_, i) => (
                <div key={i} className="h-[104px] animate-pulse rounded-xl border border-slate-200 bg-white" />
              ))}
          </div>
        </div>
      )}
    </div>
  );
}
