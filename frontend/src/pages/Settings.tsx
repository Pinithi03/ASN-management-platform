// ─── Admin Settings Hub ─────────────────────────────────────────────
// frontend/src/pages/Settings.tsx
//
// Everything on this page is real:
//  • Email Engine  — the inbound mailbox the poller reads (read-only, from the
//                    server .env) with a live IMAP test; the IUNGO dispatch
//                    address + optional SMTP override (saved) with a live SMTP test
//  • System Health — live checks of every backing service, re-run every 30 s
//                    while the tab is open; failures are shown with the real error

import { useCallback, useEffect, useRef, useState } from "react";
import {
  Activity,
  AlertTriangle,
  CheckCircle2,
  Inbox,
  Mail,
  RefreshCw,
  Save,
  Send,
  XCircle,
  Zap,
} from "lucide-react";
import { cn } from "@/utils/cn";
import { shipmentService } from "@/services/shipmentService";
import { settingsApi, type ConnectionTestResult, type HealthCheck, type SettingsOverview } from "@/services/settingsApi";
import { getErrorMessage } from "@/services/apiError";
import PageHeader from "@/components/ui/PageHeader";

type TabType = "email" | "health";

const HEALTH_REFRESH_MS = 30_000;

const inputCls =
  "w-full rounded-lg border bg-slate-50 px-3.5 py-2 text-sm font-mono text-gray-900 focus:bg-white focus:border-emerald-500 focus:outline-none";

function ReadOnlyField({ label, value, mono = true }: { label: string; value: React.ReactNode; mono?: boolean }) {
  return (
    <div>
      <p className="block text-xs font-semibold text-gray-600 mb-1">{label}</p>
      <div
        className={cn(
          "w-full rounded-lg border border-slate-200 bg-slate-100/70 px-3.5 py-2 text-sm text-gray-800 min-h-[38px] break-all",
          mono && "font-mono"
        )}
      >
        {value || <span className="text-gray-400">Not set</span>}
      </div>
    </div>
  );
}

function TestResult({ result }: { result: ConnectionTestResult | null }) {
  if (!result) return null;
  return (
    <div
      role="status"
      className={cn(
        "p-3 border text-xs rounded-lg flex items-start gap-2",
        result.ok ? "bg-emerald-50 border-emerald-200 text-emerald-800" : "bg-red-50 border-red-200 text-red-800"
      )}
    >
      {result.ok ? <CheckCircle2 className="w-4 h-4 shrink-0" /> : <XCircle className="w-4 h-4 shrink-0" />}
      <span>
        {result.message}
        {result.duration_ms > 0 && <span className="opacity-70"> ({result.duration_ms} ms)</span>}
      </span>
    </div>
  );
}

function TestButton({ onClick, busy, label = "Test connection" }: { onClick: () => void; busy: boolean; label?: string }) {
  return (
    <button
      type="button"
      onClick={onClick}
      disabled={busy}
      className="flex items-center gap-1.5 text-xs font-semibold text-slate-700 bg-white hover:bg-slate-50 border border-slate-200 px-3 py-1.5 rounded-lg transition-colors disabled:opacity-60"
    >
      {busy ? <RefreshCw className="w-3.5 h-3.5 animate-spin text-slate-500" /> : <Zap className="w-3.5 h-3.5 text-blue-600" />}
      {label}
    </button>
  );
}

export default function Settings() {
  const [activeTab, setActiveTab] = useState<TabType>("email");

  // ── Overview (read-only server values) ──
  const [overview, setOverview] = useState<SettingsOverview | null>(null);
  const [overviewError, setOverviewError] = useState<string | null>(null);

  const loadOverview = useCallback(() => {
    setOverviewError(null);
    settingsApi
      .getOverview()
      .then(setOverview)
      .catch((e) => setOverviewError(getErrorMessage(e, "Could not load settings from the server.")));
  }, []);

  // ── Connection tests ──
  const [testingImap, setTestingImap] = useState(false);
  const [imapResult, setImapResult] = useState<ConnectionTestResult | null>(null);
  const [testingSmtp, setTestingSmtp] = useState(false);
  const [smtpResult, setSmtpResult] = useState<ConnectionTestResult | null>(null);

  const runTest = async (
    fn: () => Promise<ConnectionTestResult>,
    setBusy: (b: boolean) => void,
    setResult: (r: ConnectionTestResult) => void
  ) => {
    setBusy(true);
    try {
      setResult(await fn());
    } catch (e) {
      setResult({ ok: false, message: getErrorMessage(e, "The test request failed."), duration_ms: 0 });
    } finally {
      setBusy(false);
    }
  };

  // ── Dispatch settings (editable, saved to the database) ──
  const [iungoDispatchEmail, setIungoDispatchEmail] = useState("");
  const [smtpHost, setSmtpHost] = useState("");
  const [smtpPort, setSmtpPort] = useState("587");
  const [smtpUsername, setSmtpUsername] = useState("");
  const [smtpPassword, setSmtpPassword] = useState("");
  const [smtpFromAddress, setSmtpFromAddress] = useState("");
  const [smtpUseTls, setSmtpUseTls] = useState(true);
  const [smtpPasswordSet, setSmtpPasswordSet] = useState(false);
  const [saving, setSaving] = useState(false);
  const [savedSuccess, setSavedSuccess] = useState(false);
  const [saveError, setSaveError] = useState<string | null>(null);

  // ── Health ──
  const [health, setHealth] = useState<{ ok: boolean; checks: HealthCheck[] } | null>(null);
  const [healthLoading, setHealthLoading] = useState(false);
  const [healthError, setHealthError] = useState<string | null>(null);
  const [healthCheckedAt, setHealthCheckedAt] = useState<Date | null>(null);

  const healthInFlight = useRef(false);

  const loadHealth = useCallback(() => {
    if (healthInFlight.current) return; // never stack checks
    healthInFlight.current = true;
    setHealthLoading(true);
    settingsApi
      .getHealth()
      .then((h) => {
        setHealth(h);
        setHealthError(null);
      })
      .catch((e) => {
        // The health endpoint itself failed (e.g. backend down): say so, and drop
        // the last good result so it can't be mistaken for the current state.
        setHealth(null);
        setHealthError(getErrorMessage(e, "Could not reach the backend to run the health check."));
      })
      .finally(() => {
        setHealthCheckedAt(new Date());
        setHealthLoading(false);
        healthInFlight.current = false;
      });
  }, []);

  useEffect(() => {
    loadOverview();
    shipmentService
      .getDispatchSettings()
      .then((res) => {
        setIungoDispatchEmail(res?.recipient_email || "");
        if (res?.recipient_email) localStorage.setItem("asn_iungo_dispatch_recipient", res.recipient_email);
        else localStorage.removeItem("asn_iungo_dispatch_recipient");
        if (res?.smtp_host !== undefined) setSmtpHost(res.smtp_host || "");
        if (res?.smtp_port !== undefined) setSmtpPort(String(res.smtp_port || 587));
        if (res?.smtp_username !== undefined) setSmtpUsername(res.smtp_username || "");
        if (res?.smtp_from_address !== undefined) setSmtpFromAddress(res.smtp_from_address || "");
        if (res?.smtp_use_tls !== undefined) setSmtpUseTls(Boolean(res.smtp_use_tls));
        if (res?.smtp_password_set !== undefined) setSmtpPasswordSet(Boolean(res.smtp_password_set));
      })
      .catch((err) => console.warn("Failed to load dispatch settings:", err));
  }, [loadOverview]);

  // Check once when the page opens (so the tab can show a warning dot), then
  // every 30 s while the System Health tab is open and the browser tab is visible.
  useEffect(() => {
    loadHealth();
  }, [loadHealth]);

  useEffect(() => {
    if (activeTab !== "health") return;
    loadHealth();
    const timer = window.setInterval(() => {
      if (document.visibilityState === "visible") loadHealth();
    }, HEALTH_REFRESH_MS);
    const onVisible = () => document.visibilityState === "visible" && loadHealth();
    document.addEventListener("visibilitychange", onVisible);
    return () => {
      window.clearInterval(timer);
      document.removeEventListener("visibilitychange", onVisible);
    };
  }, [activeTab, loadHealth]);

  const failedChecks = (health?.checks ?? []).filter((c) => !c.ok);
  const healthProblem = Boolean(healthError) || failedChecks.length > 0;

  // ── Validation ──
  const EMAIL_RE = /^[^\s@]+@[^\s@]+\.[^\s@]+$/;
  const validationErrors: Record<string, string> = {};
  if (!EMAIL_RE.test(iungoDispatchEmail.trim())) validationErrors.dispatchEmail = "Enter a valid email address.";
  // "From" may be "Display Name <email@x.com>" or a bare address.
  const fromEmail = (/<([^>]+)>\s*$/.exec(smtpFromAddress.trim())?.[1] ?? smtpFromAddress).trim();
  if (smtpFromAddress.trim() && !EMAIL_RE.test(fromEmail))
    validationErrors.smtpFrom = "Enter a valid sender address (e.g. Name <name@company.com>).";
  const portNum = Number(smtpPort);
  if (smtpPort.trim() && (!Number.isInteger(portNum) || portNum < 1 || portNum > 65535))
    validationErrors.smtpPort = "Port must be a whole number from 1 to 65535.";
  if (smtpHost.trim().length > 255) validationErrors.smtpHost = "Use at most 255 characters.";

  const handleSave = async () => {
    if (saving) return; // no double submit
    if (Object.keys(validationErrors).length > 0) {
      setSaveError(`Please fix: ${Object.values(validationErrors).join(" ")}`);
      return;
    }
    setSaving(true);
    setSavedSuccess(false);
    setSaveError(null);
    try {
      await shipmentService.updateDispatchSettings({
        recipient_email: iungoDispatchEmail.trim(),
        smtp_host: smtpHost.trim(),
        smtp_port: Number(smtpPort) || 587,
        smtp_username: smtpUsername.trim(),
        ...(smtpPassword.trim() ? { smtp_password: smtpPassword.trim() } : {}),
        smtp_from_address: smtpFromAddress.trim(),
        smtp_use_tls: smtpUseTls,
      });
      localStorage.setItem("asn_iungo_dispatch_recipient", iungoDispatchEmail.trim());
      if (smtpPassword.trim()) {
        setSmtpPasswordSet(true);
        setSmtpPassword("");
      }
      setSmtpResult(null);
      loadOverview(); // the effective SMTP account may have changed
      setSavedSuccess(true);
      setTimeout(() => setSavedSuccess(false), 3000);
    } catch (e) {
      console.warn("Failed to persist settings to backend:", e);
      setSaveError(getErrorMessage(e, "Settings could not be saved. Please try again."));
    } finally {
      setSaving(false);
    }
  };

  const mailbox = overview?.inbound_mailbox;
  const smtp = overview?.dispatch_smtp;

  return (
    <div className="w-full p-4 sm:p-6 space-y-5">
      <PageHeader title="Settings" />

      {overviewError && (
        <div role="alert" className="p-3 bg-red-50 border border-red-200 text-red-800 text-sm rounded-lg flex items-center justify-between gap-3">
          <span className="flex items-center gap-2">
            <AlertTriangle className="w-4 h-4 shrink-0" /> {overviewError}
          </span>
          <button onClick={loadOverview} className="text-xs font-semibold underline">
            Retry
          </button>
        </div>
      )}

      {/* Tabs: equal width, full page width */}
      <div role="tablist" className="grid grid-cols-2 gap-2 rounded-xl border border-slate-200 bg-slate-50 p-1">
        {[
          { id: "email", label: "Email Engine", icon: Mail },
          { id: "health", label: "System Health", icon: Activity },
        ].map((tab) => {
          const Icon = tab.icon;
          const isActive = activeTab === tab.id;
          const warn = tab.id === "health" && healthProblem;
          return (
            <button
              key={tab.id}
              role="tab"
              aria-selected={isActive}
              onClick={() => setActiveTab(tab.id as TabType)}
              className={cn(
                "relative flex w-full min-w-0 items-center justify-center gap-2 rounded-lg px-3 py-2.5 text-sm font-semibold transition-colors",
                isActive ? "bg-white text-brand-700 shadow-sm ring-1 ring-slate-200" : "text-slate-500 hover:bg-white/70 hover:text-slate-900"
              )}
            >
              <Icon className="w-4 h-4 shrink-0" />
              <span className="truncate">{tab.label}</span>
              {warn && (
                <span className="h-2 w-2 shrink-0 rounded-full bg-red-500" aria-label="A service has a problem" title="A service has a problem" />
              )}
            </button>
          );
        })}
      </div>

      {/* ── Email Engine ── */}
      {activeTab === "email" && (
        <div className="space-y-6">
          {/* Inbound mailbox (read-only) */}
          <div className="bg-white rounded-xl border border-slate-200 p-6 shadow-2xs space-y-4">
            <div className="flex items-center justify-between gap-3 pb-3 border-b border-slate-100">
              <div className="flex items-center gap-2">
                <Inbox className="w-5 h-5 text-blue-600" />
                <h2 className="text-base font-semibold text-gray-900">Inbound PO mailbox</h2>
              </div>
              <TestButton busy={testingImap} onClick={() => runTest(settingsApi.testImap, setTestingImap, setImapResult)} />
            </div>

            <TestResult result={imapResult} />

            <div className="grid grid-cols-1 sm:grid-cols-2 gap-4">
              <ReadOnlyField label="Mailbox address" value={mailbox?.username} />
              <ReadOnlyField label="IMAP server" value={mailbox ? `${mailbox.host}:${mailbox.port}${mailbox.use_ssl ? " (SSL)" : ""}` : ""} />
              <ReadOnlyField label="Folder" value={mailbox?.mailbox} />
              <ReadOnlyField
                label="Checked every"
                value={mailbox ? `${mailbox.poll_interval_seconds} seconds` : ""}
                mono={false}
              />
              <ReadOnlyField
                label="Password"
                value={mailbox ? (mailbox.password_set ? "Set ✓" : <span className="text-red-600">Not set</span>) : ""}
                mono={false}
              />
            </div>
          </div>

          {/* IUNGO dispatch target + SMTP override (editable) */}
          <div className="bg-white rounded-xl border border-slate-200 p-6 shadow-2xs space-y-4">
            <div className="flex items-center justify-between gap-3 pb-3 border-b border-slate-100">
              <div className="flex items-center gap-2">
                <Send className="w-5 h-5 text-emerald-600" />
                <h2 className="text-base font-semibold text-gray-900">IUNGO / EDI dispatch</h2>
              </div>
              <div className="flex flex-wrap items-center gap-2">
                {savedSuccess && (
                  <span className="flex items-center gap-1.5 text-xs font-semibold text-emerald-600 bg-emerald-50 px-3 py-1.5 rounded-lg border border-emerald-200">
                    <CheckCircle2 className="w-4 h-4" /> Saved
                  </span>
                )}
                <button
                  onClick={handleSave}
                  disabled={saving}
                  className="flex items-center gap-2 bg-brand-600 hover:bg-brand-700 text-white text-sm font-semibold px-4 py-2 rounded-xl transition-all shadow-sm disabled:opacity-50"
                >
                  {saving ? <RefreshCw className="w-4 h-4 animate-spin" /> : <Save className="w-4 h-4" />}
                  Save dispatch settings
                </button>
              </div>
            </div>

            {saveError && (
              <p role="alert" className="text-sm text-red-700 bg-red-50 px-3 py-2 rounded-lg border border-red-200">
                {saveError}
              </p>
            )}

            <div>
              <label htmlFor="dispatch-email" className="block text-xs font-semibold text-gray-700 mb-1">
                IUNGO / EDI recipient email <span className="text-red-500">*</span>
              </label>
              <input
                id="dispatch-email"
                type="email"
                required
                value={iungoDispatchEmail}
                onChange={(e) => setIungoDispatchEmail(e.target.value)}
                placeholder="IUNGO ingestion mailbox"
                maxLength={254}
                aria-invalid={Boolean(validationErrors.dispatchEmail)}
                className={cn(inputCls, validationErrors.dispatchEmail && iungoDispatchEmail ? "border-red-400" : "border-slate-200")}
              />
              {!iungoDispatchEmail.trim() ? (
                <p className="mt-1 text-xs text-amber-700">
                  Not set — suppliers can't send ASNs until it is.
                </p>
              ) : (
                validationErrors.dispatchEmail && <p className="mt-1 text-sm text-red-600">{validationErrors.dispatchEmail}</p>
              )}
            </div>

            <div className="pt-3 border-t border-slate-100 space-y-3">
              <div className="flex items-center justify-between gap-3">
                <div>
                  <p className="text-xs font-bold text-slate-700">Sending account</p>
                  <p className="text-xs text-gray-500">
                    <span className="font-mono">
                      {smtp ? `${smtp.username || "(no login)"} @ ${smtp.host}:${smtp.port}` : "…"}
                    </span>{" "}
                    {smtp && (
                      <span className="text-gray-400">
                        ({smtp.source === "settings_page" ? "override below" : "server .env"})
                      </span>
                    )}
                  </p>
                </div>
                <TestButton busy={testingSmtp} onClick={() => runTest(settingsApi.testSmtp, setTestingSmtp, setSmtpResult)} />
              </div>
              <TestResult result={smtpResult} />

              <p className="text-xs font-bold text-slate-700">SMTP override (optional)</p>
              <div className="grid grid-cols-1 sm:grid-cols-2 gap-3">
                <div>
                  <label htmlFor="smtp-host" className="block text-xs font-semibold text-gray-600 mb-1">SMTP host</label>
                  <input
                    id="smtp-host"
                    type="text"
                    value={smtpHost}
                    onChange={(e) => setSmtpHost(e.target.value)}
                    placeholder="(use server .env)"
                    className={cn(inputCls, validationErrors.smtpHost ? "border-red-400" : "border-slate-200")}
                  />
                  {validationErrors.smtpHost && <p className="mt-1 text-sm text-red-600">{validationErrors.smtpHost}</p>}
                </div>
                <div>
                  <label htmlFor="smtp-port" className="block text-xs font-semibold text-gray-600 mb-1">SMTP port</label>
                  <input
                    id="smtp-port"
                    type="text"
                    value={smtpPort}
                    onChange={(e) => setSmtpPort(e.target.value)}
                    placeholder="587"
                    inputMode="numeric"
                    maxLength={5}
                    aria-invalid={Boolean(validationErrors.smtpPort)}
                    className={cn(inputCls, validationErrors.smtpPort ? "border-red-400" : "border-slate-200")}
                  />
                  {validationErrors.smtpPort && <p className="mt-1 text-sm text-red-600">{validationErrors.smtpPort}</p>}
                </div>
                <div>
                  <label htmlFor="smtp-user" className="block text-xs font-semibold text-gray-600 mb-1">SMTP username</label>
                  <input
                    id="smtp-user"
                    type="email"
                    value={smtpUsername}
                    onChange={(e) => setSmtpUsername(e.target.value)}
                    className={cn(inputCls, "border-slate-200")}
                  />
                </div>
                <div>
                  <label htmlFor="smtp-pass" className="block text-xs font-semibold text-gray-600 mb-1">
                    SMTP password {smtpPasswordSet && <span className="text-emerald-600 font-normal">(saved, encrypted)</span>}
                  </label>
                  <input
                    id="smtp-pass"
                    type="password"
                    autoComplete="new-password"
                    value={smtpPassword}
                    onChange={(e) => setSmtpPassword(e.target.value)}
                    placeholder={smtpPasswordSet ? "•••••••• (leave blank to keep)" : ""}
                    className={cn(inputCls, "border-slate-200")}
                  />
                </div>
                <div>
                  <label htmlFor="smtp-from" className="block text-xs font-semibold text-gray-600 mb-1">From name &amp; address</label>
                  <input
                    id="smtp-from"
                    type="text"
                    value={smtpFromAddress}
                    onChange={(e) => setSmtpFromAddress(e.target.value)}
                    placeholder="ANS Portal <name@company.com>"
                    maxLength={320}
                    aria-invalid={Boolean(validationErrors.smtpFrom)}
                    className={cn(inputCls, validationErrors.smtpFrom ? "border-red-400" : "border-slate-200")}
                  />
                  {validationErrors.smtpFrom && <p className="mt-1 text-sm text-red-600">{validationErrors.smtpFrom}</p>}
                </div>
                <div className="flex items-center pt-5">
                  <label className="flex items-center gap-2 text-xs font-semibold text-gray-700 cursor-pointer">
                    <input
                      type="checkbox"
                      checked={smtpUseTls}
                      onChange={(e) => setSmtpUseTls(e.target.checked)}
                      className="w-4 h-4 rounded border-slate-300 text-emerald-600 focus:ring-emerald-500"
                    />
                    Use STARTTLS (port 587)
                  </label>
                </div>
              </div>
            </div>
          </div>
        </div>
      )}

      {/* ── System Health ── */}
      {activeTab === "health" && (
        <div className="space-y-4">
          <div className="flex flex-col gap-3 sm:flex-row sm:items-center sm:justify-between">
            <div className="text-sm space-y-0.5">
              {health && !healthError &&
                (health.ok ? (
                  <span className="flex items-center gap-1.5 font-semibold text-emerald-700">
                    <CheckCircle2 className="w-4 h-4" /> All services healthy
                  </span>
                ) : (
                  <span className="flex items-center gap-1.5 font-semibold text-red-700">
                    <AlertTriangle className="w-4 h-4" /> {failedChecks.length} of {health.checks.length} services failing
                  </span>
                ))}
              <p className="text-xs text-gray-400">
                {healthCheckedAt ? `Checked ${healthCheckedAt.toLocaleTimeString()}` : "Checking…"} · auto every 30 s
              </p>
            </div>
            <TestButton busy={healthLoading} onClick={loadHealth} label="Re-check now" />
          </div>

          {healthError && (
            <div role="alert" className="p-4 bg-red-50 border border-red-200 text-red-800 rounded-xl text-sm flex items-start gap-2">
              <XCircle className="w-5 h-5 shrink-0" />
              <div>
                <p className="font-semibold">Health check could not run</p>
                <p className="mt-0.5 break-words">{healthError}</p>
              </div>
            </div>
          )}

          {!healthError && failedChecks.length > 0 && (
            <div role="alert" className="p-4 bg-red-50 border border-red-200 text-red-800 rounded-xl text-sm">
              <p className="font-semibold flex items-center gap-2">
                <AlertTriangle className="w-5 h-5 shrink-0" />
                {failedChecks.length === 1 ? "1 service is failing" : `${failedChecks.length} services are failing`}
              </p>
              <ul className="mt-2 space-y-1 pl-7 list-disc">
                {failedChecks.map((c) => (
                  <li key={c.name} className="break-words">
                    <span className="font-semibold">{c.name}:</span> {c.detail}
                  </li>
                ))}
              </ul>
            </div>
          )}

          <div className="grid grid-cols-1 sm:grid-cols-2 lg:grid-cols-3 gap-4">
            {(health?.checks ?? []).map((c) => (
              <div
                key={c.name}
                className={cn(
                  "bg-white rounded-xl border p-5 shadow-2xs min-w-0",
                  c.ok ? "border-slate-200" : "border-red-300 ring-1 ring-red-200"
                )}
              >
                <div className="flex items-center justify-between">
                  <p className="text-sm font-bold text-gray-900">{c.name}</p>
                  <span
                    className={cn(
                      "px-2.5 py-0.5 text-xs font-semibold rounded border",
                      c.ok ? "bg-emerald-50 text-emerald-700 border-emerald-200" : "bg-red-50 text-red-700 border-red-200"
                    )}
                  >
                    {c.ok ? "OK" : "Failed"}
                  </span>
                </div>
                <p className={cn("text-xs mt-2 break-words", c.ok ? "text-gray-500" : "text-red-700")}>{c.detail}</p>
                <p className="text-[11px] text-gray-400 mt-1">{c.duration_ms} ms</p>
              </div>
            ))}
            {healthLoading && !health && <p className="text-sm text-gray-500">Running checks…</p>}
          </div>
        </div>
      )}
    </div>
  );
}
