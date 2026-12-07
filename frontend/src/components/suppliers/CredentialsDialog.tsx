/**
 * Shows a supplier's portal login once, right after onboarding or "Reissue login",
 * so the admin can paste it into an Outlook email. Admin screen — English only.
 * The password is not stored anywhere; closing the dialog discards it.
 */

import { useEffect, useId, useRef, useState } from "react";
import { Check, Copy, KeyRound } from "lucide-react";

export interface IssuedLogin {
  name: string;
  supplier_code: string;
  username?: string;
  email: string;
  temporary_password: string;
  /** PORTAL_URL from the backend .env, so the dialog and the welcome email show the same link. */
  portal_url?: string;
  credentials_emailed?: boolean;
  linked_pos?: number;
}

interface CredentialsDialogProps {
  login: IssuedLogin | null;
  onClose: () => void;
  /** "created" after onboarding, "reissued" after Reissue login */
  reason?: "created" | "reissued";
}

/** Copy text; falls back to execCommand where the Clipboard API is unavailable (plain http). */
export async function copyText(text: string): Promise<boolean> {
  try {
    if (navigator.clipboard && window.isSecureContext) {
      await navigator.clipboard.writeText(text);
      return true;
    }
  } catch {
    // fall through to the legacy path
  }
  const area = document.createElement("textarea");
  area.value = text;
  area.setAttribute("readonly", "");
  area.style.position = "fixed";
  area.style.opacity = "0";
  document.body.appendChild(area);
  area.select();
  let ok = false;
  try {
    ok = document.execCommand("copy");
  } catch {
    ok = false;
  }
  document.body.removeChild(area);
  return ok;
}

/** The server's PORTAL_URL; the admin's own browser address only if the server sent none. */
export function portalUrl(login?: Pick<IssuedLogin, "portal_url">): string {
  const fromServer = login?.portal_url?.trim().replace(/\/+$/, "");
  if (fromServer) return fromServer;
  return typeof window === "undefined" ? "" : window.location.origin;
}

export function loginEmailText(login: IssuedLogin): string {
  return [
    `Dear ${login.name},`,
    "",
    "Your ANS Portal account is ready.",
    "",
    `Portal: ${portalUrl(login)}`,
    `Username: ${login.username || login.supplier_code.toLowerCase()}`,
    `Temporary password: ${login.temporary_password}`,
    "",
    "You will be asked to choose your own password the first time you sign in.",
  ].join("\n");
}

function CopyRow({ label, value, mono = false }: { label: string; value: string; mono?: boolean }) {
  const [copied, setCopied] = useState(false);
  return (
    <div className="flex items-center gap-3 rounded-md border border-slate-200 bg-slate-50 px-3 py-2">
      <div className="min-w-0 flex-1">
        <p className="text-xs font-medium uppercase tracking-wide text-slate-500">{label}</p>
        <p className={mono ? "break-all font-mono text-sm text-slate-900" : "break-all text-sm text-slate-900"}>{value}</p>
      </div>
      <button
        type="button"
        onClick={async () => {
          if (await copyText(value)) {
            setCopied(true);
            window.setTimeout(() => setCopied(false), 1500);
          }
        }}
        className="btn btn-secondary btn-sm shrink-0"
        aria-label={`Copy ${label.toLowerCase()}`}
      >
        {copied ? <Check className="h-4 w-4 text-green-600" aria-hidden="true" /> : <Copy className="h-4 w-4" aria-hidden="true" />}
        {copied ? "Copied" : "Copy"}
      </button>
    </div>
  );
}

export default function CredentialsDialog({ login, onClose, reason = "created" }: CredentialsDialogProps) {
  const titleId = useId();
  const doneRef = useRef<HTMLButtonElement>(null);
  const [copiedAll, setCopiedAll] = useState(false);

  useEffect(() => {
    if (!login) return;
    setCopiedAll(false);
    doneRef.current?.focus();
    const onKey = (e: KeyboardEvent) => {
      if (e.key === "Escape") onClose();
    };
    window.addEventListener("keydown", onKey);
    return () => window.removeEventListener("keydown", onKey);
  }, [login, onClose]);

  if (!login) return null;
  const username = login.username || login.supplier_code.toLowerCase();

  return (
    // No backdrop close: the password is shown only once.
    <div className="fixed inset-0 z-[100] flex items-center justify-center bg-slate-900/40 p-4">
      <div role="dialog" aria-modal="true" aria-labelledby={titleId} className="w-full max-w-md rounded-lg border border-slate-200 bg-white p-5 shadow-lg">
        <div className="mb-3 flex h-9 w-9 items-center justify-center rounded-full bg-brand-50 text-brand-700">
          <KeyRound className="h-5 w-5" aria-hidden="true" />
        </div>
        <h2 id={titleId} className="text-base font-semibold text-slate-900">
          {reason === "created" ? `${login.name} can now sign in` : `New login for ${login.name}`}
        </h2>
        <p className="mt-1 text-sm text-slate-600">
          Send these details to <span className="font-medium text-slate-800">{login.email}</span>. The password is shown only
          now. The supplier must change it at first sign-in.
          {reason === "reissued" && " The previous password no longer works."}
        </p>

        <div className="mt-4 space-y-2">
          <CopyRow label="Portal" value={portalUrl(login)} />
          <CopyRow label="Username" value={username} mono />
          <CopyRow label="Temporary password" value={login.temporary_password} mono />
        </div>

        {(login.credentials_emailed || Boolean(login.linked_pos)) && (
          <ul className="mt-3 space-y-1 text-sm text-slate-600">
            {login.credentials_emailed && <li>A welcome email with these details was also sent.</li>}
            {Boolean(login.linked_pos) && (
              <li>
                {login.linked_pos} earlier purchase order{login.linked_pos === 1 ? " was" : "s were"} linked to this supplier.
              </li>
            )}
          </ul>
        )}

        <div className="mt-5 flex flex-wrap justify-end gap-2">
          <button
            type="button"
            onClick={async () => {
              if (await copyText(loginEmailText({ ...login, username }))) setCopiedAll(true);
            }}
            className="btn btn-secondary"
          >
            {copiedAll ? <Check className="h-4 w-4 text-green-600" aria-hidden="true" /> : <Copy className="h-4 w-4" aria-hidden="true" />}
            {copiedAll ? "Email text copied" : "Copy email text"}
          </button>
          <button ref={doneRef} type="button" onClick={onClose} className="btn btn-primary">
            Done
          </button>
        </div>
      </div>
    </div>
  );
}
