import { useEffect, useState } from "react";
import { useTranslation } from "react-i18next";
import { Mail } from "lucide-react";
import { shipmentService } from "@/services/shipmentService";
import { useAuthStore } from "@/store/authStore";

const EMAIL_RE = /^[^\s@]+@[^\s@]+\.[^\s@]+$/;
/** Older versions remembered the last address in the browser, which could be someone's personal one. */
const OLD_STORAGE_KEY = "asn_iungo_dispatch_recipient";

/**
 * Where an ASN is emailed. Starts as the default address from Settings, read
 * fresh from the server. Admins may change it for one shipment; suppliers can't
 * (the server ignores an address sent by a supplier).
 */
export function useDispatchRecipient() {
  const [recipient, setRecipient] = useState("");
  useEffect(() => {
    try {
      localStorage.removeItem(OLD_STORAGE_KEY);
    } catch {
      /* storage unavailable */
    }
    let cancelled = false;
    shipmentService
      .getDispatchSettings()
      .then((s) => !cancelled && setRecipient((cur) => cur || s?.recipient_email || ""))
      .catch(() => {});
    return () => {
      cancelled = true;
    };
  }, []);
  return { recipient, setRecipient, recipientValid: EMAIL_RE.test(recipient.trim()) };
}

export function DispatchRecipientField({ value, onChange }: { value: string; onChange: (value: string) => void }) {
  const { t } = useTranslation(["shipments", "common"]);
  const isSupplier = useAuthStore((s) => s.user?.role === "SUPPLIER");
  const valid = EMAIL_RE.test(value.trim());
  const missing = !value.trim();
  return (
    <div className="mt-3">
      <label htmlFor="asn-recipient" className="block text-sm font-medium text-slate-700">
        {t("shipments:xml.confirm.recipient")}
      </label>
      <div className="mt-1 flex items-center gap-2 rounded-lg border border-slate-200 bg-white px-3 py-2 focus-within:border-brand-500 focus-within:ring-2 focus-within:ring-brand-500/20">
        <Mail className="h-4 w-4 shrink-0 text-slate-400" aria-hidden="true" />
        <input
          id="asn-recipient"
          type="email"
          maxLength={254}
          value={value}
          readOnly={isSupplier}
          onChange={(e) => onChange(e.target.value)}
          placeholder="asn@company.com"
          aria-invalid={!valid}
          aria-describedby="asn-recipient-help"
          className="w-full bg-transparent text-sm text-slate-900 focus:outline-none read-only:cursor-default"
        />
      </div>
      <p id="asn-recipient-help" className={valid ? "mt-1 text-xs text-slate-500" : "mt-1 text-xs text-red-600"}>
        {missing
          ? isSupplier
            ? t("shipments:xml.confirm.recipientMissingSupplier")
            : t("shipments:xml.confirm.recipientMissingAdmin")
          : !valid
          ? t("common:validation.email")
          : isSupplier
          ? t("shipments:xml.confirm.recipientHelpSupplier")
          : t("shipments:xml.confirm.recipientHelpAdmin")}
      </p>
    </div>
  );
}
