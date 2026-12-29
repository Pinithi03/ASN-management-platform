/** Label sizes offered in the print window, and the user's own saved sizes. */

export type LabelUnit = "in" | "mm" | "cm";

export interface CustomLabelSize {
  width: number;
  height: number;
  unit: LabelUnit;
}

/** A preset id ("6x4", "4x6", "4x3", "a4") or a custom size. */
export type LabelSize = string | CustomLabelSize;

export const PRESETS = [
  { id: "6x4", width: 6, height: 4, name: "landscape" },
  { id: "4x6", width: 4, height: 6, name: "portrait" },
  { id: "4x3", width: 4, height: 3, name: "compact" },
] as const;

const PER_INCH: Record<LabelUnit, number> = { in: 1, mm: 25.4, cm: 2.54 };
const STORAGE_KEY = "asn_custom_label_sizes";
const MAX_SAVED = 10;

/** Same limits as the backend (parse_custom_size): at least 1 × 2 in, at most 12 × 12 in. */
export function isValidCustomSize({ width, height, unit }: CustomLabelSize): boolean {
  const w = width / PER_INCH[unit];
  const h = height / PER_INCH[unit];
  const near = 0.0001;
  return w > 0 && h > 0 && Math.min(w, h) >= 1 - near && Math.max(w, h) >= 2 - near && Math.max(w, h) <= 12 + near;
}

/** The 20-digit barcode runs along the longer side; under 2.5 in its bars get very thin. */
export function barcodeMayBeTooSmall({ width, height, unit }: CustomLabelSize): boolean {
  return Math.max(width, height) / PER_INCH[unit] < 2.5;
}

export function labelSizeKey(size: LabelSize): string {
  return typeof size === "string" ? size : `${size.width}x${size.height}${size.unit}`;
}

export function labelSizeText({ width, height, unit }: CustomLabelSize): string {
  return unit === "in" ? `${width}" × ${height}"` : `${width} × ${height} ${unit}`;
}

/** The size in the other system, e.g. 6 × 4 in → "152 × 102 mm". */
export function otherUnitText({ width, height, unit }: CustomLabelSize): string {
  const inches = [width, height].map((v) => v / PER_INCH[unit]);
  return unit === "in"
    ? inches.map((v) => Math.round(v * 25.4)).join(" × ") + " mm"
    : inches.map((v) => `${Number(v.toFixed(2))}"`).join(" × ");
}

export function readSavedSizes(): CustomLabelSize[] {
  try {
    const list = JSON.parse(localStorage.getItem(STORAGE_KEY) || "[]");
    return Array.isArray(list) ? list.filter((s) => s && s.unit in PER_INCH && isValidCustomSize(s)) : [];
  } catch {
    return [];
  }
}

export function writeSavedSizes(sizes: CustomLabelSize[]): CustomLabelSize[] {
  const list = sizes.slice(-MAX_SAVED);
  try {
    localStorage.setItem(STORAGE_KEY, JSON.stringify(list));
  } catch {
    /* storage unavailable: the size still works until the window is closed */
  }
  return list;
}
