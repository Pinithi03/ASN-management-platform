import { useEffect, useRef, useState } from "react";
import { useTranslation } from "react-i18next";
import { ArrowLeft, Download, Eye, Loader2, Plus, Printer, Trash2, X } from "lucide-react";
import { cn } from "@/utils/cn";
import { shipmentService } from "@/services/shipmentService";
import { getErrorMessage } from "@/services/apiError";
import {
  PRESETS,
  barcodeMayBeTooSmall,
  isValidCustomSize,
  labelSizeKey,
  labelSizeText,
  otherUnitText,
  readSavedSizes,
  writeSavedSizes,
  type CustomLabelSize,
  type LabelSize,
  type LabelUnit,
} from "./labelSizes";

const PREFERRED_KEY = "asn_preferred_label_size";

/** Print a PDF from a hidden frame; browsers that refuse open it in a new tab instead. */
function printPdf(url: string) {
  const frame = document.createElement("iframe");
  frame.style.cssText = "position:fixed;right:0;bottom:0;width:0;height:0;border:0";
  frame.onload = () => {
    try {
      frame.contentWindow!.focus();
      frame.contentWindow!.print();
    } catch {
      window.open(url, "_blank");
    }
  };
  frame.src = url;
  document.body.appendChild(frame);
  setTimeout(() => frame.remove(), 5 * 60_000); // the print window reads the frame while it is open
}

/** Small outline with the label's proportions. */
function SizeShape({ width, height, sheet }: { width: number; height: number; sheet?: boolean }) {
  const scale = 26 / Math.max(width, height);
  return (
    <span className="flex h-8 w-8 shrink-0 items-center justify-center" aria-hidden="true">
      <span
        className={cn("rounded-[2px] border-[1.5px] border-current", sheet && "grid grid-cols-2 grid-rows-2 divide-x divide-y divide-current")}
        style={{ width: width * scale, height: height * scale }}
      >
        {sheet && [0, 1, 2, 3].map((i) => <span key={i} className="border-current" />)}
      </span>
    </span>
  );
}

interface LabelPrintModalProps {
  shipmentId: string;
  shipmentNumber: string;
  totalBoxes?: number;
  onClose: () => void;
}

/** Choose a label size (preset or custom), then view, print or download the carton labels. */
export default function LabelPrintModal({ shipmentId, shipmentNumber, totalBoxes, onClose }: LabelPrintModalProps) {
  const { t } = useTranslation(["shipments", "common"]);
  const [saved, setSaved] = useState<CustomLabelSize[]>(readSavedSizes);
  const [selected, setSelected] = useState<string>(() => {
    let key = "6x4";
    try {
      key = localStorage.getItem(PREFERRED_KEY) || key;
    } catch {
      /* storage unavailable */
    }
    const known = [...PRESETS.map((p) => p.id as string), "a4", ...readSavedSizes().map(labelSizeKey)];
    return known.includes(key) ? key : "6x4";
  });
  const [draft, setDraft] = useState<{ width: string; height: string; unit: LabelUnit }>({ width: "2", height: "3", unit: "in" });
  const [busy, setBusy] = useState<"view" | "print" | "download" | null>(null);
  const [error, setError] = useState<string | null>(null);
  const [previewUrl, setPreviewUrl] = useState<string | null>(null);
  /** The last generated PDF, so View → Print doesn't generate it twice. */
  const pdf = useRef<{ key: string; url: string } | null>(null);
  const urls = useRef<string[]>([]);

  useEffect(() => {
    const created = urls.current;
    // Late, because a print window or download may still be reading the file.
    return () => void setTimeout(() => created.forEach((u) => URL.revokeObjectURL(u)), 5 * 60_000);
  }, []);

  useEffect(() => {
    const onKey = (e: KeyboardEvent) => e.key === "Escape" && onClose();
    window.addEventListener("keydown", onKey);
    return () => window.removeEventListener("keydown", onKey);
  }, [onClose]);

  const custom: CustomLabelSize = { width: Number(draft.width), height: Number(draft.height), unit: draft.unit };
  const customValid = isValidCustomSize(custom);
  const size: LabelSize = selected === "custom" ? custom : saved.find((s) => labelSizeKey(s) === selected) ?? selected;
  const ready = selected !== "custom" || customValid;

  const choose = (key: string) => {
    setSelected(key);
    setError(null);
    if (key === "custom") return;
    try {
      localStorage.setItem(PREFERRED_KEY, key);
    } catch {
      /* storage unavailable */
    }
  };

  const saveCustom = () => {
    const key = labelSizeKey(custom);
    setSaved(writeSavedSizes([...saved.filter((s) => labelSizeKey(s) !== key), custom]));
    choose(key);
  };

  const removeSaved = (key: string) => {
    setSaved(writeSavedSizes(saved.filter((s) => labelSizeKey(s) !== key)));
    if (selected === key) choose("6x4");
  };

  const run = async (action: "view" | "print" | "download") => {
    if (busy || !ready) return;
    setBusy(action);
    setError(null);
    try {
      const key = labelSizeKey(size);
      if (pdf.current?.key !== key) {
        const blob = await shipmentService.downloadLabelsPdf(shipmentId, size);
        const url = URL.createObjectURL(new Blob([blob], { type: "application/pdf" }));
        urls.current.push(url);
        pdf.current = { key, url };
      }
      const { url } = pdf.current;
      if (action === "view") setPreviewUrl(url);
      else if (action === "print") printPdf(url);
      else {
        const a = document.createElement("a");
        a.href = url;
        a.download = `Labels_${shipmentNumber}_${key}.pdf`;
        document.body.appendChild(a);
        a.click();
        a.remove();
      }
    } catch (e) {
      setError(t("shipments:labels.downloadFailed", { error: getErrorMessage(e, String(e)) }));
    } finally {
      setBusy(null);
    }
  };

  const rowClass = (active: boolean) =>
    cn(
      "flex w-full items-center gap-3 rounded-lg border px-3 py-2.5 text-left text-sm transition-colors",
      active ? "border-brand-600 bg-brand-50/60 text-brand-900" : "border-slate-200 bg-white text-slate-700 hover:border-slate-300 hover:bg-slate-50"
    );
  const radio = (key: string) => (
    <input
      type="radio"
      name="labelSize"
      checked={selected === key}
      onChange={() => choose(key)}
      className="h-4 w-4 shrink-0 cursor-pointer accent-brand-600"
    />
  );
  const inputClass =
    "h-9 w-20 rounded-lg border border-slate-300 bg-white px-2.5 text-sm tabular-nums text-slate-900 focus:border-brand-500 focus:outline-none focus:ring-2 focus:ring-brand-500/20";
  const secondary =
    "inline-flex h-9 items-center gap-1.5 rounded-lg border border-slate-200 bg-white px-3 text-sm font-medium text-slate-700 transition-colors hover:bg-slate-50 disabled:opacity-50 cursor-pointer";
  const icon = (action: "view" | "print" | "download", Icon: typeof Eye) =>
    busy === action ? <Loader2 className="h-4 w-4 animate-spin" aria-hidden="true" /> : <Icon className="h-4 w-4" aria-hidden="true" />;

  return (
    <div className="fixed inset-0 z-50 flex items-center justify-center overflow-y-auto bg-black/50 p-4" role="dialog" aria-modal="true" aria-labelledby="labels-title">
      <div className={cn("relative flex max-h-full w-full flex-col overflow-hidden rounded-xl border border-slate-200 bg-white shadow-xl", previewUrl ? "max-w-3xl" : "max-w-lg")}>
        <div className="flex items-start justify-between gap-3 border-b border-slate-100 px-6 py-4">
          <div>
            <h2 id="labels-title" className="text-lg font-semibold text-slate-900">
              {t("shipments:labels.title")}
            </h2>
            <p className="mt-0.5 text-sm text-slate-500">
              {t("shipments:labels.shipment", { number: shipmentNumber })} · {t("shipments:cartons", { count: totalBoxes ?? 1 })}
              {previewUrl && ` · ${selected === "a4" ? "A4" : labelSizeText(typeof size === "string" ? { ...PRESETS.find((p) => p.id === size)!, unit: "in" } : size)}`}
            </p>
          </div>
          <button type="button" onClick={onClose} aria-label={t("common:actions.cancel")} className="cursor-pointer rounded-lg p-1.5 text-slate-400 hover:bg-slate-100 hover:text-slate-600">
            <X className="h-5 w-5" aria-hidden="true" />
          </button>
        </div>

        {previewUrl ? (
          <div className="bg-slate-100 p-3">
            <iframe src={`${previewUrl}#toolbar=0&navpanes=0`} title={t("shipments:labels.previewTitle")} className="h-[60vh] w-full rounded border border-slate-200 bg-white" />
            <a href={previewUrl} target="_blank" rel="noopener" className="mt-2 inline-block text-sm font-medium text-brand-700 hover:underline">
              {t("shipments:labels.openInTab")}
            </a>
          </div>
        ) : (
          <fieldset className="min-h-0 space-y-2 overflow-y-auto px-6 py-4">
            <legend className="sr-only">{t("shipments:labels.selectSize")}</legend>
            {PRESETS.map((p) => (
              <label key={p.id} className={cn(rowClass(selected === p.id), "cursor-pointer")}>
                {radio(p.id)}
                <SizeShape width={p.width} height={p.height} />
                <span className="flex-1 font-semibold">
                  {labelSizeText({ ...p, unit: "in" })} <span className="font-normal text-slate-500">{t(`shipments:labels.sizes.${p.name}`)}</span>
                </span>
                <span className="text-xs tabular-nums text-slate-500">{otherUnitText({ ...p, unit: "in" })}</span>
              </label>
            ))}
            <label className={cn(rowClass(selected === "a4"), "cursor-pointer")}>
              {radio("a4")}
              <SizeShape width={210} height={297} sheet />
              <span className="flex-1 font-semibold">
                A4 <span className="font-normal text-slate-500">{t("shipments:labels.sizes.a4")}</span>
              </span>
              <span className="text-xs tabular-nums text-slate-500">210 × 297 mm</span>
            </label>

            {saved.map((s) => {
              const key = labelSizeKey(s);
              return (
                <div key={key} className={rowClass(selected === key)}>
                  <label className="flex flex-1 cursor-pointer items-center gap-3">
                    {radio(key)}
                    <SizeShape width={s.width} height={s.height} />
                    <span className="flex-1 font-semibold">
                      {labelSizeText(s)} <span className="font-normal text-slate-500">{t("shipments:labels.sizes.saved")}</span>
                    </span>
                    <span className="text-xs tabular-nums text-slate-500">{otherUnitText(s)}</span>
                  </label>
                  <button
                    type="button"
                    onClick={() => removeSaved(key)}
                    title={t("shipments:labels.removeSize", { size: labelSizeText(s) })}
                    aria-label={t("shipments:labels.removeSize", { size: labelSizeText(s) })}
                    className="-my-1 cursor-pointer rounded p-1.5 text-slate-400 hover:bg-red-50 hover:text-red-600"
                  >
                    <Trash2 className="h-4 w-4" aria-hidden="true" />
                  </button>
                </div>
              );
            })}

            <div className={cn(rowClass(selected === "custom"), "flex-col items-stretch")}>
              <label className="flex cursor-pointer items-center gap-3">
                {radio("custom")}
                <SizeShape width={customValid ? custom.width : 2} height={customValid ? custom.height : 3} />
                <span className="font-semibold">{t("shipments:labels.sizes.custom")}</span>
              </label>
              {selected === "custom" && (
                <div className="pl-7">
                  <div className="flex flex-wrap items-end gap-2">
                    <label className="text-xs font-medium text-slate-600">
                      {t("shipments:labels.width")}
                      <input type="number" min="0" step="any" inputMode="decimal" autoFocus value={draft.width} onChange={(e) => setDraft({ ...draft, width: e.target.value })} aria-invalid={!customValid} className={cn(inputClass, "mt-1 block")} />
                    </label>
                    <span className="pb-2 text-slate-400" aria-hidden="true">×</span>
                    <label className="text-xs font-medium text-slate-600">
                      {t("shipments:labels.height")}
                      <input type="number" min="0" step="any" inputMode="decimal" value={draft.height} onChange={(e) => setDraft({ ...draft, height: e.target.value })} aria-invalid={!customValid} className={cn(inputClass, "mt-1 block")} />
                    </label>
                    <label className="text-xs font-medium text-slate-600">
                      {t("shipments:labels.unit")}
                      <select value={draft.unit} onChange={(e) => setDraft({ ...draft, unit: e.target.value as LabelUnit })} className={cn(inputClass, "mt-1 block cursor-pointer")}>
                        <option value="in">in</option>
                        <option value="mm">mm</option>
                        <option value="cm">cm</option>
                      </select>
                    </label>
                    <button type="button" disabled={!customValid} onClick={saveCustom} className={secondary}>
                      <Plus className="h-4 w-4" aria-hidden="true" />
                      {t("shipments:labels.saveSize")}
                    </button>
                  </div>
                  {!customValid ? (
                    <p className="mt-2 text-xs text-red-600">{t("shipments:labels.customLimits")}</p>
                  ) : barcodeMayBeTooSmall(custom) ? (
                    <p className="mt-2 text-xs text-amber-700">{t("shipments:labels.smallBarcode")}</p>
                  ) : null}
                </div>
              )}
            </div>
          </fieldset>
        )}

        <div className="border-t border-slate-100 bg-slate-50 px-6 py-3">
          {error && (
            <p role="alert" className="mb-2 text-sm text-red-700">
              {error}
            </p>
          )}
          <p className="mb-3 text-xs text-slate-500">{t("shipments:labels.actualSizeHint")}</p>
          <div className="flex flex-wrap items-center justify-between gap-2">
            {previewUrl ? (
              <button type="button" onClick={() => setPreviewUrl(null)} className={secondary}>
                <ArrowLeft className="h-4 w-4" aria-hidden="true" />
                {t("shipments:labels.changeSize")}
              </button>
            ) : (
              <button type="button" disabled={Boolean(busy) || !ready} onClick={() => void run("view")} className={secondary}>
                {icon("view", Eye)}
                {t("shipments:labels.view")}
              </button>
            )}
            <div className="flex items-center gap-2">
              <button type="button" disabled={Boolean(busy) || !ready} onClick={() => void run("print")} className={secondary}>
                {icon("print", Printer)}
                {t("shipments:labels.print")}
              </button>
              <button
                type="button"
                disabled={Boolean(busy) || !ready}
                onClick={() => void run("download")}
                className="inline-flex h-9 cursor-pointer items-center gap-1.5 rounded-lg bg-brand-600 px-3.5 text-sm font-semibold text-white transition-colors hover:bg-brand-700 disabled:opacity-50"
              >
                {icon("download", Download)}
                {t("shipments:labels.downloadPdf")}
              </button>
            </div>
          </div>
        </div>
      </div>
    </div>
  );
}
