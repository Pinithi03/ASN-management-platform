import { useState, useMemo, useEffect, useRef } from "react";
import { useTranslation } from "react-i18next";
import { ArrowRight, Check, Lock, MapPin } from "lucide-react";
import { KNOWN_PLANTS, resolvePlantAndLocation } from "@/utils/plantResolver";
import type { PurchaseOrder } from "@/types/email";
import { useMediaQuery } from "@/hooks/useMediaQuery";
import { useAuthStore } from "@/store/authStore";
import { cn } from "@/utils/cn";

export interface PlantStats {
  totalOrders: number;
  readyOrders: number;
  historicalOrders: number;
  isUnlocked: boolean;
  locationsCount: number;
  locationsList: string[];
}

interface PlantAccordionShowcaseProps {
  orders: PurchaseOrder[];
  onSelectPlant: (plantId: string, location?: string) => void;
  onOpenWithPO?: (plantId: string, poNumber: string) => void;
  onSwitchToGlobalView?: () => void;
  isSupplier?: boolean;
  ctaLabel?: string;
}

const EMPTY_STATS: PlantStats = {
  totalOrders: 0,
  readyOrders: 0,
  historicalOrders: 0,
  isUnlocked: false,
  locationsCount: 0,
  locationsList: [],
};

/** "Omega Line Ltd" → "Omega Line" (for the vertical label). */
const shortName = (name: string) => name.replace(/\s+ltd\.?$/i, "");

/**
 * Destination plant selection. Static: nothing moves or fades.
 *
 * Desktop (≥ 1024 px): five equal fixed-width columns filling the window height,
 *   each with a code tag, vertical name and active-order count (or Locked · 0 POs).
 *   The selected column also shows its store chips and the "View plant orders" button
 *   at the bottom.
 * Below 1024 px: stacked rows; the selected row shows location, stores and the button.
 * Selected colour follows the role: navy for admins, emerald for suppliers.
 * Locked (no POs yet): grey. Click selects, double-click / Enter opens, arrow keys move
 * the selection.
 */
export default function PlantAccordionShowcase({ orders, onSelectPlant, ctaLabel }: PlantAccordionShowcaseProps) {
  const { t } = useTranslation("purchaseOrders");
  const cta = ctaLabel ?? t("gateway.ctaDefault");
  const isStacked = !useMediaQuery("(min-width: 1024px)");
  const role = useAuthStore((s) => s.user?.role);
  const isAdmin = role === "ADMIN" || role === "SUPER_ADMIN";

  // Selected-plant colours by role: navy for admins, emerald for suppliers (as in the sidebar).
  const palette = isAdmin
    ? {
        selectedBg: "bg-brand-900",
        selectedMuted: "text-blue-100",
        ring: "focus-visible:ring-primary",
        button: "bg-brand-900 text-white hover:bg-brand-800",
        buttonOnSelected: "bg-white text-brand-900 hover:bg-blue-50 focus-visible:ring-offset-brand-900",
        checkText: "text-brand-900",
      }
    : {
        selectedBg: "bg-emerald-600",
        selectedMuted: "text-emerald-50",
        ring: "focus-visible:ring-emerald-500",
        button: "bg-emerald-600 text-white hover:bg-emerald-700",
        buttonOnSelected: "bg-white text-emerald-700 hover:bg-emerald-50 focus-visible:ring-offset-emerald-600",
        checkText: "text-emerald-700",
      };

  const plantStats = useMemo(() => {
    const stats: Record<string, PlantStats> = {};
    const locSets: Record<string, Set<string>> = {};
    Object.keys(KNOWN_PLANTS).forEach((id) => {
      stats[id] = { ...EMPTY_STATS, locationsList: [] };
      locSets[id] = new Set();
    });

    orders.forEach((po) => {
      if (po.status === "CANCELLED") return;
      const dest = po.delivery_address || po.destination || po.client_code;
      const res = resolvePlantAndLocation(dest, po.client_code);
      const group = res.plantGroup;
      if (!stats[group]) return;
      // Any PO ever received (active or completed) unlocks the plant and registers its store.
      stats[group].historicalOrders += 1;
      stats[group].isUnlocked = true;
      locSets[group].add(res.storageLocation || "0101");
      if (po.status !== "COMPLETED") {
        stats[group].totalOrders += 1;
        stats[group].readyOrders += 1;
      }
    });

    Object.keys(stats).forEach((k) => {
      stats[k].locationsCount = locSets[k].size;
      stats[k].locationsList = Array.from(locSets[k]).sort();
    });
    return stats;
  }, [orders]);

  const plantIds = Object.keys(KNOWN_PLANTS);
  const unlockedIds = plantIds.filter((id) => plantStats[id]?.isUnlocked);

  // Default: the unlocked plant with the most active orders.
  const defaultPlantId = useMemo(() => {
    let best = "";
    let max = -1;
    unlockedIds.forEach((id) => {
      if (plantStats[id].totalOrders > max) {
        max = plantStats[id].totalOrders;
        best = id;
      }
    });
    return best;
  }, [plantStats, unlockedIds]);

  const [selectedId, setSelectedId] = useState<string>(defaultPlantId);
  useEffect(() => {
    if (!selectedId || !plantStats[selectedId]?.isUnlocked) setSelectedId(defaultPlantId);
  }, [plantStats, selectedId, defaultPlantId]);

  const panelRefs = useRef<Record<string, HTMLDivElement | null>>({});

  // Radio-group keyboard behaviour: arrows move the selection,
  // Enter opens the plant's orders, Space selects.
  const handleKeyDown = (e: React.KeyboardEvent, plantId: string) => {
    if (e.target !== e.currentTarget) return; // keys on the chips / button inside
    if (e.key === "Enter") {
      e.preventDefault();
      if (plantStats[plantId]?.isUnlocked) onSelectPlant(plantId);
      return;
    }
    if (e.key === " ") {
      e.preventDefault();
      if (plantStats[plantId]?.isUnlocked) setSelectedId(plantId);
      return;
    }
    const forward = e.key === "ArrowRight" || e.key === "ArrowDown";
    const backward = e.key === "ArrowLeft" || e.key === "ArrowUp";
    if (!forward && !backward) return;
    e.preventDefault();
    if (unlockedIds.length === 0) return;
    const idx = unlockedIds.indexOf(plantId);
    const next = unlockedIds[(idx + (forward ? 1 : -1) + unlockedIds.length) % unlockedIds.length];
    setSelectedId(next);
    panelRefs.current[next]?.focus();
  };

  /* ── Shared pieces ─────────────────────────────────────────── */

  const codeTag = (code: string, selected: boolean, unlocked: boolean) => (
    <span
      className={cn(
        "inline-block shrink-0 rounded-md border px-2 py-0.5 font-mono text-xs uppercase tracking-[0.06em]",
        selected
          ? "border-white/30 text-white"
          : unlocked
          ? "border-slate-200 text-slate-600"
          : "border-slate-200 text-slate-400"
      )}
    >
      {code}
    </span>
  );

  // Only shown on the selected plant, so always on the coloured background.
  const storeChips = (plantId: string, plantName: string, stores: string[], centered = false) =>
    stores.length > 0 && (
      <div className={cn("flex flex-wrap items-center gap-1.5", centered && "justify-center")}>
        <span className={cn("mr-1 text-xs", palette.selectedMuted)}>{t("gateway.stores")}</span>
        {stores.map((loc) => (
          <button
            key={loc}
            type="button"
            onClick={(e) => {
              e.stopPropagation();
              onSelectPlant(plantId, loc);
            }}
            onDoubleClick={(e) => e.stopPropagation()}
            title={t("gateway.storeTitle", { plant: plantName, store: loc })}
            className="cursor-pointer rounded-md border border-white/30 px-2 py-0.5 font-mono text-xs text-white hover:bg-white/10 focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-white"
          >
            {loc}
          </button>
        ))}
      </div>
    );

  const openButton = (plantId: string, stats: PlantStats, selected: boolean, widthClass: string) => (
    <button
      type="button"
      disabled={!stats.isUnlocked}
      onClick={(e) => {
        e.stopPropagation();
        onSelectPlant(plantId);
      }}
      onDoubleClick={(e) => e.stopPropagation()}
      className={cn(
        "inline-flex min-h-11 shrink-0 items-center justify-center gap-2 rounded-lg px-4 py-2 text-center font-heading text-sm font-semibold focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-offset-2",
        widthClass,
        !stats.isUnlocked
          ? "cursor-not-allowed bg-slate-200 text-slate-500"
          : selected
          ? cn("cursor-pointer focus-visible:ring-white", palette.buttonOnSelected)
          : cn("cursor-pointer", palette.button, palette.ring)
      )}
    >
      {stats.isUnlocked ? (
        <>
          {t("gateway.cta", { label: cta, count: stats.totalOrders })}
          <ArrowRight className="h-4 w-4 shrink-0" aria-hidden="true" />
        </>
      ) : (
        t("gateway.lockedCta")
      )}
    </button>
  );

  const checkCircle = (
    <span className={cn("inline-flex h-6 w-6 shrink-0 items-center justify-center rounded-full bg-white", palette.checkText)}>
      <Check className="h-4 w-4" aria-hidden="true" />
    </span>
  );

  return (
    <div className="w-full space-y-4">
      <div>
        <h2 className="text-lg font-semibold text-slate-900">{t("gateway.selectHeading")}</h2>
        <p className="mt-0.5 text-sm text-slate-500">{t("gateway.selectHint")}</p>
      </div>

      <div
        role="radiogroup"
        aria-label={t("gateway.selectHeading")}
        className={cn(
          "w-full overflow-hidden rounded-xl border border-slate-200 bg-white",
          isStacked ? "flex flex-col" : "grid h-[clamp(480px,calc(100vh-172px),760px)] grid-cols-5"
        )}
      >
        {plantIds.map((plantId, index) => {
          const plant = KNOWN_PLANTS[plantId];
          const stats = plantStats[plantId] || EMPTY_STATS;
          const isUnlocked = stats.isUnlocked;
          const isSelected = isUnlocked && selectedId === plantId;

          const panelProps = {
            ref: (el: HTMLDivElement | null) => {
              panelRefs.current[plantId] = el;
            },
            role: "radio" as const,
            "aria-checked": isSelected,
            "aria-disabled": !isUnlocked,
            "aria-label": `${plant.name} (${plant.defaultCode})`,
            tabIndex: isUnlocked && (isSelected || (!selectedId && plantId === unlockedIds[0])) ? 0 : -1,
            onClick: () => isUnlocked && setSelectedId(plantId),
            onDoubleClick: () => isUnlocked && onSelectPlant(plantId),
            onKeyDown: (e: React.KeyboardEvent) => handleKeyDown(e, plantId),
            title: isUnlocked
              ? t("gateway.openTitle", { plant: plant.name, count: stats.totalOrders })
              : t("gateway.lockedTitle", { plant: plant.name }),
          };

          const tone = isSelected
            ? cn(palette.selectedBg, "text-white focus-visible:ring-white")
            : isUnlocked
            ? cn("cursor-pointer bg-white text-slate-900 hover:bg-slate-50", palette.ring)
            : "cursor-not-allowed bg-slate-50 text-slate-400";
          const muted = isSelected ? palette.selectedMuted : isUnlocked ? "text-slate-500" : "text-slate-400";

          /* ── Narrow screens: stacked rows ── */
          if (isStacked) {
            return (
              <div
                key={plantId}
                {...panelProps}
                className={cn(
                  "outline-none focus-visible:ring-2 focus-visible:ring-inset",
                  index > 0 && "border-t border-slate-200",
                  tone
                )}
              >
                <div className="flex min-h-[72px] items-center gap-4 px-4 py-3">
                  <div className="flex min-w-0 flex-1 items-center gap-3">
                    {codeTag(plant.defaultCode, isSelected, isUnlocked)}
                    <span className="truncate font-heading text-base font-semibold">{plant.name}</span>
                  </div>
                  {isUnlocked ? (
                    <div className="flex shrink-0 items-center gap-3 text-right">
                      <div>
                        <div className="font-heading text-2xl font-bold leading-none tabular-nums">{stats.totalOrders}</div>
                        <div className={cn("mt-1 text-xs", muted)}>{t("gateway.activeOrders")}</div>
                      </div>
                      {isSelected && checkCircle}
                    </div>
                  ) : (
                    <div className="flex shrink-0 items-center gap-1.5 text-xs">
                      <Lock className="h-3.5 w-3.5" aria-hidden="true" />
                      {t("gateway.locked")} · {t("gateway.zeroPos")}
                    </div>
                  )}
                </div>
                {isSelected && (
                  <div className="space-y-3 px-4 pb-4">
                    <div className={cn("flex items-center gap-1 text-sm", muted)}>
                      <MapPin className="h-3.5 w-3.5 shrink-0" aria-hidden="true" />
                      {t("gateway.locationCountry", { location: plant.location })}
                    </div>
                    {storeChips(plantId, plant.name, stats.locationsList)}
                    {openButton(plantId, stats, true, "w-full sm:w-auto")}
                  </div>
                )}
              </div>
            );
          }

          /* ── Desktop: five equal static columns ── */
          return (
            <div
              key={plantId}
              {...panelProps}
              className={cn(
                "flex h-full min-w-0 flex-col items-center gap-4 overflow-hidden px-3 py-6 outline-none focus-visible:z-10 focus-visible:ring-2 focus-visible:ring-inset",
                index > 0 && "border-l border-slate-200",
                tone
              )}
            >
              <div className="flex flex-col items-center gap-2">
                {codeTag(plant.defaultCode, isSelected, isUnlocked)}
                {!isUnlocked && <Lock className="h-4 w-4" aria-hidden="true" />}
                {isSelected && checkCircle}
              </div>
              <div className="flex min-h-0 flex-1 items-center justify-center overflow-hidden">
                <span
                  className="max-h-full font-heading text-sm font-semibold uppercase tracking-[0.12em]"
                  style={{ writingMode: "vertical-rl", transform: "rotate(180deg)" }}
                >
                  {shortName(plant.name)}
                </span>
              </div>
              {isUnlocked ? (
                <div
                  className={cn(
                    "min-w-[56px] rounded-lg border px-2 py-2 text-center",
                    isSelected ? "border-white/15 bg-white/10" : "border-slate-200 bg-slate-50"
                  )}
                >
                  <div className="font-heading text-2xl font-bold leading-none tabular-nums">{stats.totalOrders}</div>
                  <div className={cn("mt-1 text-xs", muted)}>{t("gateway.activeShort")}</div>
                </div>
              ) : (
                <div className="rounded-lg border border-slate-200 bg-white px-2 py-2 text-center text-xs leading-tight">
                  <Lock className="mx-auto mb-1 h-4 w-4" aria-hidden="true" />
                  <div>{t("gateway.locked")}</div>
                  <div>{t("gateway.zeroPos")}</div>
                </div>
              )}
              {isSelected && (
                <div className="w-full space-y-3">
                  {storeChips(plantId, plant.name, stats.locationsList, true)}
                  {openButton(plantId, stats, true, "w-full")}
                </div>
              )}
            </div>
          );
        })}
      </div>
    </div>
  );
}
