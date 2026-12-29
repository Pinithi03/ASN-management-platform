import { useTranslation } from "react-i18next";
import { ChevronLeft, ChevronRight } from "lucide-react";
import { formatNumber } from "@/i18n/format";

export const LIST_PAGE_SIZE = 50;

interface ListPaginationProps {
  /** 1-based. Use clampPage() so a page that no longer exists isn't shown empty. */
  page: number;
  total: number;
  pageSize?: number;
  /** Left side, e.g. "12 shipments". */
  totalLabel: string;
  onPageChange: (page: number) => void;
}

/** The last existing page when `page` is past the end (e.g. after rows were removed). */
export function clampPage(page: number, total: number, pageSize = LIST_PAGE_SIZE): number {
  return Math.min(Math.max(1, page), Math.max(1, Math.ceil(total / pageSize)));
}

/** Footer under a list: total on the left, "1–50 of 120" with arrows on the right. */
export default function ListPagination({ page, total, pageSize = LIST_PAGE_SIZE, totalLabel, onPageChange }: ListPaginationProps) {
  const { t } = useTranslation("common");
  const pages = Math.max(1, Math.ceil(total / pageSize));
  const range =
    total === 0
      ? t("pagination.empty")
      : t("pagination.range", {
          start: formatNumber((page - 1) * pageSize + 1),
          end: formatNumber(Math.min(page * pageSize, total)),
          total: formatNumber(total),
        });
  const arrow =
    "flex h-7 w-7 items-center justify-center rounded-lg text-slate-600 transition-colors hover:bg-slate-200 disabled:cursor-not-allowed disabled:opacity-30 cursor-pointer";

  return (
    <div className="flex shrink-0 select-none items-center justify-between border-t border-slate-200 bg-slate-50 px-4 py-2 text-xs text-slate-500">
      <span className="font-semibold text-slate-700">{totalLabel}</span>
      <div className="flex items-center gap-1 text-slate-600">
        <span className="px-2 tabular-nums">{range}</span>
        <button type="button" className={arrow} disabled={page <= 1} onClick={() => onPageChange(page - 1)} title={t("pagination.previous")} aria-label={t("pagination.previous")}>
          <ChevronLeft className="h-3.5 w-3.5" aria-hidden="true" />
        </button>
        <button type="button" className={arrow} disabled={page >= pages} onClick={() => onPageChange(page + 1)} title={t("pagination.next")} aria-label={t("pagination.next")}>
          <ChevronRight className="h-3.5 w-3.5" aria-hidden="true" />
        </button>
      </div>
    </div>
  );
}
