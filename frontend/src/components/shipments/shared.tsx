/**
 * Shipment helpers shared by the Shipments workbench and the shipment detail page.
 */

import i18n from "@/i18n";

export const statusColor: Record<string, string> = {
  DRAFT: "bg-slate-100 text-slate-700 border-slate-200",
  PACKING: "bg-amber-50 text-amber-700 border-amber-200",
  PACKED: "bg-blue-50 text-blue-700 border-blue-200",
  XML_SENT: "bg-blue-50 text-blue-700 border-blue-200",
  RECEIVED: "bg-blue-50 text-blue-700 border-blue-200",
  ACCEPTED: "bg-emerald-50 text-emerald-700 border-emerald-200",
  REJECTED: "bg-red-50 text-red-700 border-red-200",
  DISPATCHED: "bg-emerald-50 text-emerald-700 border-emerald-200",
  DELIVERED: "bg-emerald-50 text-emerald-700 border-emerald-200",
};

const SHIPMENT_STATUSES = Object.keys(statusColor);
type ShipmentStatus = "DRAFT" | "PACKING" | "PACKED" | "XML_SENT" | "RECEIVED" | "ACCEPTED" | "REJECTED" | "DISPATCHED" | "DELIVERED";

/** Display label for a shipment status code; unknown codes are shown as before. */
export const shipmentStatusLabel = (status: string): string =>
  SHIPMENT_STATUSES.includes(status)
    ? i18n.t(`shipments:status.${status as ShipmentStatus}`)
    : status.replace(/_/g, " ");

export const PLANT_NAMES: Record<string, string> = {
  PPA1: "Omega Line Ltd (PPA1)",
  "PPA1-0198": "Omega Line Ltd (PPA1-0198)",
  "PPA1-0101": "Omega Line Ltd (PPA1-0101)",
  PPA2: "Vavuniya Apparels Ltd (PPA2)",
  "PPA2-0198": "Vavuniya Apparels Ltd (PPA2-0198)",
  "PPA2-0101": "Vavuniya Apparels Ltd (PPA2-0101)",
  PPB1: "Alpha Apparels Ltd (PPB1)",
  "PPB1-0101": "Alpha Apparels Ltd (PPB1-0101)",
  PPC1: "Benji Ltd (PPC1)",
  "PPC1-0101": "Benji Ltd (PPC1-0101)",
  PPD1: "Sirio Ltd (PPD1)",
  "PPD1-0101": "Sirio Ltd (PPD1-0101)",
  PPE1: "Vavuniya Apparels Ltd (PPA2)",
  "1001": "Omega Line Ltd (1001)",
};

export const formatPlantName = (plantCode?: string | null): string => {
  if (!plantCode) return "Omega Line Ltd (PPA1)";
  if (PLANT_NAMES[plantCode]) return PLANT_NAMES[plantCode];
  const s = plantCode.toUpperCase();
  if (s.startsWith("PPA2") || s.startsWith("PPE")) return `Vavuniya Apparels Ltd (${plantCode})`;
  if (s.startsWith("PPA")) return `Omega Line Ltd (${plantCode})`;
  if (s.startsWith("PPB")) return `Alpha Apparels Ltd (${plantCode})`;
  if (s.startsWith("PPC")) return `Benji Ltd (${plantCode})`;
  if (s.startsWith("PPD")) return `Sirio Ltd (${plantCode})`;
  return plantCode;
};

// Helper to accurately match plant code from client_code or destination automatically (preserving codes like PPA1-0198)
export const matchPlant = (clientOrDest?: string | null): string => {
  if (!clientOrDest) return "PPA1";
  const s = clientOrDest.trim();
  const codeMatch = s.match(/\b(PP[A-E]\d(?:-[0-9A-Z]+)?)\b/i);
  if (codeMatch) {
    const matched = codeMatch[1].toUpperCase();
    if (matched.startsWith("PPE")) return matched.replace("PPE", "PPA2");
    return matched;
  }

  const lower = s.toLowerCase();
  if (lower.includes("vavuniya") || lower.includes("ppa2") || lower.includes("ppe1") || lower.includes("ppa4")) return "PPA2";
  if (lower.includes("omega") || lower.includes("ppa1") || lower.includes("ppa")) return "PPA1";
  if (lower.includes("alpha") || lower.includes("ppb1")) return "PPB1";
  if (lower.includes("benji") || lower.includes("ppc1")) return "PPC1";
  if (lower.includes("sirio") || lower.includes("ppd1")) return "PPD1";
  return s || "PPA1";
};

export function formatOfficialXmlFilename(
  packingSlipNumber?: string,
  supplierCode?: string,
  xmlContent?: string
): string {
  let ps = (packingSlipNumber || "").trim();
  let supp = (supplierCode || "").trim();
  if (xmlContent) {
    if (!ps) {
      const mPs = xmlContent.match(/<PackingSlipNumber>([^<]+)<\/PackingSlipNumber>/);
      if (mPs?.[1]) ps = mPs[1].trim();
    }
    if (!supp) {
      const mSupp = xmlContent.match(/<PartnerId>([^<]+)<\/PartnerId>/);
      if (mSupp?.[1]) supp = mSupp[1].trim();
    }
  }
  const psClean = (ps || "01000000").padStart(8, "0");
  const suppClean = (supp || "0000018194").replace(/^0+/, "").padStart(10, "0");
  return `PL_${psClean}_[${suppClean}].xml`;
}

/** Route for a shipment's detail page (opened in a new tab). */
export function shipmentDetailPath(shipmentId: string, section?: "xml"): string {
  return `/shipments/${encodeURIComponent(shipmentId)}${section ? `#${section}` : ""}`;
}
