/**
 * Supplier Onboarding & Management Page — Admin Portal
 * Complete CRUD Operations: Create, Read, Update, Delete & Active/Inactive Status Toggle.
 */

import { useState, useEffect, useRef } from "react";
import {
  Search,
  Plus,
  CheckCircle2,
  MapPin,
  X,
  Edit2,
  Trash2,
  AlertTriangle,
  BellRing,
  ChevronLeft,
  ChevronRight,
  Archive,
  RotateCcw,
  Lock,
  ShieldCheck,
  Eye,
  EyeOff,
  Camera,
  Loader2,
  KeyRound,
} from "lucide-react";
import { useQuery, useQueryClient } from "@tanstack/react-query";
import { supplierApi } from "@/services/supplierApi";
import {
  recordSupplierFieldChanges,
  recordSupplierDeleteEvent,
} from "@/utils/supplierFieldUpdates";
import { compressAndEncodeImage } from "@/utils/image";
import { usePageSize } from "@/hooks/usePageSize";
import PageHeader from "@/components/ui/PageHeader";
import ConfirmDialog from "@/components/ui/ConfirmDialog";
import CredentialsDialog, { type IssuedLogin } from "@/components/suppliers/CredentialsDialog";
import { getErrorMessage } from "@/services/apiError";

export interface SupplierItem {
  id: string;
  name: string;
  supplier_code: string;
  email: string;
  contact_name?: string;
  phone?: string;
  country?: string;
  category?: string;
  profile_picture_url?: string;
  tax_id?: string;
  address?: string;
  current_hu_number?: string;
  preferred_language?: string;
  hu_locked?: boolean;
  is_active: boolean;
  is_deleted?: boolean;
  deleted_at?: string | null;
  onboarded_at: string;
  updated_at?: string;
  recently_updated_by_supplier?: boolean;
  last_profile_updated_at?: string;
  total_pos?: number;
  latest_po_date?: string | null;
  detected_via?: string | null;
  is_pending_approval?: boolean;
  has_credentials_issued?: boolean;
  temporary_password?: string | null;
  temp_password_expires_at?: string | null;
  requires_password_change?: boolean;
}

export default function Suppliers() {
  const queryClient = useQueryClient();
  const [suppliers, setSuppliers] = useState<SupplierItem[]>([]);

  // Live query from PostgreSQL backend API (/api/v1/suppliers)
  // Automatically refetches every 5s to pick up newly parsed suppliers from incoming emails
  const { data: serverSuppliers, refetch } = useQuery({
    queryKey: ["suppliers"],
    queryFn: () => supplierApi.list(),
    refetchInterval: 5000,
  });

  useEffect(() => {
    if (serverSuppliers) {
      setSuppliers(serverSuppliers);
    }
  }, [serverSuppliers]);

  const [search, setSearch] = useState("");
  const [statusFilter, setStatusFilter] = useState<"ALL" | "ACTIVE" | "INACTIVE" | "ARCHIVED">("ALL");
  const [toastMessage, setToastMessage] = useState<string | null>(null);

  // Sorting State
  const [sortBy, setSortBy] = useState<"name" | "code" | "recent" | "pos">("name");

  // Avatar Upload Refs & State for Grid Cards & Modals
  const cardFileInputRef = useRef<HTMLInputElement>(null);
  const [avatarUploadTarget, setAvatarUploadTarget] = useState<SupplierItem | null>(null);
  const [isUploadingCardAvatar, setIsUploadingCardAvatar] = useState(false);

  const handleTriggerCardAvatarUpload = (supplier: SupplierItem) => {
    setAvatarUploadTarget(supplier);
    cardFileInputRef.current?.click();
  };

  const handleCardAvatarFileSelect = async (e: React.ChangeEvent<HTMLInputElement>) => {
    const file = e.target.files?.[0];
    if (!file || !avatarUploadTarget) return;

    if (!file.type.startsWith("image/")) {
      showToast("Please select a valid image file (PNG, JPG, WebP).");
      return;
    }

    setIsUploadingCardAvatar(true);
    try {
      const dataUrl = await compressAndEncodeImage(file);
      await supplierApi.uploadAvatar(avatarUploadTarget.id, dataUrl);
      await queryClient.invalidateQueries({ queryKey: ["suppliers"] });
      refetch();
      showToast(`Profile picture updated for ${avatarUploadTarget.name}!`);
    } catch (err: any) {
      console.error("Failed to update avatar:", err);
      showToast(err?.response?.data?.detail || err?.message || "Failed to upload profile picture.");
    } finally {
      setIsUploadingCardAvatar(false);
      setAvatarUploadTarget(null);
      if (cardFileInputRef.current) cardFileInputRef.current.value = "";
    }
  };

  // Modals
  const [deletingSupplier, setDeletingSupplier] = useState<SupplierItem | null>(null);

  // Admin Security Verification State for Deletion
  const [adminPasswordInput, setAdminPasswordInput] = useState("");
  const [adminAuthError, setAdminAuthError] = useState<string | null>(null);
  const [isDeleting, setIsDeleting] = useState(false);
  const [showAdminPassword, setShowAdminPassword] = useState(false);
  const [restoringId, setRestoringId] = useState<string | null>(null);

  const handleOpenDeleteModal = (supplier: SupplierItem) => {
    setDeletingSupplier(supplier);
    setAdminPasswordInput("");
    setAdminAuthError(null);
    setShowAdminPassword(false);
  };

  // ─── DELETE / ARCHIVE (WITH REAL ADMIN VERIFICATION) ────────
  const handleDeleteConfirm = async (e: React.FormEvent) => {
    e.preventDefault();
    if (!deletingSupplier) return;

    if (!adminPasswordInput.trim()) {
      setAdminAuthError("Please enter your administrator password to proceed.");
      return;
    }

    setIsDeleting(true);
    setAdminAuthError(null);

    const name = deletingSupplier.name;
    const code = deletingSupplier.supplier_code;

    try {
      await supplierApi.delete(deletingSupplier.id, adminPasswordInput.trim());
      await queryClient.invalidateQueries({ queryKey: ["suppliers"] });
      refetch();

      recordSupplierDeleteEvent({
        id: deletingSupplier.id,
        supplier_code: code,
        name,
      });

      showToast(`Partner ${name} (${code}) archived. You can restore them anytime from the Archived tab.`);
      setDeletingSupplier(null);
      setAdminPasswordInput("");
      setAdminAuthError(null);
      setShowAdminPassword(false);
    } catch (err: any) {
      console.error("Backend delete verification failed:", err);
      const errorMsg =
        err?.response?.data?.detail ||
        err?.message ||
        "Security Verification Failed: Invalid Admin Password. Access Denied.";
      setAdminAuthError(errorMsg);
    } finally {
      setIsDeleting(false);
    }
  };

  // ─── RESTORE SUPPLIER PARTNER ────────────────────────────────
  const handleRestoreSupplier = async (supplier: SupplierItem) => {
    setRestoringId(supplier.id);
    try {
      await supplierApi.restore(supplier.id);
      await queryClient.invalidateQueries({ queryKey: ["suppliers"] });
      refetch();

      showToast(`Restored partner ${supplier.name} (${supplier.supplier_code}) and all records successfully!`);
    } catch (err: any) {
      console.error("Restore failed:", err);
      showToast(err?.response?.data?.detail || "Failed to restore partner.");
    } finally {
      setRestoringId(null);
    }
  };

  // ─── REISSUE LOGIN (new temporary password in Keycloak) ──────
  const [reissueTarget, setReissueTarget] = useState<SupplierItem | null>(null);
  const [isReissuing, setIsReissuing] = useState(false);
  const [reissued, setReissued] = useState<IssuedLogin | null>(null);

  const handleReissueConfirm = async () => {
    if (!reissueTarget) return;
    setIsReissuing(true);
    try {
      const cred = await supplierApi.activateAndGenerateCredentials(reissueTarget.id);
      setReissued({
        name: cred.name,
        supplier_code: cred.supplier_code,
        username: cred.username,
        email: cred.email,
        temporary_password: cred.temporary_password,
        portal_url: cred.portal_url,
        credentials_emailed: cred.credentials_emailed,
      });
      setReissueTarget(null);
      await queryClient.invalidateQueries({ queryKey: ["suppliers"] });
    } catch (err) {
      setReissueTarget(null);
      showToast(getErrorMessage(err, "Could not reissue the login. Check that Keycloak is running and try again."));
    } finally {
      setIsReissuing(false);
    }
  };

  const handleAcknowledgeSupplierUpdate = (supplier: SupplierItem, silent = false) => {
    if (silent && !supplier.recently_updated_by_supplier) return;
    setSuppliers((prev) =>
      prev.map((s) => (s.id === supplier.id ? { ...s, recently_updated_by_supplier: false } : s))
    );
    if (!silent) showToast(`Acknowledged profile updates for ${supplier.name} (${supplier.supplier_code})`);
  };

  const showToast = (msg: string) => {
    setToastMessage(msg);
    setTimeout(() => setToastMessage(null), 4000);
  };

  const handleToggleActive = async (supplier: SupplierItem) => {
    const nextStatus = !supplier.is_active;
    recordSupplierFieldChanges(supplier, { is_active: nextStatus });
    try {
      await supplierApi.update(supplier.id, { is_active: nextStatus });
      await queryClient.invalidateQueries({ queryKey: ["suppliers"] });
      refetch();
      showToast(
        `${supplier.name} is now marked as ${nextStatus ? "ACTIVE PARTNER" : "INACTIVE / SUSPENDED"}`
      );
    } catch (err) {
      console.warn("Backend status update failed:", err);
      showToast("Failed to update status on server.");
    }
  };

  // ─── FILTERING ────────────────────────────────────────────────
  const activeCount = suppliers.filter((s) => !s.is_deleted && s.is_active).length;
  const inactiveCount = suppliers.filter((s) => !s.is_deleted && !s.is_active).length;
  const archivedCount = suppliers.filter((s) => Boolean(s.is_deleted)).length;

  const filteredSuppliers = suppliers.filter((s) => {
    if (statusFilter === "ACTIVE" && (s.is_deleted || !s.is_active)) return false;
    if (statusFilter === "INACTIVE" && (s.is_deleted || s.is_active)) return false;
    if (statusFilter === "ARCHIVED" && !s.is_deleted) return false;
    if (statusFilter === "ALL" && s.is_deleted) return false;

    if (!search) return true;
    const q = search.toLowerCase();
    return (
      s.name.toLowerCase().includes(q) ||
      s.supplier_code.toLowerCase().includes(q) ||
      s.email.toLowerCase().includes(q) ||
      (s.contact_name && s.contact_name.toLowerCase().includes(q)) ||
      (s.category && s.category.toLowerCase().includes(q))
    );
  });

  const getAvatarFallbackBg = (name: string) => {
    const colors = [
      "bg-sky-100 text-sky-700 border-sky-200",
      "bg-amber-100 text-amber-800 border-amber-200",
      "bg-emerald-100 text-emerald-800 border-emerald-200",
      "bg-purple-100 text-purple-800 border-purple-200",
      "bg-rose-100 text-rose-800 border-rose-200",
      "bg-indigo-100 text-indigo-800 border-indigo-200",
    ];
    let hash = 0;
    for (let i = 0; i < (name || "").length; i++) {
      hash = name.charCodeAt(i) + ((hash << 5) - hash);
    }
    return colors[Math.abs(hash) % colors.length];
  };

  const sortedSuppliers = [...filteredSuppliers].sort((a, b) => {
    if (sortBy === "name") {
      return (a.name || "").localeCompare(b.name || "");
    }
    if (sortBy === "code") {
      return (a.supplier_code || "").localeCompare(b.supplier_code || "");
    }
    if (sortBy === "recent") {
      return new Date(b.onboarded_at).getTime() - new Date(a.onboarded_at).getTime();
    }
    if (sortBy === "pos") {
      return (b.total_pos || 0) - (a.total_pos || 0);
    }
    return 0;
  });

  // ─── PAGINATION (≥10 rows; grows on tall screens; user choice wins) ──────────
  const [page, setPage] = useState(1);
  const { pageSize: PAGE_SIZE, setPageSize, options: pageSizeOptions } = usePageSize("suppliers", 56, 320);

  useEffect(() => {
    setPage(1);
  }, [search, statusFilter, sortBy, PAGE_SIZE]);

  const totalSuppliers = sortedSuppliers.length;
  const totalPages = Math.ceil(totalSuppliers / PAGE_SIZE) || 1;
  const startItem = totalSuppliers === 0 ? 0 : (page - 1) * PAGE_SIZE + 1;
  const endItem = Math.min(page * PAGE_SIZE, totalSuppliers);
  const paginationText =
    totalSuppliers === 0
      ? "0 of 0"
      : `${startItem.toLocaleString()} to ${endItem.toLocaleString()} of ${totalSuppliers.toLocaleString()}`;

  const paginatedSuppliers = sortedSuppliers.slice(
    (page - 1) * PAGE_SIZE,
    page * PAGE_SIZE
  );


  return (
    <div className="p-4 sm:p-6 space-y-5">
      <PageHeader
        title="Supplier Onboarding & Management"
        actions={
          <a href="/suppliers/new" target="_blank" rel="noopener" className="btn btn-primary">
            <Plus className="h-4 w-4" aria-hidden="true" />
            <span>Onboard new supplier</span>
          </a>
        }
      />

      {/* Toast Alert */}
      {toastMessage && (
        <div className="p-4 bg-emerald-50 border border-emerald-200 text-emerald-900 text-sm rounded-xl flex items-center justify-between shadow-sm animate-in fade-in">
          <div className="flex items-center gap-2">
            <CheckCircle2 className="w-5 h-5 text-emerald-600 shrink-0" />
            <span className="font-medium">{toastMessage}</span>
          </div>
          <button onClick={() => setToastMessage(null)} className="text-emerald-700 hover:text-emerald-900">
            <X className="w-4 h-4" />
          </button>
        </div>
      )}

      {/* Supplier Profile Updates Alert Banner */}
      {suppliers.some((s) => s.recently_updated_by_supplier) && (
        <div className="p-4 bg-amber-50 border border-amber-200 text-amber-900 text-sm rounded-xl flex items-center justify-between shadow-sm animate-in fade-in">
          <div className="flex items-center gap-3">
            <div className="w-9 h-9 bg-amber-100 rounded-lg flex items-center justify-center shrink-0">
              <BellRing className="w-5 h-5 text-amber-600 animate-bounce" />
            </div>
            <div>
              <p className="font-bold text-amber-900">
                Supplier Profile Updates Received!
              </p>
              <p className="text-xs text-amber-800">
                {suppliers.filter((s) => s.recently_updated_by_supplier).map((s) => s.name).join(", ")}{" "}
                recently updated contact details from the Supplier Portal. Review updated cards below.
              </p>
            </div>
          </div>
        </div>
      )}

      {/* Hidden file inputs for avatar uploads */}
      <input
        type="file"
        ref={cardFileInputRef}
        onChange={handleCardAvatarFileSelect}
        accept="image/png,image/jpeg,image/webp"
        className="hidden"
      />

      {/* Directory Control Toolbar (Matching UI Reference) */}
      <div className="bg-white rounded-2xl border border-gray-200/90 shadow-2xs p-3.5 space-y-3">
        <div className="flex flex-col lg:flex-row lg:items-center justify-between gap-3">
          {/* Left: Browse Status & Clear & Sort */}
          <div className="flex flex-wrap items-center gap-3">
            <div className="flex items-center gap-1.5 text-xs">
              <span className="text-gray-400 font-semibold uppercase tracking-wider">Browse:</span>
              <div className="inline-flex rounded-xl bg-gray-100 p-0.5">
                {(["ALL", "ACTIVE", "INACTIVE", "ARCHIVED"] as const).map((st) => (
                  <button
                    key={st}
                    onClick={() => setStatusFilter(st)}
                    className={`px-3 py-1 text-xs font-semibold rounded-lg transition-all ${
                      statusFilter === st
                        ? "bg-white text-gray-900 shadow-xs"
                        : "text-gray-500 hover:text-gray-900"
                    }`}
                  >
                    {st === "ARCHIVED" && <Archive className="w-3 h-3 text-amber-600 inline mr-1" />}
                    {st === "ALL"
                      ? `All Partners (${activeCount + inactiveCount})`
                      : st === "ACTIVE"
                      ? `Active (${activeCount})`
                      : st === "INACTIVE"
                      ? `Inactive (${inactiveCount})`
                      : `Archived (${archivedCount})`}
                  </button>
                ))}
              </div>
              {(statusFilter !== "ALL" || search) && (
                <button
                  onClick={() => {
                    setStatusFilter("ALL");
                    setSearch("");
                  }}
                  className="text-xs text-brand-600 hover:text-brand-800 font-semibold underline underline-offset-2 ml-1"
                >
                  Clear
                </button>
              )}
            </div>

            <div className="h-4 w-[1px] bg-gray-200 hidden sm:block" />

            {/* Sort by dropdown */}
            <div className="flex items-center gap-1.5 text-xs">
              <span className="text-gray-400 font-semibold uppercase tracking-wider">Sort by:</span>
              <select
                value={sortBy}
                onChange={(e) => setSortBy(e.target.value as any)}
                aria-label="Sort suppliers by"
                className="h-8 px-2.5 text-xs font-semibold rounded-xl border border-gray-200 bg-gray-50 text-gray-800 focus:outline-none focus:ring-1 focus:ring-brand-500 focus:bg-white"
              >
                <option value="name">Supplier Name (A-Z)</option>
                <option value="code">Supplier Code</option>
                <option value="recent">Most Recently Added</option>
                <option value="pos">Total Orders</option>
              </select>
            </div>
          </div>

          {/* Right: Search, Pagination, View Switcher */}
          <div className="flex items-center gap-3 justify-between lg:justify-end">
            {/* Search Input */}
            <div className="relative w-full sm:w-64 flex items-center">
              <Search className="absolute left-3 top-1/2 -translate-y-1/2 h-3.5 w-3.5 text-gray-400 pointer-events-none shrink-0" />
              <input
                value={search}
                onChange={(e) => setSearch(e.target.value)}
                placeholder="Search partners..."
                className="h-8 w-full rounded-full border border-gray-200 bg-gray-50/70 pl-9 pr-7 text-xs text-gray-900 placeholder-gray-400 focus:border-brand-500 focus:bg-white focus:outline-none focus:ring-1 focus:ring-brand-500 transition-colors"
              />
              {search && (
                <button
                  type="button"
                  onClick={() => setSearch("")}
                  className="absolute right-2 top-1/2 -translate-y-1/2 p-0.5 text-gray-400 hover:text-gray-600 rounded-full hover:bg-gray-200/60 transition-colors"
                  title="Clear search"
                >
                  <X className="w-3 h-3" />
                </button>
              )}
            </div>

            {/* Pagination snippet */}
            <div className="flex items-center gap-1 text-xs text-gray-500 shrink-0">
              <span className="font-medium text-gray-700 px-1 select-none">{paginationText}</span>
              <button
                onClick={() => setPage((p) => Math.max(1, p - 1))}
                disabled={page <= 1}
                className="w-7 h-7 rounded-lg flex items-center justify-center text-gray-600 hover:bg-gray-100 disabled:opacity-30 disabled:cursor-not-allowed transition-colors"
                title="Previous page"
                aria-label="Previous page"
              >
                <ChevronLeft className="w-3.5 h-3.5" />
              </button>
              <button
                onClick={() => setPage((p) => Math.min(totalPages, p + 1))}
                disabled={page >= totalPages}
                className="w-7 h-7 rounded-lg flex items-center justify-center text-gray-600 hover:bg-gray-100 disabled:opacity-30 disabled:cursor-not-allowed transition-colors"
                title="Next page"
                aria-label="Next page"
              >
                <ChevronRight className="w-3.5 h-3.5" />
              </button>
            </div>
          </div>
        </div>
      </div>
      {/* ─── SUPPLIERS TABLE (LIST VIEW) ─── */}
      <div className="bg-white rounded-2xl border border-slate-200 shadow-2xs overflow-hidden">
        <div className="overflow-auto max-h-[calc(100vh-280px)]">
          <table className="w-full text-left text-xs text-slate-600">
            <thead className="sticky top-0 z-10 bg-slate-50 text-xs font-bold text-slate-500 uppercase tracking-wider border-b border-slate-200 shadow-xs">
              <tr>
                <th className="py-3 px-4">Partner</th>
                <th className="py-3 px-4">HU Sequence</th>
                <th className="py-3 px-4">Country</th>
                <th className="py-3 px-4">Status</th>
                <th className="py-3 px-4 text-right">Actions</th>
              </tr>
            </thead>
            <tbody className="divide-y divide-slate-100">
              {paginatedSuppliers.length === 0 ? (
                <tr>
                  <td colSpan={5} className="py-12 text-center text-slate-400">
                    No suppliers found matching the criteria.
                  </td>
                </tr>
              ) : (
                paginatedSuppliers.map((s) => {
                  const isArchived = Boolean(s.is_deleted);

                  return (
                    <tr
                      key={s.id}
                      className="hover:bg-slate-50/80 transition-colors"
                    >
                      <td className="py-3 px-4">
                        <div className="flex items-center gap-3">
                          <div
                            onClick={() => handleTriggerCardAvatarUpload(s)}
                            className="relative w-9 h-9 rounded-full overflow-hidden border border-slate-200 shrink-0 cursor-pointer group/tblAvatar"
                            title="Click to change photo"
                          >
                            {s.profile_picture_url ? (
                              <img src={s.profile_picture_url} alt={s.name} className="w-full h-full object-cover" />
                            ) : (
                              <div
                                className={`w-full h-full flex items-center justify-center font-bold text-xs uppercase ${getAvatarFallbackBg(
                                  s.name
                                )}`}
                              >
                                {s.name.charAt(0)}
                              </div>
                            )}
                            <div className="absolute inset-0 bg-black/40 opacity-0 group-hover/tblAvatar:opacity-100 flex items-center justify-center text-white transition-opacity">
                              {isUploadingCardAvatar && avatarUploadTarget?.id === s.id ? (
                                <Loader2 className="w-3.5 h-3.5 animate-spin" />
                              ) : (
                                <Camera className="w-3 h-3" />
                              )}
                            </div>
                          </div>
                          <div className="min-w-0">
                            <div className="flex items-center gap-1.5">
                              <a
                                href={`/suppliers/${s.id}/edit`}
                                target="_blank"
                                rel="noopener"
                                onClick={() => handleAcknowledgeSupplierUpdate(s, true)}
                                className="font-semibold text-slate-900 hover:underline block truncate rounded-sm focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-primary"
                              >
                                {s.name}
                              </a>
                              {s.recently_updated_by_supplier && (
                                <button
                                  onClick={() => handleAcknowledgeSupplierUpdate(s)}
                                  className="px-1.5 py-0.5 text-xs font-bold text-amber-900 bg-amber-100 hover:bg-amber-200 border border-amber-300 rounded transition-colors"
                                  title="Profile updated by supplier! Click to acknowledge."
                                >
                                  Updated
                                </button>
                              )}
                            </div>
                            <span className="font-mono text-xs text-slate-400 block">{s.supplier_code}</span>
                          </div>
                        </div>
                      </td>
                      <td className="py-3 px-4 font-mono font-bold text-slate-800">
                        {s.current_hu_number ? `#${s.current_hu_number}` : <span className="text-slate-400 font-normal">Not Set</span>}
                      </td>
                      <td className="py-3 px-4 text-slate-600">
                        {s.country ? (
                          <span className="inline-flex items-center gap-1">
                            <MapPin className="w-3.5 h-3.5 text-slate-400 shrink-0" />
                            {s.country}
                          </span>
                        ) : (
                          "—"
                        )}
                      </td>
                      <td className="py-3 px-4">
                        {isArchived ? (
                          <span className="px-2 py-0.5 rounded-full text-xs font-bold bg-amber-100 text-amber-800 border border-amber-200">
                            Archived
                          </span>
                        ) : (
                          <button
                            onClick={() => handleToggleActive(s)}
                            className={`px-2 py-0.5 rounded-full text-xs font-bold border transition-colors ${
                              s.is_active
                                ? "bg-emerald-50 text-emerald-700 border-emerald-200 hover:bg-emerald-100"
                                : "bg-red-50 text-red-600 border-red-200 hover:bg-red-100"
                            }`}
                          >
                            {s.is_active ? "Active" : "Inactive"}
                          </button>
                        )}
                      </td>
                      <td className="py-3 px-4 text-right">
                        <div className="inline-flex items-center gap-1">
                          {isArchived ? (
                            <button
                              onClick={() => handleRestoreSupplier(s)}
                              disabled={restoringId === s.id}
                              className="inline-flex items-center gap-1 px-2.5 py-1 text-xs font-semibold rounded-lg bg-amber-50 text-amber-700 border border-amber-200 hover:bg-amber-100 disabled:opacity-50 transition-colors"
                              title="Restore Partner"
                            >
                              <RotateCcw className={`w-3.5 h-3.5 ${restoringId === s.id ? "animate-spin" : ""}`} />
                              <span>Restore</span>
                            </button>
                          ) : (
                            <>
                              <a
                                href={`/suppliers/${s.id}/edit`}
                                target="_blank"
                                rel="noopener"
                                onClick={() => handleAcknowledgeSupplierUpdate(s, true)}
                                className="p-1.5 text-slate-400 hover:text-slate-700 rounded-lg hover:bg-slate-100 transition-colors focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-primary"
                                title="Edit (opens in a new tab)"
                                aria-label={`Edit ${s.name}`}
                              >
                                <Edit2 className="w-4 h-4" aria-hidden="true" />
                              </a>
                              <button
                                type="button"
                                onClick={() => setReissueTarget(s)}
                                className="p-1.5 text-slate-400 hover:text-brand-700 rounded-lg hover:bg-brand-50 transition-colors focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-primary"
                                title={s.has_credentials_issued ? "Reissue login" : "Create login"}
                                aria-label={`${s.has_credentials_issued ? "Reissue login for" : "Create login for"} ${s.name}`}
                              >
                                <KeyRound className="w-4 h-4" aria-hidden="true" />
                              </button>
                              <button
                                onClick={() => handleOpenDeleteModal(s)}
                                className="p-1.5 text-slate-400 hover:text-red-600 rounded-lg hover:bg-red-50 transition-colors"
                                title="Archive"
                              >
                                <Trash2 className="w-3.5 h-3.5" />
                              </button>
                            </>
                          )}
                        </div>
                      </td>
                    </tr>
                  );
                })
              )}
            </tbody>
          </table>
        </div>
      </div>

      {/* Bottom Pagination Footer */}
      <div className="flex items-center justify-between px-4 py-3 bg-white rounded-2xl border border-gray-200 shadow-2xs select-none">
        <div className="text-xs text-gray-500 font-medium">
          <span className="font-semibold text-gray-700">{totalSuppliers.toLocaleString()} total suppliers</span>
        </div>

        <div className="flex items-center gap-1 text-xs text-gray-600">
          <label className="flex items-center gap-1.5 pr-2">
            <span>Rows per page</span>
            <select
              value={PAGE_SIZE}
              onChange={(e) => setPageSize(Number(e.target.value))}
              className="h-8 rounded-lg border border-slate-200 bg-white px-2 text-sm"
            >
              {pageSizeOptions.map((n) => (
                <option key={n} value={n}>
                  {n}
                </option>
              ))}
            </select>
          </label>
          <span className="px-2 font-normal tracking-tight text-gray-600">
            {paginationText}
          </span>
          <button
            onClick={() => setPage((p) => Math.max(1, p - 1))}
            disabled={page <= 1}
            className="w-8 h-8 rounded-full flex items-center justify-center text-gray-600 hover:bg-gray-100 disabled:opacity-30 disabled:cursor-not-allowed transition-colors"
            title="Previous page"
            aria-label="Previous page"
          >
            <ChevronLeft className="w-4 h-4" />
          </button>
          <button
            onClick={() => setPage((p) => Math.min(totalPages, p + 1))}
            disabled={page >= totalPages}
            className="w-8 h-8 rounded-full flex items-center justify-center text-gray-600 hover:bg-gray-100 disabled:opacity-30 disabled:cursor-not-allowed transition-colors"
            title="Next page"
            aria-label="Next page"
          >
            <ChevronRight className="w-4 h-4" />
          </button>
        </div>
      </div>

      {/* ─── DELETE / ARCHIVE CONFIRMATION WITH ADMIN VERIFICATION MODAL ──────── */}
      {deletingSupplier && (
        <div className="fixed inset-0 z-50 flex items-center justify-center bg-black/50 backdrop-blur-sm p-4 animate-in fade-in">
          <div className="bg-white rounded-2xl border border-red-100 shadow-2xl w-full max-w-md overflow-hidden p-6 space-y-4">
            <div className="w-12 h-12 bg-red-100 rounded-full flex items-center justify-center mx-auto text-red-600">
              <AlertTriangle className="w-6 h-6" />
            </div>

            <div className="text-center">
              <h3 className="text-lg font-bold text-gray-900">Admin Security Verification Required</h3>
              <p className="text-xs text-gray-500 mt-1">
                You are archiving <strong className="text-gray-900">{deletingSupplier.name}</strong> (<span className="font-mono font-bold text-brand-700">{deletingSupplier.supplier_code}</span>).
              </p>

              <div className="text-xs text-amber-900 bg-amber-50 p-3 rounded-xl border border-amber-200 mt-2.5 text-left space-y-1">
                <div className="font-bold flex items-center gap-1.5 text-amber-800">
                  <ShieldCheck className="w-3.5 h-3.5 text-amber-600 shrink-0" />
                  <span>Automated Backup Protection</span>
                </div>
                <p className="text-amber-800/90 leading-relaxed">
                  All historical purchase orders, emails, and linked records are <strong>100% preserved</strong>. You can safely restore this partner at any time from the <strong>Archived</strong> tab.
                </p>
              </div>
            </div>

            {/* Admin Verification Form */}
            <form onSubmit={handleDeleteConfirm} className="space-y-3 text-left pt-2">
              <div>
                <label className="block text-xs font-semibold text-gray-700 uppercase tracking-wider mb-1">
                  Administrator Password <span className="text-red-500">*</span>
                </label>
                <div className="relative">
                  <input
                    type={showAdminPassword ? "text" : "password"}
                    required
                    autoFocus
                    disabled={isDeleting}
                    value={adminPasswordInput}
                    onChange={(e) => {
                      setAdminPasswordInput(e.target.value);
                      setAdminAuthError(null);
                    }}
                    placeholder="Enter your administrator password..."
                    className="w-full h-10 pl-3 pr-10 text-sm rounded-xl border border-gray-300 focus:border-red-500 focus:outline-none focus:ring-1 focus:ring-red-500 disabled:opacity-50"
                  />
                  <button
                    type="button"
                    tabIndex={-1}
                    onClick={() => setShowAdminPassword((prev) => !prev)}
                    className="absolute right-2.5 top-1/2 -translate-y-1/2 p-1 text-gray-400 hover:text-gray-600 rounded-lg transition-colors focus:outline-none"
                    title={showAdminPassword ? "Hide password" : "Show password"}
                    aria-label={showAdminPassword ? "Hide password" : "Show password"}
                  >
                    {showAdminPassword ? (
                      <EyeOff className="w-4 h-4 text-gray-500" />
                    ) : (
                      <Eye className="w-4 h-4 text-gray-500" />
                    )}
                  </button>
                </div>
                <span className="text-xs text-gray-400 mt-1 flex items-center gap-1">
                  <Lock className="w-3 h-3 text-gray-400" />
                  Direct verification with Keycloak Security Service
                </span>
              </div>

              {adminAuthError && (
                <div className="p-2.5 bg-red-100 text-red-800 text-xs font-semibold rounded-lg border border-red-200">
                  {adminAuthError}
                </div>
              )}

              <div className="flex items-center justify-end gap-3 pt-3 border-t border-gray-100">
                <button
                  type="button"
                  disabled={isDeleting}
                  onClick={() => {
                    setDeletingSupplier(null);
                    setAdminPasswordInput("");
                    setAdminAuthError(null);
                    setShowAdminPassword(false);
                  }}
                  className="px-4 py-2 text-xs font-semibold text-gray-600 hover:bg-gray-100 rounded-xl disabled:opacity-50"
                >
                  Cancel
                </button>
                <button
                  type="submit"
                  disabled={isDeleting}
                  className="px-5 py-2 text-xs font-semibold text-white bg-red-600 hover:bg-red-700 active:bg-red-800 disabled:opacity-50 rounded-xl shadow-sm transition-all flex items-center gap-1.5"
                >
                  {isDeleting && <RotateCcw className="w-3.5 h-3.5 animate-spin" />}
                  <span>{isDeleting ? "Verifying..." : "Verify & Archive Partner"}</span>
                </button>
              </div>
            </form>
          </div>
        </div>
      )}
      <ConfirmDialog
        open={Boolean(reissueTarget)}
        title={reissueTarget?.has_credentials_issued ? "Reissue login?" : "Create login?"}
        confirmLabel={reissueTarget?.has_credentials_issued ? "Reissue login" : "Create login"}
        cancelLabel="Cancel"
        busy={isReissuing}
        onConfirm={handleReissueConfirm}
        onCancel={() => setReissueTarget(null)}
        icon={<KeyRound className="h-5 w-5 text-brand-700" aria-hidden="true" />}
      >
        {reissueTarget && (
          <p>
            {reissueTarget.name} ({reissueTarget.supplier_code}) gets a new temporary password.
            {reissueTarget.has_credentials_issued && " Their current password stops working."} You will see the new
            password once, to send to {reissueTarget.email}.
          </p>
        )}
      </ConfirmDialog>

      <CredentialsDialog login={reissued} onClose={() => setReissued(null)} reason="reissued" />
    </div>
  );
}