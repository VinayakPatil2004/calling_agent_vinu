import React, { useCallback, useEffect, useMemo, useRef, useState } from "react";
import { useSearchParams } from "react-router-dom";
import {
  Building2,
  CalendarClock,
  CheckCircle2,
  Clock,
  Download,
  Lock,
  Plus,
  RefreshCw,
  Search,
  Unlock,
  UserCheck,
} from "lucide-react";
import { adminApi, isAbortError, subscribeBookingStream } from "../api/client";
import { useAuth } from "../auth/rbac";
import { useLatestRequest } from "../hooks/useLatestRequest";
import {
  BOOKING_STATUS_OPTIONS,
  PASS_CATEGORIES,
  SOURCE_CHANNEL_OPTIONS,
  createIdempotencyKey,
  executeManualBookingSubmit,
  filterOpenSlots,
  formatIsoToDisplayDate,
  formatPassCategory,
  formatSourceChannel,
  getAllowedBookingActions,
  getTodayIsoLocal,
  isBookingSubmitDisabled,
  resolveBookingStatusFilter,
  resolveCreateModalSlotSelection,
  unwrapBookingResponse,
  validateCenterForm,
  validateManualBookingFields,
  validateSlotGenerateForm,
} from "../utils/bookingContracts";
import { KpiCard } from "../components/ui/KpiCard";
import { AccessibleModal } from "../components/ui/Modal";
import { ConfirmDialog } from "../components/ui/ConfirmDialog";
import {
  EmptyState,
  ErrorBanner,
  LoadingState,
  PageHeader,
  PaginationFooter,
  StatusBadge,
} from "../components/ui/ConsolePrimitives";

const WEEKDAY_LABELS = ["Mon", "Tue", "Wed", "Thu", "Fri", "Sat", "Sun"];
const todayIsoLocal = getTodayIsoLocal;

export function PassBookingsPage() {
  const { hasPermission } = useAuth();
  const canRead = hasPermission("bookings:read");
  const canWrite = hasPermission("bookings:write");
  const [searchParams, setSearchParams] = useSearchParams();

  const { next, isLatest } = useLatestRequest();
  const slotsReq = useLatestRequest();
  const detailReq = useLatestRequest();

  const initialTab = ["bookings", "slots", "centers"].includes(searchParams.get("tab") || "")
    ? searchParams.get("tab")
    : "bookings";
  const [activeTab, setActiveTabState] = useState(initialTab); // "bookings" | "slots" | "centers"
  const [streamMode, setStreamMode] = useState("connecting"); // "live" | "polling" | "connecting"
  const [reloadTick, setReloadTick] = useState(0);
  const [bookingEnabled, setBookingEnabled] = useState(false);
  const [bookingPolicyLoaded, setBookingPolicyLoaded] = useState(false);

  // KPIs
  const [kpis, setKpis] = useState({
    todays_bookings: 0,
    pending_checkins: 0,
    completed_appointments: 0,
    available_slots: 0,
  });

  // Centers shared directory
  const [centers, setCenters] = useState([]);
  const [centersLoading, setCentersLoading] = useState(true);

  // Bookings list state (default statusFilter is "" = All Statuses, preserved in URL params if explicitly chosen)
  const [items, setItems] = useState([]);
  const [total, setTotal] = useState(0);
  const [offset, setOffset] = useState(0);
  const limit = 20;

  const [q, setQ] = useState(() => searchParams.get("q") || "");
  const [appliedQ, setAppliedQ] = useState(() => searchParams.get("q") || "");
  const [centerFilter, setCenterFilter] = useState(() => searchParams.get("center_id") || "");
  const [statusFilter, setStatusFilter] = useState(() => resolveBookingStatusFilter(searchParams.get("status")));
  const [categoryFilter, setCategoryFilter] = useState(() => searchParams.get("pass_category") || "");
  const [channelFilter, setChannelFilter] = useState(() => searchParams.get("source_channel") || "");
  const [slotDateFilter, setSlotDateFilter] = useState(() => searchParams.get("slot_date") || "");
  const [dateFrom, setDateFrom] = useState(() => searchParams.get("date_from") || "");
  const [dateTo, setDateTo] = useState(() => searchParams.get("date_to") || "");

  const setActiveTab = useCallback((nextTab) => {
    setActiveTabState(nextTab);
    setSearchParams((prev) => {
      const nextParams = new URLSearchParams(prev);
      if (nextTab && nextTab !== "bookings") nextParams.set("tab", nextTab);
      else nextParams.delete("tab");
      return nextParams;
    }, { replace: true });
  }, [setSearchParams]);

  // Sync explicit booking filters to URL query params so refresh/navigation preserves selections
  useEffect(() => {
    setSearchParams((prev) => {
      const nextParams = new URLSearchParams(prev);
      const pairs = [
        ["q", appliedQ],
        ["center_id", centerFilter],
        ["status", statusFilter],
        ["pass_category", categoryFilter],
        ["source_channel", channelFilter],
        ["slot_date", slotDateFilter],
        ["date_from", dateFrom],
        ["date_to", dateTo],
      ];
      for (const [k, val] of pairs) {
        if (val) nextParams.set(k, val);
        else nextParams.delete(k);
      }
      return nextParams;
    }, { replace: true });
  }, [appliedQ, centerFilter, statusFilter, categoryFilter, channelFilter, slotDateFilter, dateFrom, dateTo, setSearchParams]);

  const [loading, setLoading] = useState(true);
  const [exporting, setExporting] = useState(false);
  const [error, setError] = useState("");
  const [notice, setNotice] = useState("");

  // Booking detail modal
  const [selected, setSelected] = useState(null);
  const [detailLoading, setDetailLoading] = useState(false);
  const [detailError, setDetailError] = useState("");
  const [actionNotes, setActionNotes] = useState("");
  const [cancelReason, setCancelReason] = useState("");
  const [confirmCancelOpen, setConfirmCancelOpen] = useState(false);
  const [confirmNoShowOpen, setConfirmNoShowOpen] = useState(false);
  const [mutating, setMutating] = useState(false);
  const mutatingRef = useRef(false);

  // Reschedule controls inside detail modal
  const [reschedOpen, setReschedOpen] = useState(false);
  const [reschedCenterId, setReschedCenterId] = useState("");
  const [reschedDate, setReschedDate] = useState(todayIsoLocal());
  const [reschedSlotId, setReschedSlotId] = useState("");
  const [reschedSlots, setReschedSlots] = useState([]);
  const [reschedLoading, setReschedLoading] = useState(false);

  // Create Manual Booking modal
  const [showCreateBooking, setShowCreateBooking] = useState(false);
  const [createBusy, setCreateBusy] = useState(false);
  const [createError, setCreateError] = useState("");
  const [createIdemKey, setCreateIdemKey] = useState("");
  const createBusyRef = useRef(false);
  const [bookingForm, setBookingForm] = useState({
    center_id: "",
    slot_date: todayIsoLocal(),
    slot_id: "",
    applicant_name: "",
    applicant_phone: "",
    pass_category: "open_ended_pass",
    language: "mr-IN",
    notes: "",
  });
  const [bookingModalSlots, setBookingModalSlots] = useState([]);
  const [bookingModalSlotsLoading, setBookingModalSlotsLoading] = useState(false);
  const [createSlotsError, setCreateSlotsError] = useState("");
  const [createTouched, setCreateTouched] = useState({});
  const [createSubmitAttempted, setCreateSubmitAttempted] = useState(false);
  const [nowMs, setNowMs] = useState(() => Date.now());

  // Slots tab state
  const [slotTabCenterId, setSlotTabCenterId] = useState("");
  const [slotTabDateFrom, setSlotTabDateFrom] = useState(todayIsoLocal());
  const [slotTabDateTo, setSlotTabDateTo] = useState("");
  const [slotTabIncludeBlocked, setSlotTabIncludeBlocked] = useState(true);
  const [slotItems, setSlotItems] = useState([]);
  const [slotTotal, setSlotTotal] = useState(0);
  const [slotsLoading, setSlotsLoading] = useState(false);
  const [slotsError, setSlotsError] = useState("");
  const [slotCapDrafts, setSlotCapDrafts] = useState({});
  const [slotMutatingId, setSlotMutatingId] = useState("");

  // Generate Slots modal
  const [showGenerateSlots, setShowGenerateSlots] = useState(false);
  const [genForm, setGenForm] = useState({
    center_id: "",
    date_from: todayIsoLocal(),
    date_to: todayIsoLocal(),
    capacity: "",
    skip_existing: true,
    respect_working_days: true,
  });
  const [genError, setGenError] = useState("");
  const [genBusy, setGenBusy] = useState(false);

  // Center Create/Edit modal
  const [showCenterModal, setShowCenterModal] = useState(false);
  const [editingCenter, setEditingCenter] = useState(null);
  const [centerError, setCenterError] = useState("");
  const [centerBusy, setCenterBusy] = useState(false);
  const [centerForm, setCenterForm] = useState({
    code: "",
    name: "",
    address: "",
    contact_number: "",
    open_time: "09:00",
    close_time: "17:00",
    working_days: [0, 1, 2, 3, 4, 5],
    slot_duration_minutes: 30,
    default_slot_capacity: 10,
    is_active: true,
  });

  const activeCenters = useMemo(() => centers.filter((c) => c.is_active), [centers]);

  const triggerRefresh = useCallback(
    (resetPage = false) => {
      if (resetPage && offset !== 0) {
        setOffset(0);
      } else {
        setReloadTick((n) => n + 1);
      }
    },
    [offset]
  );

  // Load Centers
  useEffect(() => {
    if (!canRead) {
      setCentersLoading(false);
      return;
    }
    const ctrl = new AbortController();
    setCentersLoading(true);
    adminApi
      .listPassCenters({}, ctrl.signal)
      .then((res) => {
        if (ctrl.signal.aborted) return;
        const list = Array.isArray(res?.items) ? res.items : [];
        setCenters(list);
      })
      .catch(() => {
        // Bookings request reports any primary connectivity error
      })
      .finally(() => {
        if (!ctrl.signal.aborted) setCentersLoading(false);
      });
    return () => ctrl.abort();
  }, [canRead, reloadTick]);

  // Load Bookings + KPIs
  useEffect(() => {
    if (!canRead) {
      setLoading(false);
      return;
    }
    if (dateFrom && dateTo && dateFrom > dateTo) {
      setError("Start date cannot be after end date.");
      setLoading(false);
      return;
    }
    const { seq, signal } = next();
    setLoading(true);
    setError("");
    adminApi
      .listBookings(
        {
          q: appliedQ || undefined,
          center_id: centerFilter || undefined,
          status: statusFilter || undefined,
          pass_category: categoryFilter || undefined,
          source_channel: channelFilter || undefined,
          slot_date: slotDateFilter || undefined,
          date_from: dateFrom || undefined,
          date_to: dateTo || undefined,
          limit,
          offset,
        },
        signal
      )
      .then((res) => {
        if (!isLatest(seq)) return;
        setItems(Array.isArray(res?.items) ? res.items : []);
        setTotal(Number(res?.total ?? 0));
        if (typeof res?.booking_enabled === "boolean") {
          setBookingEnabled(res.booking_enabled);
          setBookingPolicyLoaded(true);
        }
        if (res?.kpis && typeof res.kpis === "object") {
          setKpis({
            todays_bookings: Number(res.kpis.todays_bookings ?? 0),
            pending_checkins: Number(res.kpis.pending_checkins ?? 0),
            completed_appointments: Number(res.kpis.completed_appointments ?? 0),
            available_slots: Number(res.kpis.available_slots ?? 0),
          });
        }
      })
      .catch((err) => {
        if (isAbortError(err) || !isLatest(seq)) return;
        setError(err instanceof Error ? err.message : "Failed to load pass bookings.");
      })
      .finally(() => {
        if (isLatest(seq)) setLoading(false);
      });
  }, [
    canRead,
    offset,
    appliedQ,
    centerFilter,
    statusFilter,
    categoryFilter,
    channelFilter,
    slotDateFilter,
    dateFrom,
    dateTo,
    reloadTick,
    next,
    isLatest,
  ]);

  // Load Slots Tab
  useEffect(() => {
    if (!canRead || activeTab !== "slots") return;
    if (slotTabDateFrom && slotTabDateTo && slotTabDateFrom > slotTabDateTo) {
      setSlotsError("Slot start date cannot be after end date.");
      return;
    }
    const { seq, signal } = slotsReq.next();
    setSlotsLoading(true);
    setSlotsError("");
    adminApi
      .listPassSlots(
        {
          center_id: slotTabCenterId || undefined,
          date_from: slotTabDateFrom || undefined,
          date_to: slotTabDateTo || undefined,
          include_blocked: slotTabIncludeBlocked,
          limit: 200,
          offset: 0,
        },
        signal
      )
      .then((res) => {
        if (!slotsReq.isLatest(seq)) return;
        const list = Array.isArray(res?.items) ? res.items : [];
        setSlotItems(list);
        setSlotTotal(Number(res?.total ?? list.length));
        const nextCaps = {};
        for (const s of list) {
          nextCaps[s.slot_id] = String(s.capacity);
        }
        setSlotCapDrafts(nextCaps);
      })
      .catch((err) => {
        if (isAbortError(err) || !slotsReq.isLatest(seq)) return;
        setSlotsError(err instanceof Error ? err.message : "Failed to load slots.");
      })
      .finally(() => {
        if (slotsReq.isLatest(seq)) setSlotsLoading(false);
      });
  }, [
    canRead,
    activeTab,
    slotTabCenterId,
    slotTabDateFrom,
    slotTabDateTo,
    slotTabIncludeBlocked,
    reloadTick,
    slotsReq,
  ]);

  // Authenticated SSE Real-Time Refresh with Bounded 12s Polling Fallback
  useEffect(() => {
    if (!canRead) return;
    const ctrl = new AbortController();
    subscribeBookingStream({
      signal: ctrl.signal,
      onStatusChange: (statusVal) => {
        if (!ctrl.signal.aborted) setStreamMode(statusVal);
      },
      onEvent: (ev) => {
        if (ctrl.signal.aborted) return;
        if (ev?.event === "connected" && ev?.data?.kpis) {
          if (typeof ev.data.booking_enabled === "boolean") {
            setBookingEnabled(ev.data.booking_enabled);
            setBookingPolicyLoaded(true);
          }
          setKpis({
            todays_bookings: Number(ev.data.kpis.todays_bookings ?? 0),
            pending_checkins: Number(ev.data.kpis.pending_checkins ?? 0),
            completed_appointments: Number(ev.data.kpis.completed_appointments ?? 0),
            available_slots: Number(ev.data.kpis.available_slots ?? 0),
          });
          return;
        }
        if (ev?.event && ev.event !== "connected") {
          setReloadTick((n) => n + 1);
        }
      },
    });
    return () => ctrl.abort();
  }, [canRead]);

  useEffect(() => {
    if (!canRead || streamMode !== "polling") return;
    const timer = window.setInterval(() => {
      setReloadTick((n) => n + 1);
    }, 12000);
    return () => window.clearInterval(timer);
  }, [canRead, streamMode]);

  // Keep Asia/Kolkata slot expiration checks fresh while booking/reschedule dialogs are open
  useEffect(() => {
    if (!showCreateBooking && !reschedOpen) return undefined;
    setNowMs(Date.now());
    const timer = window.setInterval(() => {
      setNowMs(Date.now());
    }, 30000);
    return () => window.clearInterval(timer);
  }, [showCreateBooking, reschedOpen]);

  const openBookingSlots = useMemo(
    () => filterOpenSlots(bookingModalSlots, new Date(nowMs)),
    [bookingModalSlots, nowMs]
  );

  const createValidation = useMemo(() => {
    const clock = new Date(nowMs);
    return validateManualBookingFields(bookingForm, {
      availableSlots: openBookingSlots,
      now: clock,
      todayIso: todayIsoLocal(clock),
      requireDate: true,
    });
  }, [bookingForm, openBookingSlots, nowMs]);

  const isCreateSubmitDisabled = isBookingSubmitDisabled({
    busy: createBusy,
    slotsLoading: bookingModalSlotsLoading,
    availableSlots: openBookingSlots,
    form: bookingForm,
    now: new Date(nowMs),
    todayIso: todayIsoLocal(new Date(nowMs)),
  });

  const markCreateTouched = (field) => {
    setCreateTouched((prev) => (prev[field] ? prev : { ...prev, [field]: true }));
  };

  const visibleCreateFieldError = (field) =>
    createSubmitAttempted || createTouched[field] ? createValidation.errors[field] : "";

  // Load Available Slots when Create Booking Modal center/date changes
  useEffect(() => {
    if (!showCreateBooking || !bookingForm.center_id || !bookingForm.slot_date) {
      setBookingModalSlots([]);
      setCreateSlotsError("");
      return;
    }
    if (bookingForm.slot_date < todayIsoLocal()) {
      setBookingModalSlots([]);
      setCreateSlotsError("");
      setBookingForm((prev) => (prev.slot_id ? { ...prev, slot_id: "" } : prev));
      return;
    }
    const ctrl = new AbortController();
    setBookingModalSlotsLoading(true);
    setCreateSlotsError("");
    adminApi
      .listPassSlots(
        {
          center_id: bookingForm.center_id,
          date_from: bookingForm.slot_date,
          date_to: bookingForm.slot_date,
          only_available: true,
          include_blocked: false,
          limit: 100,
        },
        ctrl.signal
      )
      .then((res) => {
        if (ctrl.signal.aborted) return;
        const openSlots = filterOpenSlots(res?.items, new Date());
        setBookingModalSlots(openSlots);
        setBookingForm((prev) => ({
          ...prev,
          slot_id: resolveCreateModalSlotSelection(openSlots, prev.slot_id, new Date()).slotId,
        }));
      })
      .catch((err) => {
        if (ctrl.signal.aborted) return;
        setBookingModalSlots([]);
        setBookingForm((prev) => (prev.slot_id ? { ...prev, slot_id: "" } : prev));
        setCreateSlotsError(
          err instanceof Error ? err.message : "Failed to load open slots for this date."
        );
      })
      .finally(() => {
        if (!ctrl.signal.aborted) setBookingModalSlotsLoading(false);
      });
    return () => ctrl.abort();
  }, [showCreateBooking, bookingForm.center_id, bookingForm.slot_date]);

  // Load Available Slots for Reschedule picker
  useEffect(() => {
    if (!reschedOpen || !reschedCenterId || !reschedDate) {
      setReschedSlots([]);
      return;
    }
    const ctrl = new AbortController();
    setReschedLoading(true);
    adminApi
      .listPassSlots(
        {
          center_id: reschedCenterId,
          date_from: reschedDate,
          date_to: reschedDate,
          only_available: true,
          include_blocked: false,
          limit: 100,
        },
        ctrl.signal
      )
      .then((res) => {
        if (ctrl.signal.aborted) return;
        const rawList = filterOpenSlots(res?.items, new Date());
        const filtered = selected ? rawList.filter((s) => s.slot_id !== selected.slot_id) : rawList;
        setReschedSlots(filtered);
        setReschedSlotId(filtered[0]?.slot_id || "");
      })
      .catch(() => {
        if (!ctrl.signal.aborted) setReschedSlots([]);
      })
      .finally(() => {
        if (!ctrl.signal.aborted) setReschedLoading(false);
      });
    return () => ctrl.abort();
  }, [reschedOpen, reschedCenterId, reschedDate, selected]);

  const openDetail = async (bookingId) => {
    const { seq, signal } = detailReq.next();
    setDetailLoading(true);
    setDetailError("");
    setError("");
    setReschedOpen(false);
    setActionNotes("");
    setCancelReason("");
    try {
      const raw = await adminApi.getBookingDetail(bookingId, signal);
      if (!detailReq.isLatest(seq)) return;
      const detail = unwrapBookingResponse(raw);
      setSelected(detail);
      setReschedCenterId(detail.center_id || "");
      setReschedDate(detail.slot_date || todayIsoLocal());
    } catch (err) {
      if (isAbortError(err) || !detailReq.isLatest(seq)) return;
      setSelected(null);
      setError(err instanceof Error ? err.message : "Failed to load booking details.");
    } finally {
      if (detailReq.isLatest(seq)) setDetailLoading(false);
    }
  };

  const handleSearch = (e) => {
    e.preventDefault();
    const nextQ = q.trim();
    if (nextQ === appliedQ) {
      triggerRefresh(true);
      return;
    }
    setAppliedQ(nextQ);
    if (offset !== 0) setOffset(0);
  };

  const handleFilterChange = (setter) => (value) => {
    setter(value);
    if (offset !== 0) setOffset(0);
  };

  const handleExport = async (fmt) => {
    setExporting(true);
    setError("");
    try {
      const meta = await adminApi.exportBookings(
        {
          q: appliedQ || undefined,
          center_id: centerFilter || undefined,
          status: statusFilter || undefined,
          pass_category: categoryFilter || undefined,
          source_channel: channelFilter || undefined,
          slot_date: slotDateFilter || undefined,
          date_from: dateFrom || undefined,
          date_to: dateTo || undefined,
        },
        fmt
      );
      setNotice(
        meta?.truncated
          ? `Exported ${fmt.toUpperCase()} capped at 5,000 of ${meta.totalCount} matching bookings.`
          : `Exported pass bookings (${fmt.toUpperCase()}).`
      );
    } catch (err) {
      setError(err instanceof Error ? err.message : "Failed to export bookings.");
    } finally {
      setExporting(false);
    }
  };

  const openCreateBookingModal = () => {
    if (!bookingEnabled) {
      setError("New bus pass appointment bookings are currently disabled by administration (PASS_BOOKING_ENABLED=false).");
      return;
    }
    setCreateError("");
    setCreateSlotsError("");
    setCreateTouched({});
    setCreateSubmitAttempted(false);
    setCreateIdemKey(createIdempotencyKey());
    setBookingForm({
      center_id: activeCenters[0]?.center_id || "",
      slot_date: todayIsoLocal(),
      slot_id: "",
      applicant_name: "",
      applicant_phone: "",
      pass_category: "open_ended_pass",
      language: "mr-IN",
      notes: "",
    });
    setShowCreateBooking(true);
  };

  const handleCreateBooking = async (e) => {
    e.preventDefault();
    setCreateError("");
    const submitNow = new Date();
    await executeManualBookingSubmit({
      form: bookingForm,
      availableSlots: openBookingSlots,
      idempotencyKey: createIdemKey,
      busyRef: createBusyRef,
      listPassSlots: adminApi.listPassSlots,
      createBooking: adminApi.createBooking,
      now: submitNow,
      todayIso: todayIsoLocal(submitNow),
      onBusyChange: setCreateBusy,
      onValidationError: (validation) => {
        setCreateSubmitAttempted(true);
        setCreateError(validation.firstError);
      },
      onSlotsRefreshed: (freshSlots, nextSlotId) => {
        setBookingModalSlots(freshSlots);
        setBookingForm((prev) => ({ ...prev, slot_id: nextSlotId }));
      },
      onError: (msg) => {
        setCreateError(msg);
      },
      onSuccess: (created) => {
        setShowCreateBooking(false);
        // Ensure newly created CONFIRMED booking is immediately visible if user was viewing a different status
        if (statusFilter && statusFilter !== "CONFIRMED") {
          setStatusFilter("");
        }
        if (offset !== 0) setOffset(0);
        setNotice(`Appointment ${created.booking_ref} confirmed.`);
        triggerRefresh(true);
      },
    });
  };

  const handleStatusTransition = async (toStatus) => {
    if (!selected || mutatingRef.current) return;
    mutatingRef.current = true;
    setMutating(true);
    setDetailError("");
    try {
      const raw = await adminApi.updateBookingStatus(selected.booking_id, {
        to_status: toStatus,
        notes: actionNotes.trim() || undefined,
      });
      const updated = unwrapBookingResponse(raw);
      setSelected(updated);
      setActionNotes("");
      setConfirmNoShowOpen(false);
      setNotice(`Booking ${updated.booking_ref} updated to ${updated.status}.`);
      triggerRefresh(false);
    } catch (err) {
      setConfirmNoShowOpen(false);
      setDetailError(err instanceof Error ? err.message : "Status update failed.");
    } finally {
      mutatingRef.current = false;
      setMutating(false);
    }
  };

  const handleCancelBooking = async () => {
    if (!selected || mutatingRef.current) return;
    mutatingRef.current = true;
    setMutating(true);
    setDetailError("");
    try {
      const raw = await adminApi.cancelBooking(selected.booking_id, cancelReason.trim());
      const updated = unwrapBookingResponse(raw);
      setSelected(updated);
      setCancelReason("");
      setConfirmCancelOpen(false);
      setNotice(`Booking ${updated.booking_ref} cancelled and slot capacity released.`);
      triggerRefresh(false);
    } catch (err) {
      setConfirmCancelOpen(false);
      setDetailError(err instanceof Error ? err.message : "Failed to cancel booking.");
    } finally {
      mutatingRef.current = false;
      setMutating(false);
    }
  };

  const handleRescheduleBooking = async (e) => {
    e.preventDefault();
    if (!selected || mutatingRef.current) return;
    if (!bookingEnabled) {
      setDetailError("Rescheduling is blocked while new pass bookings are disabled (PASS_BOOKING_ENABLED=false).");
      return;
    }
    if (!reschedSlotId) {
      setDetailError("Select an available target slot to reschedule.");
      return;
    }
    mutatingRef.current = true;
    setMutating(true);
    setDetailError("");
    try {
      const raw = await adminApi.rescheduleBooking(selected.booking_id, {
        new_center_id: reschedCenterId || undefined,
        new_slot_id: reschedSlotId,
        notes: actionNotes.trim() || undefined,
      });
      const updated = unwrapBookingResponse(raw);
      setSelected(updated);
      setReschedOpen(false);
      setActionNotes("");
      setNotice(`Booking ${updated.booking_ref} rescheduled to ${updated.slot_date} ${updated.start_time}.`);
      triggerRefresh(false);
    } catch (err) {
      setDetailError(err instanceof Error ? err.message : "Failed to reschedule booking.");
    } finally {
      mutatingRef.current = false;
      setMutating(false);
    }
  };

  // Slot Management Handlers
  const openGenerateSlotsModal = () => {
    setGenError("");
    setGenForm({
      center_id: slotTabCenterId || activeCenters[0]?.center_id || "",
      date_from: todayIsoLocal(),
      date_to: todayIsoLocal(),
      capacity: "",
      skip_existing: true,
      respect_working_days: true,
    });
    setShowGenerateSlots(true);
  };

  const handleGenerateSlots = async (e) => {
    e.preventDefault();
    const valErr = validateSlotGenerateForm(genForm);
    if (valErr) {
      setGenError(valErr);
      return;
    }
    setGenBusy(true);
    setGenError("");
    try {
      const res = await adminApi.generatePassSlots({
        center_id: genForm.center_id,
        date_from: genForm.date_from,
        date_to: genForm.date_to || genForm.date_from,
        capacity: genForm.capacity ? Number(genForm.capacity) : undefined,
        skip_existing: genForm.skip_existing,
        respect_working_days: genForm.respect_working_days,
      });
      setShowGenerateSlots(false);
      setSlotTabCenterId(genForm.center_id);
      setSlotTabDateFrom(genForm.date_from);
      setSlotTabDateTo(genForm.date_to || "");
      setNotice(
        `Generated ${res.generated_count} slots (${res.skipped_existing} existing skipped, ${res.skipped_non_working_days} off-days skipped).`
      );
      triggerRefresh(false);
    } catch (err) {
      setGenError(err instanceof Error ? err.message : "Failed to generate slots.");
    } finally {
      setGenBusy(false);
    }
  };

  const handleToggleBlockSlot = async (slot) => {
    if (slotMutatingId) return;
    setSlotMutatingId(slot.slot_id);
    setSlotsError("");
    try {
      await adminApi.updatePassSlot(slot.slot_id, { is_blocked: !slot.is_blocked });
      setNotice(`Slot ${slot.slot_date} ${slot.start_time} ${slot.is_blocked ? "unblocked" : "blocked"}.`);
      triggerRefresh(false);
    } catch (err) {
      setSlotsError(err instanceof Error ? err.message : "Failed to update slot block status.");
    } finally {
      setSlotMutatingId("");
    }
  };

  const handleSaveSlotCapacity = async (slot) => {
    if (slotMutatingId) return;
    const rawCap = Number(slotCapDrafts[slot.slot_id]);
    if (!Number.isFinite(rawCap) || rawCap < 1 || rawCap > 1000) {
      setSlotsError("Capacity must be between 1 and 1000.");
      return;
    }
    setSlotMutatingId(slot.slot_id);
    setSlotsError("");
    try {
      await adminApi.updatePassSlot(slot.slot_id, { capacity: rawCap });
      setNotice(`Updated slot capacity to ${rawCap}.`);
      triggerRefresh(false);
    } catch (err) {
      setSlotsError(err instanceof Error ? err.message : "Failed to update slot capacity.");
    } finally {
      setSlotMutatingId("");
    }
  };

  // Center Modal Handlers
  const openCreateCenterModal = () => {
    setEditingCenter(null);
    setCenterError("");
    setCenterForm({
      code: "",
      name: "",
      address: "",
      contact_number: "",
      open_time: "09:00",
      close_time: "17:00",
      working_days: [0, 1, 2, 3, 4, 5],
      slot_duration_minutes: 30,
      default_slot_capacity: 10,
      is_active: true,
    });
    setShowCenterModal(true);
  };

  const openEditCenterModal = (c) => {
    setEditingCenter(c);
    setCenterError("");
    setCenterForm({
      code: c.code,
      name: c.name,
      address: c.address,
      contact_number: "",
      open_time: c.open_time,
      close_time: c.close_time,
      working_days: Array.isArray(c.working_days) ? c.working_days : [0, 1, 2, 3, 4, 5],
      slot_duration_minutes: c.slot_duration_minutes,
      default_slot_capacity: c.default_slot_capacity,
      is_active: Boolean(c.is_active),
    });
    setShowCenterModal(true);
  };

  const toggleWorkingDay = (dayIdx) => {
    setCenterForm((prev) => {
      const has = prev.working_days.includes(dayIdx);
      const nextDays = has
        ? prev.working_days.filter((d) => d !== dayIdx)
        : [...prev.working_days, dayIdx].sort((a, b) => a - b);
      return { ...prev, working_days: nextDays };
    });
  };

  const handleSaveCenter = async (e) => {
    e.preventDefault();
    const isCreate = !editingCenter;
    const valErr = validateCenterForm(centerForm, isCreate);
    if (valErr) {
      setCenterError(valErr);
      return;
    }
    setCenterBusy(true);
    setCenterError("");
    try {
      if (isCreate) {
        await adminApi.createPassCenter({
          code: centerForm.code.trim().toUpperCase(),
          name: centerForm.name.trim(),
          address: centerForm.address.trim(),
          contact_number: centerForm.contact_number.trim() || undefined,
          open_time: centerForm.open_time,
          close_time: centerForm.close_time,
          working_days: centerForm.working_days,
          slot_duration_minutes: Number(centerForm.slot_duration_minutes),
          default_slot_capacity: Number(centerForm.default_slot_capacity),
          is_active: centerForm.is_active,
        });
        setNotice(`Pass center ${centerForm.code.trim().toUpperCase()} created.`);
      } else {
        await adminApi.updatePassCenter(editingCenter.center_id, {
          name: centerForm.name.trim(),
          address: centerForm.address.trim(),
          contact_number: centerForm.contact_number.trim() ? centerForm.contact_number.trim() : undefined,
          open_time: centerForm.open_time,
          close_time: centerForm.close_time,
          working_days: centerForm.working_days,
          slot_duration_minutes: Number(centerForm.slot_duration_minutes),
          default_slot_capacity: Number(centerForm.default_slot_capacity),
          is_active: centerForm.is_active,
        });
        setNotice(`Pass center ${editingCenter.code} updated.`);
      }
      setShowCenterModal(false);
      triggerRefresh(false);
    } catch (err) {
      setCenterError(err instanceof Error ? err.message : "Failed to save pass center.");
    } finally {
      setCenterBusy(false);
    }
  };

  if (!canRead) {
    return (
      <div className="p-6 max-w-6xl mx-auto">
        <ErrorBanner message="You do not have permission (bookings:read) to view Pass Bookings." />
      </div>
    );
  }

  const actions = selected ? getAllowedBookingActions(selected.status) : null;

  return (
    <div className="p-4 sm:p-6 max-w-[1440px] mx-auto space-y-5">
      <PageHeader
        title="Bus Pass Appointment Bookings"
        subtitle="Manage pass counter centers, daily appointment slots, citizen check-ins, reschedules, and audit trails."
        actions={
          <>
            <span
              className="inline-flex items-center gap-1.5 px-2.5 py-1.5 rounded-lg text-[11.5px] font-semibold border"
              style={{
                background: streamMode === "live" ? "var(--color-success-subtle)" : "var(--color-surface-inset)",
                color: streamMode === "live" ? "var(--color-success)" : "var(--color-text-secondary)",
                borderColor: "var(--color-border)",
              }}
            >
              <span
                className={`size-2 rounded-full ${streamMode === "live" ? "live-dot" : ""}`}
                style={{ background: streamMode === "live" ? "var(--color-success)" : "var(--color-text-muted)" }}
              />
              {streamMode === "live" ? "Live SSE" : streamMode === "polling" ? "Auto-Sync (12s)" : "Connecting…"}
            </span>

            <button
              type="button"
              onClick={() => triggerRefresh(false)}
              className="inline-flex items-center gap-1.5 px-3 py-2 rounded-lg text-[12.5px] font-semibold border bg-white btn-press focus-ring"
              style={{ borderColor: "var(--color-border)", color: "var(--color-text-secondary)" }}
            >
              <RefreshCw className="size-3.5" />
              Refresh
            </button>

            {canRead && (
              <>
                <button
                  type="button"
                  disabled={exporting}
                  onClick={() => handleExport("csv")}
                  className="inline-flex items-center gap-1.5 px-3 py-2 rounded-lg text-[12.5px] font-semibold border bg-white btn-press focus-ring"
                  style={{ borderColor: "var(--color-border)", color: "var(--color-text-secondary)" }}
                >
                  <Download className="size-3.5" />
                  Export CSV
                </button>
                <button
                  type="button"
                  disabled={exporting}
                  onClick={() => handleExport("json")}
                  className="inline-flex items-center gap-1.5 px-3 py-2 rounded-lg text-[12.5px] font-semibold border bg-white btn-press focus-ring"
                  style={{ borderColor: "var(--color-border)", color: "var(--color-text-secondary)" }}
                >
                  <Download className="size-3.5" />
                  Export JSON
                </button>
              </>
            )}

            {canWrite && (
              <button
                type="button"
                onClick={openCreateBookingModal}
                disabled={!bookingEnabled || activeCenters.length === 0}
                title={!bookingEnabled ? "New bookings are disabled by server configuration (PASS_BOOKING_ENABLED=false)" : undefined}
                className="inline-flex items-center gap-1.5 px-3.5 py-2 rounded-lg text-[12.5px] font-semibold text-white btn-press focus-ring disabled:opacity-50"
                style={{ background: "var(--color-accent)" }}
              >
                <Plus className="size-4" />
                New Booking
              </button>
            )}
          </>
        }
      />

      {notice && (
        <div
          role="status"
          className="p-3 rounded-lg flex items-center justify-between gap-3 text-[13px] font-medium"
          style={{
            background: "var(--color-success-subtle)",
            border: "1px solid rgba(30, 122, 86, 0.25)",
            color: "var(--color-success)",
          }}
        >
          <span>{notice}</span>
          <button
            type="button"
            onClick={() => setNotice("")}
            className="text-[12px] font-semibold underline focus-ring"
          >
            Dismiss
          </button>
        </div>
      )}

      <ErrorBanner message={error} onRetry={() => triggerRefresh(false)} />

      {bookingPolicyLoaded && !bookingEnabled && (
        <div
          role="status"
          data-testid="booking-disabled-banner"
          className="p-3.5 rounded-xl flex items-start gap-3 text-[13px] border"
          style={{
            background: "var(--color-warning-subtle, #FFF7ED)",
            borderColor: "rgba(200, 109, 45, 0.35)",
            color: "var(--color-warning, #9A3412)",
          }}
        >
          <span className="font-semibold shrink-0">Bookings Disabled:</span>
          <span>
            New bus pass appointment bookings and slot rescheduling are currently disabled (<code>PASS_BOOKING_ENABLED=false</code>). Existing appointments can still be viewed, checked in, completed, marked no-show, or cancelled.
          </span>
        </div>
      )}

      {/* Live KPI Cards */}
      <div className="grid grid-cols-1 sm:grid-cols-2 lg:grid-cols-4 gap-4">
        <KpiCard
          label="Today's Bookings"
          value={kpis.todays_bookings}
          context="Scheduled today (IST)"
          icon={CalendarClock}
          tone="accent"
          liveDot={streamMode === "live"}
          active={activeTab === "bookings" && slotDateFilter === todayIsoLocal()}
          onClick={() => {
            setActiveTab("bookings");
            handleFilterChange(setSlotDateFilter)(
              slotDateFilter === todayIsoLocal() ? "" : todayIsoLocal()
            );
          }}
        />
        <KpiCard
          label="Pending Check-ins"
          value={kpis.pending_checkins}
          context="Confirmed awaiting counter"
          icon={UserCheck}
          tone="blue"
          active={activeTab === "bookings" && statusFilter === "CONFIRMED"}
          onClick={() => {
            setActiveTab("bookings");
            handleFilterChange(setStatusFilter)(
              statusFilter === "CONFIRMED" ? "" : "CONFIRMED"
            );
          }}
        />
        <KpiCard
          label="Completed Appointments"
          value={kpis.completed_appointments}
          context="Issued / fulfilled passes"
          icon={CheckCircle2}
          tone="indigo"
          active={activeTab === "bookings" && statusFilter === "COMPLETED"}
          onClick={() => {
            setActiveTab("bookings");
            handleFilterChange(setStatusFilter)(
              statusFilter === "COMPLETED" ? "" : "COMPLETED"
            );
          }}
        />
        <KpiCard
          label="Available Slots"
          value={kpis.available_slots}
          context="Open capacity ahead"
          icon={Clock}
          tone="neutral"
          active={activeTab === "slots"}
          onClick={() => setActiveTab("slots")}
        />
      </div>

      {/* Sub-navigation Tabs */}
      <div className="flex flex-wrap items-center gap-2 border-b pb-3" style={{ borderColor: "var(--color-border)" }}>
        {[
          { id: "bookings", label: `Bookings Queue (${total})` },
          { id: "slots", label: "Slots & Capacity" },
          { id: "centers", label: `Pass Centers (${centers.length})` },
        ].map((tab) => {
          const active = activeTab === tab.id;
          return (
            <button
              key={tab.id}
              type="button"
              onClick={() => setActiveTab(tab.id)}
              className="px-3.5 py-1.5 rounded-lg text-[13px] font-semibold transition-theme focus-ring"
              style={{
                background: active ? "var(--color-accent)" : "white",
                color: active ? "#FFFFFF" : "var(--color-text-secondary)",
                border: `1px solid ${active ? "var(--color-accent)" : "var(--color-border)"}`,
              }}
            >
              {tab.label}
            </button>
          );
        })}
      </div>

      {/* TAB 1: Bookings Queue */}
      {activeTab === "bookings" && (
        <div className="space-y-4">
          <div className="card space-y-3">
            <form onSubmit={handleSearch} className="grid grid-cols-1 sm:grid-cols-2 lg:grid-cols-6 gap-3">
              <div className="lg:col-span-2 relative">
                <label htmlFor="bk-search" className="sr-only">Search bookings</label>
                <Search
                  className="size-4 absolute left-3 top-1/2 -translate-y-1/2"
                  style={{ color: "var(--color-text-muted)" }}
                />
                <input
                  id="bk-search"
                  type="text"
                  value={q}
                  onChange={(e) => setQ(e.target.value)}
                  placeholder="Ref (PAS-…), name, masked phone, or 10-digit mobile"
                  className="w-full pl-9 pr-3 py-2 text-[13px] rounded-lg border bg-white focus-ring"
                  style={{ borderColor: "var(--color-border)" }}
                />
              </div>

              <div>
                <label htmlFor="bk-filter-center" className="sr-only">Filter by center</label>
                <select
                  id="bk-filter-center"
                  value={centerFilter}
                  onChange={(e) => handleFilterChange(setCenterFilter)(e.target.value)}
                  className="w-full px-3 py-2 text-[13px] rounded-lg border bg-white focus-ring"
                  style={{ borderColor: "var(--color-border)" }}
                >
                  <option value="">All Centers</option>
                  {centers.map((c) => (
                    <option key={c.center_id} value={c.center_id}>
                      {c.code} — {c.name}
                    </option>
                  ))}
                </select>
              </div>

              <div>
                <label htmlFor="bk-filter-status" className="sr-only">Filter by status</label>
                <select
                  id="bk-filter-status"
                  value={statusFilter}
                  onChange={(e) => handleFilterChange(setStatusFilter)(e.target.value)}
                  className="w-full px-3 py-2 text-[13px] rounded-lg border bg-white focus-ring"
                  style={{ borderColor: "var(--color-border)" }}
                >
                  <option value="">All Statuses</option>
                  {BOOKING_STATUS_OPTIONS.map((st) => (
                    <option key={st} value={st}>
                      {st}
                    </option>
                  ))}
                </select>
              </div>

              <div>
                <label htmlFor="bk-filter-category" className="sr-only">Filter by pass category</label>
                <select
                  id="bk-filter-category"
                  value={categoryFilter}
                  onChange={(e) => handleFilterChange(setCategoryFilter)(e.target.value)}
                  className="w-full px-3 py-2 text-[13px] rounded-lg border bg-white focus-ring"
                  style={{ borderColor: "var(--color-border)" }}
                >
                  <option value="">All Pass Types</option>
                  {PASS_CATEGORIES.map((c) => (
                    <option key={c.value} value={c.value}>
                      {c.label}
                    </option>
                  ))}
                </select>
              </div>

              <div>
                <label htmlFor="bk-filter-channel" className="sr-only">Filter by source channel</label>
                <select
                  id="bk-filter-channel"
                  value={channelFilter}
                  onChange={(e) => handleFilterChange(setChannelFilter)(e.target.value)}
                  className="w-full px-3 py-2 text-[13px] rounded-lg border bg-white focus-ring"
                  style={{ borderColor: "var(--color-border)" }}
                >
                  <option value="">All Channels</option>
                  {SOURCE_CHANNEL_OPTIONS.map((ch) => (
                    <option key={ch.value} value={ch.value}>
                      {ch.label}
                    </option>
                  ))}
                </select>
              </div>

              <div className="sm:col-span-2 lg:col-span-6 flex flex-wrap items-center gap-3 pt-1">
                <div className="flex items-center gap-1.5 text-[12px]">
                  <label htmlFor="bk-filter-date" style={{ color: "var(--color-text-secondary)" }}>
                    Appointment Date:
                  </label>
                  <input
                    id="bk-filter-date"
                    type="date"
                    value={slotDateFilter}
                    onChange={(e) => handleFilterChange(setSlotDateFilter)(e.target.value)}
                    className="px-2.5 py-1.5 rounded-lg border bg-white text-[12.5px] focus-ring"
                    style={{ borderColor: "var(--color-border)" }}
                  />
                </div>
                <div className="flex items-center gap-1.5 text-[12px]">
                  <label htmlFor="bk-date-from" style={{ color: "var(--color-text-secondary)" }}>
                    From:
                  </label>
                  <input
                    id="bk-date-from"
                    type="date"
                    value={dateFrom}
                    onChange={(e) => handleFilterChange(setDateFrom)(e.target.value)}
                    className="px-2.5 py-1.5 rounded-lg border bg-white text-[12.5px] focus-ring"
                    style={{ borderColor: "var(--color-border)" }}
                  />
                </div>
                <div className="flex items-center gap-1.5 text-[12px]">
                  <label htmlFor="bk-date-to" style={{ color: "var(--color-text-secondary)" }}>
                    To:
                  </label>
                  <input
                    id="bk-date-to"
                    type="date"
                    value={dateTo}
                    onChange={(e) => handleFilterChange(setDateTo)(e.target.value)}
                    className="px-2.5 py-1.5 rounded-lg border bg-white text-[12.5px] focus-ring"
                    style={{ borderColor: "var(--color-border)" }}
                  />
                </div>

                <button
                  type="submit"
                  className="px-3 py-1.5 rounded-lg text-[12.5px] font-semibold text-white btn-press focus-ring"
                  style={{ background: "var(--color-accent)" }}
                >
                  Apply Filters
                </button>
                <button
                  type="button"
                  onClick={() => {
                    setQ("");
                    setAppliedQ("");
                    setCenterFilter("");
                    setStatusFilter("");
                    setCategoryFilter("");
                    setChannelFilter("");
                    setSlotDateFilter("");
                    setDateFrom("");
                    setDateTo("");
                    setOffset(0);
                  }}
                  className="px-3 py-1.5 rounded-lg text-[12.5px] font-semibold border bg-white focus-ring"
                  style={{ borderColor: "var(--color-border)", color: "var(--color-text-secondary)" }}
                >
                  Reset
                </button>
              </div>
            </form>
          </div>

          {loading ? (
            <LoadingState label="Loading pass bookings…" rows={6} />
          ) : items.length === 0 ? (
            <EmptyState
              icon={CalendarClock}
              title="No pass bookings found"
              description={
                centers.length === 0
                  ? "Create a pass center and generate appointment slots under the Pass Centers & Slots tabs to start accepting appointments."
                  : "Adjust filters or create a manual pass booking for an available counter slot."
              }
            />
          ) : (
            <div className="card p-0 overflow-hidden">
              <div className="table-scroll">
                <table className="w-full text-left border-collapse">
                  <thead>
                    <tr className="border-b" style={{ borderColor: "var(--color-border)" }}>
                      <th scope="col" className="px-4 py-3 text-[11px] font-bold uppercase tracking-wider">Booking Ref</th>
                      <th scope="col" className="px-4 py-3 text-[11px] font-bold uppercase tracking-wider">Applicant</th>
                      <th scope="col" className="px-4 py-3 text-[11px] font-bold uppercase tracking-wider">Masked Phone</th>
                      <th scope="col" className="px-4 py-3 text-[11px] font-bold uppercase tracking-wider">Pass Category</th>
                      <th scope="col" className="px-4 py-3 text-[11px] font-bold uppercase tracking-wider">Center</th>
                      <th scope="col" className="px-4 py-3 text-[11px] font-bold uppercase tracking-wider">Date</th>
                      <th scope="col" className="px-4 py-3 text-[11px] font-bold uppercase tracking-wider">Slot Time</th>
                      <th scope="col" className="px-4 py-3 text-[11px] font-bold uppercase tracking-wider">Status</th>
                      <th scope="col" className="px-4 py-3 text-[11px] font-bold uppercase tracking-wider">Channel</th>
                      <th scope="col" className="px-4 py-3 text-[11px] font-bold uppercase tracking-wider">Created</th>
                    </tr>
                  </thead>
                  <tbody>
                    {items.map((b) => (
                      <tr
                        key={b.booking_id}
                        tabIndex={0}
                        onClick={() => openDetail(b.booking_id)}
                        onKeyDown={(e) => {
                          if (e.key === "Enter" || e.key === " ") {
                            e.preventDefault();
                            openDetail(b.booking_id);
                          }
                        }}
                        className="border-b last:border-b-0 cursor-pointer hover:bg-neutral-50 focus:outline-none focus:bg-neutral-50"
                        style={{ borderColor: "var(--color-border)" }}
                      >
                        <td className="px-4 py-3 font-mono text-[12px] font-bold" style={{ color: "var(--color-accent)" }}>
                          {b.booking_ref}
                        </td>
                        <td className="px-4 py-3 text-[13px] font-medium">{b.applicant_name}</td>
                        <td className="px-4 py-3 font-mono text-[12px]" style={{ color: "var(--color-text-secondary)" }}>
                          {b.phone_masked}
                        </td>
                        <td className="px-4 py-3 text-[12.5px]">{formatPassCategory(b.pass_category)}</td>
                        <td className="px-4 py-3 text-[12.5px]">
                          <span className="font-mono font-semibold">{b.center_code}</span>{" "}
                          <span style={{ color: "var(--color-text-muted)" }}>{b.center_name}</span>
                        </td>
                        <td className="px-4 py-3 font-mono text-[12px]">{b.slot_date}</td>
                        <td className="px-4 py-3 font-mono text-[12px]">
                          {b.start_time}–{b.end_time}
                        </td>
                        <td className="px-4 py-3">
                          <StatusBadge value={b.status} />
                        </td>
                        <td className="px-4 py-3 text-[12px]" style={{ color: "var(--color-text-secondary)" }}>
                          {formatSourceChannel(b.source_channel)}
                        </td>
                        <td className="px-4 py-3 font-mono text-[11.5px]" style={{ color: "var(--color-text-muted)" }}>
                          {b.created_at ? String(b.created_at).slice(0, 16).replace("T", " ") : "—"}
                        </td>
                      </tr>
                    ))}
                  </tbody>
                </table>
              </div>
              <div className="px-4 pb-3">
                <PaginationFooter
                  total={total}
                  limit={limit}
                  offset={offset}
                  onPageChange={setOffset}
                />
              </div>
            </div>
          )}
        </div>
      )}

      {/* TAB 2: Slots & Capacity */}
      {activeTab === "slots" && (
        <div className="space-y-4">
          <div className="card flex flex-wrap items-end justify-between gap-3">
            <div className="flex flex-wrap items-end gap-3">
              <div>
                <label htmlFor="sl-filter-center" className="block text-[11.5px] font-semibold mb-1" style={{ color: "var(--color-text-secondary)" }}>
                  Center
                </label>
                <select
                  id="sl-filter-center"
                  value={slotTabCenterId}
                  onChange={(e) => setSlotTabCenterId(e.target.value)}
                  className="px-3 py-2 text-[13px] rounded-lg border bg-white focus-ring"
                  style={{ borderColor: "var(--color-border)" }}
                >
                  <option value="">All Centers</option>
                  {centers.map((c) => (
                    <option key={c.center_id} value={c.center_id}>
                      {c.code} — {c.name}
                    </option>
                  ))}
                </select>
              </div>
              <div>
                <label htmlFor="sl-filter-from" className="block text-[11.5px] font-semibold mb-1" style={{ color: "var(--color-text-secondary)" }}>
                  Date From
                </label>
                <input
                  id="sl-filter-from"
                  type="date"
                  value={slotTabDateFrom}
                  onChange={(e) => setSlotTabDateFrom(e.target.value)}
                  className="px-3 py-2 text-[13px] rounded-lg border bg-white focus-ring"
                  style={{ borderColor: "var(--color-border)" }}
                />
              </div>
              <div>
                <label htmlFor="sl-filter-to" className="block text-[11.5px] font-semibold mb-1" style={{ color: "var(--color-text-secondary)" }}>
                  Date To
                </label>
                <input
                  id="sl-filter-to"
                  type="date"
                  value={slotTabDateTo}
                  onChange={(e) => setSlotTabDateTo(e.target.value)}
                  className="px-3 py-2 text-[13px] rounded-lg border bg-white focus-ring"
                  style={{ borderColor: "var(--color-border)" }}
                />
              </div>
              <label className="inline-flex items-center gap-2 text-[12.5px] py-2 cursor-pointer">
                <input
                  type="checkbox"
                  checked={slotTabIncludeBlocked}
                  onChange={(e) => setSlotTabIncludeBlocked(e.target.checked)}
                />
                <span>Include blocked slots</span>
              </label>
            </div>

            {canWrite && (
              <button
                type="button"
                onClick={openGenerateSlotsModal}
                disabled={activeCenters.length === 0}
                className="inline-flex items-center gap-1.5 px-3.5 py-2 rounded-lg text-[12.5px] font-semibold text-white btn-press focus-ring disabled:opacity-50"
                style={{ background: "var(--color-accent)" }}
              >
                <Plus className="size-4" />
                Generate Slots
              </button>
            )}
          </div>

          <ErrorBanner message={slotsError} onRetry={() => triggerRefresh(false)} />

          {slotsLoading ? (
            <LoadingState label="Loading pass slots…" rows={5} />
          ) : slotItems.length === 0 ? (
            <EmptyState
              icon={Clock}
              title="No appointment slots configured for this filter"
              description="Use Generate Slots to open daily appointment windows for an active pass center."
            />
          ) : (
            <div className="card p-0 overflow-hidden">
              <div className="px-4 py-2.5 border-b text-[12px] font-medium" style={{ borderColor: "var(--color-border)", color: "var(--color-text-secondary)" }}>
                Showing {slotItems.length} of {slotTotal} slots
              </div>
              <div className="table-scroll">
                <table className="w-full text-left border-collapse">
                  <thead>
                    <tr className="border-b" style={{ borderColor: "var(--color-border)" }}>
                      <th scope="col" className="px-4 py-3 text-[11px] font-bold uppercase tracking-wider">Date</th>
                      <th scope="col" className="px-4 py-3 text-[11px] font-bold uppercase tracking-wider">Window</th>
                      <th scope="col" className="px-4 py-3 text-[11px] font-bold uppercase tracking-wider">Center</th>
                      <th scope="col" className="px-4 py-3 text-[11px] font-bold uppercase tracking-wider">Booked</th>
                      <th scope="col" className="px-4 py-3 text-[11px] font-bold uppercase tracking-wider">Held</th>
                      <th scope="col" className="px-4 py-3 text-[11px] font-bold uppercase tracking-wider">Available</th>
                      <th scope="col" className="px-4 py-3 text-[11px] font-bold uppercase tracking-wider">Capacity</th>
                      <th scope="col" className="px-4 py-3 text-[11px] font-bold uppercase tracking-wider">Status</th>
                      {canWrite && (
                        <th scope="col" className="px-4 py-3 text-[11px] font-bold uppercase tracking-wider">Actions</th>
                      )}
                    </tr>
                  </thead>
                  <tbody>
                    {slotItems.map((sl) => {
                      const slotStatus = sl.is_blocked
                        ? "BLOCKED"
                        : sl.is_expired
                        ? "EXPIRED"
                        : sl.available_count > 0
                        ? "AVAILABLE"
                        : "FULL";
                      const busy = slotMutatingId === sl.slot_id;
                      return (
                        <tr key={sl.slot_id} className="border-b last:border-b-0" style={{ borderColor: "var(--color-border)" }}>
                          <td className="px-4 py-3 font-mono text-[12.5px]">{sl.slot_date}</td>
                          <td className="px-4 py-3 font-mono text-[12.5px]">
                            {sl.start_time}–{sl.end_time}
                          </td>
                          <td className="px-4 py-3 text-[12.5px]">
                            <span className="font-mono font-semibold">{sl.center_code}</span>{" "}
                            <span style={{ color: "var(--color-text-muted)" }}>{sl.center_name}</span>
                          </td>
                          <td className="px-4 py-3 font-mono text-[12.5px]">{sl.booked_count}</td>
                          <td className="px-4 py-3 font-mono text-[12.5px]">{sl.held_count}</td>
                          <td className="px-4 py-3 font-mono text-[12.5px] font-bold">{sl.available_count}</td>
                          <td className="px-4 py-3">
                            {canWrite ? (
                              <div className="flex items-center gap-1.5">
                                <input
                                  aria-label={`Capacity for ${sl.slot_date} ${sl.start_time}`}
                                  type="number"
                                  min={1}
                                  max={1000}
                                  value={slotCapDrafts[sl.slot_id] ?? String(sl.capacity)}
                                  onChange={(e) =>
                                    setSlotCapDrafts((prev) => ({ ...prev, [sl.slot_id]: e.target.value }))
                                  }
                                  className="w-20 px-2 py-1 text-[12px] rounded border bg-white focus-ring font-mono"
                                  style={{ borderColor: "var(--color-border)" }}
                                />
                                <button
                                  type="button"
                                  disabled={busy}
                                  onClick={() => handleSaveSlotCapacity(sl)}
                                  className="px-2 py-1 rounded border text-[11.5px] font-semibold bg-white focus-ring disabled:opacity-50"
                                  style={{ borderColor: "var(--color-border)" }}
                                >
                                  Save
                                </button>
                              </div>
                            ) : (
                              <span className="font-mono text-[12.5px]">{sl.capacity}</span>
                            )}
                          </td>
                          <td className="px-4 py-3">
                            <StatusBadge value={slotStatus} />
                          </td>
                          {canWrite && (
                            <td className="px-4 py-3">
                              <button
                                type="button"
                                disabled={busy}
                                onClick={() => handleToggleBlockSlot(sl)}
                                className="inline-flex items-center gap-1 px-2.5 py-1 rounded border text-[12px] font-semibold bg-white focus-ring disabled:opacity-50"
                                style={{ borderColor: "var(--color-border)" }}
                              >
                                {sl.is_blocked ? (
                                  <>
                                    <Unlock className="size-3.5" /> Unblock
                                  </>
                                ) : (
                                  <>
                                    <Lock className="size-3.5" /> Block
                                  </>
                                )}
                              </button>
                            </td>
                          )}
                        </tr>
                      );
                    })}
                  </tbody>
                </table>
              </div>
            </div>
          )}
        </div>
      )}

      {/* TAB 3: Pass Centers */}
      {activeTab === "centers" && (
        <div className="space-y-4">
          <div className="flex items-center justify-between">
            <p className="text-[13px]" style={{ color: "var(--color-text-secondary)" }}>
              Configure active counter locations, daily operating hours, working days, and default slot capacities.
            </p>
            {canWrite && (
              <button
                type="button"
                onClick={openCreateCenterModal}
                className="inline-flex items-center gap-1.5 px-3.5 py-2 rounded-lg text-[12.5px] font-semibold text-white btn-press focus-ring"
                style={{ background: "var(--color-accent)" }}
              >
                <Plus className="size-4" />
                Add Pass Center
              </button>
            )}
          </div>

          {centersLoading ? (
            <LoadingState label="Loading pass centers…" rows={4} />
          ) : centers.length === 0 ? (
            <EmptyState
              icon={Building2}
              title="No pass centers configured yet"
              description="Add a verified CityLinc pass counter center to begin generating appointment slots."
            />
          ) : (
            <div className="card p-0 overflow-hidden">
              <div className="table-scroll">
                <table className="w-full text-left border-collapse">
                  <thead>
                    <tr className="border-b" style={{ borderColor: "var(--color-border)" }}>
                      <th scope="col" className="px-4 py-3 text-[11px] font-bold uppercase tracking-wider">Code</th>
                      <th scope="col" className="px-4 py-3 text-[11px] font-bold uppercase tracking-wider">Center Name</th>
                      <th scope="col" className="px-4 py-3 text-[11px] font-bold uppercase tracking-wider">Address</th>
                      <th scope="col" className="px-4 py-3 text-[11px] font-bold uppercase tracking-wider">Hours</th>
                      <th scope="col" className="px-4 py-3 text-[11px] font-bold uppercase tracking-wider">Working Days</th>
                      <th scope="col" className="px-4 py-3 text-[11px] font-bold uppercase tracking-wider">Duration / Cap</th>
                      <th scope="col" className="px-4 py-3 text-[11px] font-bold uppercase tracking-wider">Status</th>
                      {canWrite && (
                        <th scope="col" className="px-4 py-3 text-[11px] font-bold uppercase tracking-wider">Actions</th>
                      )}
                    </tr>
                  </thead>
                  <tbody>
                    {centers.map((c) => (
                      <tr key={c.center_id} className="border-b last:border-b-0" style={{ borderColor: "var(--color-border)" }}>
                        <td className="px-4 py-3 font-mono text-[12.5px] font-bold">{c.code}</td>
                        <td className="px-4 py-3 text-[13px] font-semibold">{c.name}</td>
                        <td className="px-4 py-3 text-[12.5px]" style={{ color: "var(--color-text-secondary)" }}>
                          {c.address}
                          {c.contact_masked ? ` (${c.contact_masked})` : ""}
                        </td>
                        <td className="px-4 py-3 font-mono text-[12px]">
                          {c.open_time}–{c.close_time}
                        </td>
                        <td className="px-4 py-3 text-[12px]">
                          {(c.working_days || []).map((d) => WEEKDAY_LABELS[d] || d).join(", ")}
                        </td>
                        <td className="px-4 py-3 font-mono text-[12px]">
                          {c.slot_duration_minutes}m / {c.default_slot_capacity} cap
                        </td>
                        <td className="px-4 py-3">
                          <StatusBadge value={c.is_active ? "ACTIVE" : "INACTIVE"} />
                        </td>
                        {canWrite && (
                          <td className="px-4 py-3">
                            <button
                              type="button"
                              onClick={() => openEditCenterModal(c)}
                              className="px-2.5 py-1 rounded border text-[12px] font-semibold bg-white focus-ring"
                              style={{ borderColor: "var(--color-border)" }}
                            >
                              Edit
                            </button>
                          </td>
                        )}
                      </tr>
                    ))}
                  </tbody>
                </table>
              </div>
            </div>
          )}
        </div>
      )}

      {/* MODAL 1: Create Manual Booking */}
      <AccessibleModal
        open={showCreateBooking}
        onClose={() => setShowCreateBooking(false)}
        title="New Pass Appointment Booking"
        maxWidth="max-w-xl"
        busy={createBusy}
      >
        <form noValidate onSubmit={handleCreateBooking} className="space-y-4">
          <ErrorBanner message={createError} />

          <fieldset
            className="rounded-lg border p-3.5 space-y-3"
            style={{ borderColor: "var(--color-border)", background: "var(--color-surface-subtle)" }}
          >
            <legend
              className="px-1 text-[11.5px] font-bold uppercase tracking-wider"
              style={{ color: "var(--color-text-secondary)" }}
            >
              Appointment Details
            </legend>

            <div className="grid grid-cols-1 sm:grid-cols-2 gap-3">
              <div>
                <label htmlFor="bk-new-center" className="block text-[12px] font-semibold mb-1">
                  Pass Center *
                </label>
                <select
                  id="bk-new-center"
                  required
                  aria-required="true"
                  aria-invalid={Boolean(visibleCreateFieldError("center_id"))}
                  aria-describedby={visibleCreateFieldError("center_id") ? "bk-new-center-error" : undefined}
                  value={bookingForm.center_id}
                  onChange={(e) => {
                    markCreateTouched("center_id");
                    setCreateError("");
                    setBookingForm((p) => ({ ...p, center_id: e.target.value, slot_id: "" }));
                  }}
                  onBlur={() => markCreateTouched("center_id")}
                  className="w-full px-3 py-2 text-[13px] rounded-lg border bg-white focus-ring"
                  style={{
                    borderColor: visibleCreateFieldError("center_id")
                      ? "var(--color-danger)"
                      : "var(--color-border)",
                  }}
                >
                  <option value="" disabled>
                    Select active center
                  </option>
                  {activeCenters.map((c) => (
                    <option key={c.center_id} value={c.center_id}>
                      {c.code} — {c.name}
                    </option>
                  ))}
                </select>
                {visibleCreateFieldError("center_id") && (
                  <p
                    id="bk-new-center-error"
                    role="alert"
                    className="mt-1 text-[11.5px] font-medium"
                    style={{ color: "var(--color-danger)" }}
                  >
                    {visibleCreateFieldError("center_id")}
                  </p>
                )}
              </div>

              <div>
                <label htmlFor="bk-new-date" className="block text-[12px] font-semibold mb-1">
                  Appointment Date (DD/MM/YYYY) *
                </label>
                <input
                  id="bk-new-date"
                  type="date"
                  required
                  aria-required="true"
                  min={todayIsoLocal()}
                  aria-invalid={Boolean(visibleCreateFieldError("slot_date"))}
                  aria-describedby={
                    visibleCreateFieldError("slot_date")
                      ? "bk-new-date-error bk-new-date-hint"
                      : "bk-new-date-hint"
                  }
                  value={bookingForm.slot_date}
                  onChange={(e) => {
                    markCreateTouched("slot_date");
                    setCreateError("");
                    setBookingForm((p) => ({ ...p, slot_date: e.target.value, slot_id: "" }));
                  }}
                  onBlur={() => markCreateTouched("slot_date")}
                  className="w-full px-3 py-2 text-[13px] rounded-lg border bg-white focus-ring"
                  style={{
                    borderColor: visibleCreateFieldError("slot_date")
                      ? "var(--color-danger)"
                      : "var(--color-border)",
                  }}
                />
                <p id="bk-new-date-hint" className="mt-1 text-[11px]" style={{ color: "var(--color-text-muted)" }}>
                  {formatIsoToDisplayDate(bookingForm.slot_date)
                    ? `Selected: ${formatIsoToDisplayDate(bookingForm.slot_date)} (today or upcoming dates only).`
                    : "Choose today or a future appointment date."}
                </p>
                {visibleCreateFieldError("slot_date") && (
                  <p
                    id="bk-new-date-error"
                    role="alert"
                    className="mt-1 text-[11.5px] font-medium"
                    style={{ color: "var(--color-danger)" }}
                  >
                    {visibleCreateFieldError("slot_date")}
                  </p>
                )}
              </div>
            </div>

            <div>
              <label htmlFor="bk-new-slot" className="block text-[12px] font-semibold mb-1">
                Available Time Slot *
              </label>
              <select
                id="bk-new-slot"
                required
                aria-required="true"
                aria-invalid={Boolean(visibleCreateFieldError("slot_id") || createSlotsError)}
                aria-describedby={
                  visibleCreateFieldError("slot_id") || createSlotsError
                    ? "bk-new-slot-error bk-new-slot-hint"
                    : "bk-new-slot-hint"
                }
                value={bookingForm.slot_id}
                onChange={(e) => {
                  markCreateTouched("slot_id");
                  setCreateError("");
                  setBookingForm((p) => ({ ...p, slot_id: e.target.value }));
                }}
                onBlur={() => markCreateTouched("slot_id")}
                disabled={bookingModalSlotsLoading}
                className="w-full px-3 py-2 text-[13px] rounded-lg border bg-white focus-ring"
                style={{
                  borderColor:
                    visibleCreateFieldError("slot_id") || createSlotsError
                      ? "var(--color-danger)"
                      : "var(--color-border)",
                }}
              >
                {bookingModalSlotsLoading ? (
                  <option value="" disabled>
                    Loading available slots…
                  </option>
                ) : openBookingSlots.length === 0 ? (
                  <option value="" disabled>
                    No open slots on this date
                  </option>
                ) : (
                  <>
                    <option value="" disabled>
                      Select an available time slot
                    </option>
                    {openBookingSlots.map((s) => (
                      <option key={s.slot_id} value={s.slot_id}>
                        {s.start_time}–{s.end_time} ({s.available_count} of {s.capacity} open)
                      </option>
                    ))}
                  </>
                )}
              </select>
              {!bookingModalSlotsLoading &&
                openBookingSlots.length === 0 &&
                !createValidation.errors.slot_date && (
                  <p
                    id="bk-new-slot-hint"
                    role="status"
                    className="mt-1.5 text-[11.5px] font-medium px-2.5 py-1.5 rounded-md border"
                    style={{
                      color: createSlotsError ? "var(--color-danger)" : "var(--color-warning)",
                      background: createSlotsError
                        ? "var(--color-danger-subtle)"
                        : "var(--color-warning-subtle)",
                      borderColor: createSlotsError
                        ? "rgba(200, 75, 75, 0.25)"
                        : "rgba(200, 109, 45, 0.25)",
                    }}
                  >
                    {createSlotsError ||
                      "No open slots are available on this date. Select another date or generate slots under the Slots & Capacity tab."}
                  </p>
                )}
              {openBookingSlots.length > 0 && (
                <p id="bk-new-slot-hint" className="mt-1 text-[11px]" style={{ color: "var(--color-text-muted)" }}>
                  Live counter capacity is re-checked automatically before confirmation.
                </p>
              )}
              {visibleCreateFieldError("slot_id") && openBookingSlots.length > 0 && (
                <p
                  id="bk-new-slot-error"
                  role="alert"
                  className="mt-1 text-[11.5px] font-medium"
                  style={{ color: "var(--color-danger)" }}
                >
                  {visibleCreateFieldError("slot_id")}
                </p>
              )}
            </div>
          </fieldset>

          <fieldset
            className="rounded-lg border p-3.5 space-y-3"
            style={{ borderColor: "var(--color-border)", background: "var(--color-surface-subtle)" }}
          >
            <legend
              className="px-1 text-[11.5px] font-bold uppercase tracking-wider"
              style={{ color: "var(--color-text-secondary)" }}
            >
              Applicant Details
            </legend>

            <div className="grid grid-cols-1 sm:grid-cols-2 gap-3">
              <div>
                <label htmlFor="bk-new-name" className="block text-[12px] font-semibold mb-1">
                  Applicant Full Name *
                </label>
                <input
                  id="bk-new-name"
                  type="text"
                  required
                  aria-required="true"
                  minLength={2}
                  maxLength={120}
                  aria-invalid={Boolean(visibleCreateFieldError("applicant_name"))}
                  aria-describedby={
                    visibleCreateFieldError("applicant_name")
                      ? "bk-new-name-error bk-new-name-hint"
                      : "bk-new-name-hint"
                  }
                  value={bookingForm.applicant_name}
                  onChange={(e) => {
                    markCreateTouched("applicant_name");
                    setCreateError("");
                    setBookingForm((p) => ({ ...p, applicant_name: e.target.value }));
                  }}
                  onBlur={() => markCreateTouched("applicant_name")}
                  placeholder="e.g. Rajesh Kulkarni"
                  className="w-full px-3 py-2 text-[13px] rounded-lg border bg-white focus-ring"
                  style={{
                    borderColor: visibleCreateFieldError("applicant_name")
                      ? "var(--color-danger)"
                      : "var(--color-border)",
                  }}
                />
                <p id="bk-new-name-hint" className="mt-1 text-[11px]" style={{ color: "var(--color-text-muted)" }}>
                  Full citizen name on the bus pass application (2–120 chars).
                </p>
                {visibleCreateFieldError("applicant_name") && (
                  <p
                    id="bk-new-name-error"
                    role="alert"
                    className="mt-1 text-[11.5px] font-medium"
                    style={{ color: "var(--color-danger)" }}
                  >
                    {visibleCreateFieldError("applicant_name")}
                  </p>
                )}
              </div>

              <div>
                <label htmlFor="bk-new-phone" className="block text-[12px] font-semibold mb-1">
                  Mobile Number *
                </label>
                <input
                  id="bk-new-phone"
                  type="tel"
                  inputMode="tel"
                  required
                  aria-required="true"
                  maxLength={16}
                  aria-invalid={Boolean(visibleCreateFieldError("applicant_phone"))}
                  aria-describedby={
                    visibleCreateFieldError("applicant_phone")
                      ? "bk-new-phone-error bk-new-phone-hint"
                      : "bk-new-phone-hint"
                  }
                  value={bookingForm.applicant_phone}
                  onChange={(e) => {
                    markCreateTouched("applicant_phone");
                    setCreateError("");
                    setBookingForm((p) => ({ ...p, applicant_phone: e.target.value }));
                  }}
                  onBlur={() => markCreateTouched("applicant_phone")}
                  placeholder="10-digit mobile or +919876543210"
                  className="w-full px-3 py-2 text-[13px] rounded-lg border bg-white focus-ring"
                  style={{
                    borderColor: visibleCreateFieldError("applicant_phone")
                      ? "var(--color-danger)"
                      : "var(--color-border)",
                  }}
                />
                <p id="bk-new-phone-hint" className="mt-1 text-[11px]" style={{ color: "var(--color-text-muted)" }}>
                  10 digits starting with 6–9 or +91XXXXXXXXXX (masked after save).
                </p>
                {visibleCreateFieldError("applicant_phone") && (
                  <p
                    id="bk-new-phone-error"
                    role="alert"
                    className="mt-1 text-[11.5px] font-medium"
                    style={{ color: "var(--color-danger)" }}
                  >
                    {visibleCreateFieldError("applicant_phone")}
                  </p>
                )}
              </div>
            </div>
          </fieldset>

          <fieldset
            className="rounded-lg border p-3.5 space-y-3"
            style={{ borderColor: "var(--color-border)", background: "var(--color-surface-subtle)" }}
          >
            <legend
              className="px-1 text-[11.5px] font-bold uppercase tracking-wider"
              style={{ color: "var(--color-text-secondary)" }}
            >
              Pass Details
            </legend>

            <div className="grid grid-cols-1 sm:grid-cols-2 gap-3">
              <div>
                <label htmlFor="bk-new-category" className="block text-[12px] font-semibold mb-1">
                  Pass Category *
                </label>
                <select
                  id="bk-new-category"
                  required
                  aria-required="true"
                  aria-invalid={Boolean(visibleCreateFieldError("pass_category"))}
                  aria-describedby={
                    visibleCreateFieldError("pass_category") ? "bk-new-category-error" : undefined
                  }
                  value={bookingForm.pass_category}
                  onChange={(e) => {
                    markCreateTouched("pass_category");
                    setCreateError("");
                    setBookingForm((p) => ({ ...p, pass_category: e.target.value }));
                  }}
                  className="w-full px-3 py-2 text-[13px] rounded-lg border bg-white focus-ring"
                  style={{
                    borderColor: visibleCreateFieldError("pass_category")
                      ? "var(--color-danger)"
                      : "var(--color-border)",
                  }}
                >
                  {PASS_CATEGORIES.map((c) => (
                    <option key={c.value} value={c.value}>
                      {c.label}
                    </option>
                  ))}
                </select>
                {visibleCreateFieldError("pass_category") && (
                  <p
                    id="bk-new-category-error"
                    role="alert"
                    className="mt-1 text-[11.5px] font-medium"
                    style={{ color: "var(--color-danger)" }}
                  >
                    {visibleCreateFieldError("pass_category")}
                  </p>
                )}
              </div>

              <div>
                <label htmlFor="bk-new-lang" className="block text-[12px] font-semibold mb-1">
                  Preferred Language
                </label>
                <select
                  id="bk-new-lang"
                  value={bookingForm.language}
                  onChange={(e) => setBookingForm((p) => ({ ...p, language: e.target.value }))}
                  className="w-full px-3 py-2 text-[13px] rounded-lg border bg-white focus-ring"
                  style={{ borderColor: "var(--color-border)" }}
                >
                  <option value="mr-IN">Marathi (mr-IN)</option>
                  <option value="hi-IN">Hindi (hi-IN)</option>
                  <option value="en-IN">English (en-IN)</option>
                </select>
              </div>
            </div>

            <div>
              <label htmlFor="bk-new-notes" className="block text-[12px] font-semibold mb-1">
                Counter Notes (Optional)
              </label>
              <textarea
                id="bk-new-notes"
                rows={2}
                maxLength={1000}
                value={bookingForm.notes}
                onChange={(e) => setBookingForm((p) => ({ ...p, notes: e.target.value }))}
                placeholder="Document or concession note (avoid raw phone numbers)"
                className="w-full px-3 py-2 text-[13px] rounded-lg border bg-white focus-ring"
                style={{ borderColor: "var(--color-border)" }}
              />
            </div>
          </fieldset>

          <div className="flex justify-end gap-2 pt-2">
            <button
              type="button"
              disabled={createBusy}
              onClick={() => setShowCreateBooking(false)}
              className="px-4 py-2 rounded-lg text-[13px] font-semibold border bg-white focus-ring disabled:opacity-50"
              style={{ borderColor: "var(--color-border)" }}
            >
              Cancel
            </button>
            <button
              type="submit"
              disabled={isCreateSubmitDisabled}
              className="px-4 py-2 rounded-lg text-[13px] font-semibold text-white btn-press focus-ring disabled:opacity-50"
              style={{ background: "var(--color-accent)" }}
            >
              {createBusy ? "Confirming…" : "Confirm Booking"}
            </button>
          </div>
        </form>
      </AccessibleModal>

      {/* MODAL 2: Booking Detail, Workflow & Immutable History */}
      <AccessibleModal
        open={Boolean(selected) || detailLoading}
        onClose={() => {
          setSelected(null);
          setReschedOpen(false);
        }}
        title={selected ? `Booking ${selected.booking_ref}` : "Loading Booking…"}
        maxWidth="max-w-2xl"
      >
        {detailLoading ? (
          <LoadingState label="Loading booking timeline…" rows={4} />
        ) : selected ? (
          <div className="space-y-5">
            <ErrorBanner message={detailError} />

            <div className="grid grid-cols-1 sm:grid-cols-2 gap-3 text-[13px]">
              <div className="p-3 rounded-lg border" style={{ borderColor: "var(--color-border)", background: "var(--color-surface-inset)" }}>
                <div className="text-[11px] uppercase font-bold" style={{ color: "var(--color-text-muted)" }}>Applicant</div>
                <div className="font-bold mt-0.5">{selected.applicant_name}</div>
                <div className="font-mono text-[12px]" style={{ color: "var(--color-text-secondary)" }}>
                  {selected.phone_masked} · {formatPassCategory(selected.pass_category)}
                </div>
              </div>
              <div className="p-3 rounded-lg border" style={{ borderColor: "var(--color-border)", background: "var(--color-surface-inset)" }}>
                <div className="text-[11px] uppercase font-bold" style={{ color: "var(--color-text-muted)" }}>Appointment Slot</div>
                <div className="font-bold mt-0.5">
                  {selected.center_code} — {selected.center_name}
                </div>
                <div className="font-mono text-[12px] mt-0.5">
                  {selected.slot_date} · {selected.start_time}–{selected.end_time}
                </div>
              </div>
            </div>

            <div className="flex flex-wrap items-center gap-3 text-[12.5px]">
              <span>Status: <StatusBadge value={selected.status} /></span>
              <span>Channel: <strong>{formatSourceChannel(selected.source_channel)}</strong></span>
              <span>Language: <strong className="font-mono">{selected.language}</strong></span>
            </div>

            {canWrite && actions && (
              <div className="p-3.5 rounded-lg border space-y-3" style={{ borderColor: "var(--color-border)" }}>
                <div className="text-[12px] font-bold uppercase tracking-wider" style={{ color: "var(--color-text-secondary)" }}>
                  Workflow Actions
                </div>
                <div>
                  <label htmlFor="bk-action-notes" className="block text-[12px] font-semibold mb-1">
                    Transition Note (Optional)
                  </label>
                  <input
                    id="bk-action-notes"
                    type="text"
                    value={actionNotes}
                    onChange={(e) => setActionNotes(e.target.value)}
                    placeholder="Optional counter officer remark"
                    className="w-full px-3 py-1.5 text-[13px] rounded-lg border bg-white focus-ring"
                    style={{ borderColor: "var(--color-border)" }}
                  />
                </div>

                <div className="flex flex-wrap gap-2">
                  {actions.canConfirmHold && (
                    <button
                      type="button"
                      disabled={mutating}
                      onClick={() => handleStatusTransition("CONFIRMED")}
                      className="px-3 py-1.5 rounded-lg text-[12.5px] font-semibold text-white focus-ring disabled:opacity-50"
                      style={{ background: "var(--color-info)" }}
                    >
                      Confirm Hold
                    </button>
                  )}
                  {actions.canCheckIn && (
                    <button
                      type="button"
                      disabled={mutating}
                      onClick={() => handleStatusTransition("CHECKED_IN")}
                      className="px-3 py-1.5 rounded-lg text-[12.5px] font-semibold text-white focus-ring disabled:opacity-50"
                      style={{ background: "var(--color-accent)" }}
                    >
                      Check In
                    </button>
                  )}
                  {actions.canComplete && (
                    <button
                      type="button"
                      disabled={mutating}
                      onClick={() => handleStatusTransition("COMPLETED")}
                      className="px-3 py-1.5 rounded-lg text-[12.5px] font-semibold text-white focus-ring disabled:opacity-50"
                      style={{ background: "var(--color-success)" }}
                    >
                      Mark Completed
                    </button>
                  )}
                  {actions.canReschedule && bookingEnabled && (
                    <button
                      type="button"
                      disabled={mutating}
                      onClick={() => setReschedOpen((v) => !v)}
                      className="px-3 py-1.5 rounded-lg text-[12.5px] font-semibold border bg-white focus-ring"
                      style={{ borderColor: "var(--color-border)" }}
                    >
                      Reschedule Slot
                    </button>
                  )}
                  {actions.canMarkNoShow && (
                    <button
                      type="button"
                      disabled={mutating}
                      onClick={() => setConfirmNoShowOpen(true)}
                      className="px-3 py-1.5 rounded-lg text-[12.5px] font-semibold border bg-white focus-ring"
                      style={{ borderColor: "rgba(200, 109, 45, 0.4)", color: "var(--color-warning)" }}
                    >
                      Mark No-Show
                    </button>
                  )}
                  {actions.canCancel && (
                    <button
                      type="button"
                      disabled={mutating}
                      onClick={() => setConfirmCancelOpen(true)}
                      className="px-3 py-1.5 rounded-lg text-[12.5px] font-semibold border bg-white focus-ring"
                      style={{ borderColor: "rgba(200, 75, 75, 0.4)", color: "var(--color-danger)" }}
                    >
                      Cancel Booking
                    </button>
                  )}
                </div>

                {reschedOpen && actions.canReschedule && (
                  <form onSubmit={handleRescheduleBooking} className="pt-2 border-t space-y-3" style={{ borderColor: "var(--color-border)" }}>
                    <div className="grid grid-cols-1 sm:grid-cols-2 gap-2.5">
                      <div>
                        <label htmlFor="bk-resched-center" className="block text-[11.5px] font-semibold mb-1">Target Center</label>
                        <select
                          id="bk-resched-center"
                          value={reschedCenterId}
                          onChange={(e) => setReschedCenterId(e.target.value)}
                          className="w-full px-2.5 py-1.5 text-[12.5px] rounded-lg border bg-white focus-ring"
                          style={{ borderColor: "var(--color-border)" }}
                        >
                          {activeCenters.map((c) => (
                            <option key={c.center_id} value={c.center_id}>
                              {c.code} — {c.name}
                            </option>
                          ))}
                        </select>
                      </div>
                      <div>
                        <label htmlFor="bk-resched-date" className="block text-[11.5px] font-semibold mb-1">Target Date</label>
                        <input
                          id="bk-resched-date"
                          type="date"
                          min={todayIsoLocal()}
                          value={reschedDate}
                          onChange={(e) => setReschedDate(e.target.value)}
                          className="w-full px-2.5 py-1.5 text-[12.5px] rounded-lg border bg-white focus-ring"
                          style={{ borderColor: "var(--color-border)" }}
                        />
                      </div>
                    </div>
                    <div>
                      <label htmlFor="bk-resched-slot" className="block text-[11.5px] font-semibold mb-1">New Available Slot</label>
                      <select
                        id="bk-resched-slot"
                        value={reschedSlotId}
                        onChange={(e) => setReschedSlotId(e.target.value)}
                        disabled={reschedLoading}
                        className="w-full px-2.5 py-1.5 text-[12.5px] rounded-lg border bg-white focus-ring"
                        style={{ borderColor: "var(--color-border)" }}
                      >
                        {reschedLoading ? (
                          <option value="">Loading slots…</option>
                        ) : reschedSlots.length === 0 ? (
                          <option value="">No available slots on selected date</option>
                        ) : (
                          reschedSlots.map((s) => (
                            <option key={s.slot_id} value={s.slot_id}>
                              {s.start_time}–{s.end_time} ({s.available_count} open)
                            </option>
                          ))
                        )}
                      </select>
                    </div>
                    <div className="flex justify-end gap-2">
                      <button
                        type="button"
                        onClick={() => setReschedOpen(false)}
                        className="px-3 py-1.5 rounded-lg text-[12px] font-semibold border bg-white focus-ring"
                        style={{ borderColor: "var(--color-border)" }}
                      >
                        Close
                      </button>
                      <button
                        type="submit"
                        disabled={mutating || !reschedSlotId}
                        className="px-3 py-1.5 rounded-lg text-[12px] font-semibold text-white focus-ring disabled:opacity-50"
                        style={{ background: "var(--color-accent)" }}
                      >
                        Confirm Reschedule
                      </button>
                    </div>
                  </form>
                )}
              </div>
            )}

            {/* Immutable History */}
            <div className="space-y-2">
              <h4 className="text-[12px] font-bold uppercase tracking-wider" style={{ color: "var(--color-text-secondary)" }}>
                Booking Lifecycle History
              </h4>
              <div className="space-y-2 max-h-60 overflow-y-auto pr-1">
                {(selected.history || []).map((h) => (
                  <div
                    key={h.history_id}
                    className="p-2.5 rounded-lg border text-[12px]"
                    style={{ borderColor: "var(--color-border)", background: "#FFFFFF" }}
                  >
                    <div className="flex items-center justify-between gap-2">
                      <span className="font-bold">
                        {h.action} ({h.from_status ? `${h.from_status} → ` : ""}{h.to_status})
                      </span>
                      <span className="font-mono text-[11px]" style={{ color: "var(--color-text-muted)" }}>
                        {String(h.created_at || "").slice(0, 19).replace("T", " ")}
                      </span>
                    </div>
                    <div className="text-[11.5px] mt-0.5" style={{ color: "var(--color-text-secondary)" }}>
                      Actor: {h.actor_username || h.actor_type} {h.notes ? `— ${h.notes}` : ""}
                    </div>
                  </div>
                ))}
              </div>
            </div>
          </div>
        ) : null}
      </AccessibleModal>

      {/* Confirm Cancel Dialog */}
      <ConfirmDialog
        open={confirmCancelOpen}
        onClose={() => setConfirmCancelOpen(false)}
        onConfirm={handleCancelBooking}
        title="Cancel Pass Booking"
        message={`Cancel booking ${selected?.booking_ref || ""}? Slot capacity will be released immediately.`}
        confirmLabel="Cancel Booking"
        danger
        busy={mutating}
      >
        <div className="mt-2">
          <label htmlFor="bk-cancel-reason" className="block text-[12px] font-semibold mb-1">
            Cancellation Reason (Optional)
          </label>
          <input
            id="bk-cancel-reason"
            type="text"
            value={cancelReason}
            onChange={(e) => setCancelReason(e.target.value)}
            placeholder="Reason for cancellation"
            className="w-full px-3 py-1.5 text-[13px] rounded-lg border bg-white focus-ring"
            style={{ borderColor: "var(--color-border)" }}
          />
        </div>
      </ConfirmDialog>

      {/* Confirm No-Show Dialog */}
      <ConfirmDialog
        open={confirmNoShowOpen}
        onClose={() => setConfirmNoShowOpen(false)}
        onConfirm={() => handleStatusTransition("NO_SHOW")}
        title="Mark Appointment No-Show"
        message={`Mark booking ${selected?.booking_ref || ""} as NO_SHOW? This action is terminal.`}
        confirmLabel="Mark No-Show"
        danger
        busy={mutating}
      />

      {/* MODAL 3: Generate Slots */}
      <AccessibleModal
        open={showGenerateSlots}
        onClose={() => setShowGenerateSlots(false)}
        title="Generate Counter Slots"
        maxWidth="max-w-lg"
      >
        <form onSubmit={handleGenerateSlots} className="space-y-4">
          <ErrorBanner message={genError} />
          <div>
            <label htmlFor="gen-center" className="block text-[12px] font-semibold mb-1">Active Center</label>
            <select
              id="gen-center"
              value={genForm.center_id}
              onChange={(e) => setGenForm((p) => ({ ...p, center_id: e.target.value }))}
              className="w-full px-3 py-2 text-[13px] rounded-lg border bg-white focus-ring"
              style={{ borderColor: "var(--color-border)" }}
            >
              <option value="">Select active center</option>
              {activeCenters.map((c) => (
                <option key={c.center_id} value={c.center_id}>
                  {c.code} — {c.name} ({c.open_time}–{c.close_time}, {c.slot_duration_minutes}m)
                </option>
              ))}
            </select>
          </div>
          <div className="grid grid-cols-1 sm:grid-cols-2 gap-3">
            <div>
              <label htmlFor="gen-date-from" className="block text-[12px] font-semibold mb-1">Date From</label>
              <input
                id="gen-date-from"
                type="date"
                min={todayIsoLocal()}
                value={genForm.date_from}
                onChange={(e) => setGenForm((p) => ({ ...p, date_from: e.target.value }))}
                className="w-full px-3 py-2 text-[13px] rounded-lg border bg-white focus-ring"
                style={{ borderColor: "var(--color-border)" }}
              />
            </div>
            <div>
              <label htmlFor="gen-date-to" className="block text-[12px] font-semibold mb-1">Date To</label>
              <input
                id="gen-date-to"
                type="date"
                min={genForm.date_from || todayIsoLocal()}
                value={genForm.date_to}
                onChange={(e) => setGenForm((p) => ({ ...p, date_to: e.target.value }))}
                className="w-full px-3 py-2 text-[13px] rounded-lg border bg-white focus-ring"
                style={{ borderColor: "var(--color-border)" }}
              />
            </div>
          </div>
          <div>
            <label htmlFor="gen-capacity" className="block text-[12px] font-semibold mb-1">
              Override Capacity Per Slot (Optional)
            </label>
            <input
              id="gen-capacity"
              type="number"
              min={1}
              max={1000}
              value={genForm.capacity}
              onChange={(e) => setGenForm((p) => ({ ...p, capacity: e.target.value }))}
              placeholder="Leave blank for center default"
              className="w-full px-3 py-2 text-[13px] rounded-lg border bg-white focus-ring"
              style={{ borderColor: "var(--color-border)" }}
            />
          </div>
          <label className="flex items-center gap-2 text-[12.5px] cursor-pointer">
            <input
              type="checkbox"
              checked={genForm.respect_working_days}
              onChange={(e) => setGenForm((p) => ({ ...p, respect_working_days: e.target.checked }))}
            />
            <span>Generate only on center&apos;s configured working days</span>
          </label>
          <div className="flex justify-end gap-2 pt-2">
            <button
              type="button"
              onClick={() => setShowGenerateSlots(false)}
              className="px-4 py-2 rounded-lg text-[13px] font-semibold border bg-white focus-ring"
              style={{ borderColor: "var(--color-border)" }}
            >
              Cancel
            </button>
            <button
              type="submit"
              disabled={genBusy}
              className="px-4 py-2 rounded-lg text-[13px] font-semibold text-white btn-press focus-ring disabled:opacity-50"
              style={{ background: "var(--color-accent)" }}
            >
              {genBusy ? "Generating…" : "Generate Slots"}
            </button>
          </div>
        </form>
      </AccessibleModal>

      {/* MODAL 4: Create / Edit Pass Center */}
      <AccessibleModal
        open={showCenterModal}
        onClose={() => setShowCenterModal(false)}
        title={editingCenter ? `Edit Center ${editingCenter.code}` : "Create Pass Center"}
        maxWidth="max-w-xl"
      >
        <form onSubmit={handleSaveCenter} className="space-y-4">
          <ErrorBanner message={centerError} />
          <div className="grid grid-cols-1 sm:grid-cols-2 gap-3">
            <div>
              <label htmlFor="ctr-code" className="block text-[12px] font-semibold mb-1">Center Code</label>
              <input
                id="ctr-code"
                type="text"
                disabled={Boolean(editingCenter)}
                required
                value={centerForm.code}
                onChange={(e) => setCenterForm((p) => ({ ...p, code: e.target.value.toUpperCase() }))}
                placeholder="e.g. CENTER_1"
                className="w-full px-3 py-2 text-[13px] rounded-lg border bg-white focus-ring disabled:opacity-60 font-mono"
                style={{ borderColor: "var(--color-border)" }}
              />
            </div>
            <div>
              <label htmlFor="ctr-name" className="block text-[12px] font-semibold mb-1">Center Name</label>
              <input
                id="ctr-name"
                type="text"
                required
                value={centerForm.name}
                onChange={(e) => setCenterForm((p) => ({ ...p, name: e.target.value }))}
                className="w-full px-3 py-2 text-[13px] rounded-lg border bg-white focus-ring"
                style={{ borderColor: "var(--color-border)" }}
              />
            </div>
          </div>

          <div>
            <label htmlFor="ctr-address" className="block text-[12px] font-semibold mb-1">Counter Address</label>
            <input
              id="ctr-address"
              type="text"
              required
              value={centerForm.address}
              onChange={(e) => setCenterForm((p) => ({ ...p, address: e.target.value }))}
              className="w-full px-3 py-2 text-[13px] rounded-lg border bg-white focus-ring"
              style={{ borderColor: "var(--color-border)" }}
            />
          </div>

          <div className="grid grid-cols-2 sm:grid-cols-4 gap-3">
            <div>
              <label htmlFor="ctr-open" className="block text-[12px] font-semibold mb-1">Opens</label>
              <input
                id="ctr-open"
                type="time"
                value={centerForm.open_time}
                onChange={(e) => setCenterForm((p) => ({ ...p, open_time: e.target.value }))}
                className="w-full px-2.5 py-2 text-[13px] rounded-lg border bg-white focus-ring"
                style={{ borderColor: "var(--color-border)" }}
              />
            </div>
            <div>
              <label htmlFor="ctr-close" className="block text-[12px] font-semibold mb-1">Closes</label>
              <input
                id="ctr-close"
                type="time"
                value={centerForm.close_time}
                onChange={(e) => setCenterForm((p) => ({ ...p, close_time: e.target.value }))}
                className="w-full px-2.5 py-2 text-[13px] rounded-lg border bg-white focus-ring"
                style={{ borderColor: "var(--color-border)" }}
              />
            </div>
            <div>
              <label htmlFor="ctr-dur" className="block text-[12px] font-semibold mb-1">Slot Mins</label>
              <input
                id="ctr-dur"
                type="number"
                min={5}
                max={480}
                value={centerForm.slot_duration_minutes}
                onChange={(e) => setCenterForm((p) => ({ ...p, slot_duration_minutes: e.target.value }))}
                className="w-full px-2.5 py-2 text-[13px] rounded-lg border bg-white focus-ring font-mono"
                style={{ borderColor: "var(--color-border)" }}
              />
            </div>
            <div>
              <label htmlFor="ctr-cap" className="block text-[12px] font-semibold mb-1">Default Cap</label>
              <input
                id="ctr-cap"
                type="number"
                min={1}
                max={1000}
                value={centerForm.default_slot_capacity}
                onChange={(e) => setCenterForm((p) => ({ ...p, default_slot_capacity: e.target.value }))}
                className="w-full px-2.5 py-2 text-[13px] rounded-lg border bg-white focus-ring font-mono"
                style={{ borderColor: "var(--color-border)" }}
              />
            </div>
          </div>

          <div>
            <span className="block text-[12px] font-semibold mb-1.5">Working Days</span>
            <div className="flex flex-wrap gap-1.5">
              {WEEKDAY_LABELS.map((lbl, idx) => {
                const selectedDay = centerForm.working_days.includes(idx);
                return (
                  <button
                    key={lbl}
                    type="button"
                    onClick={() => toggleWorkingDay(idx)}
                    className="px-2.5 py-1 rounded text-[12px] font-semibold border focus-ring"
                    style={{
                      background: selectedDay ? "var(--color-accent)" : "white",
                      color: selectedDay ? "#FFFFFF" : "var(--color-text-secondary)",
                      borderColor: selectedDay ? "var(--color-accent)" : "var(--color-border)",
                    }}
                  >
                    {lbl}
                  </button>
                );
              })}
            </div>
          </div>

          <label className="inline-flex items-center gap-2 text-[12.5px] cursor-pointer">
            <input
              type="checkbox"
              checked={centerForm.is_active}
              onChange={(e) => setCenterForm((p) => ({ ...p, is_active: e.target.checked }))}
            />
            <span>Center active for appointments</span>
          </label>

          <div className="flex justify-end gap-2 pt-2">
            <button
              type="button"
              onClick={() => setShowCenterModal(false)}
              className="px-4 py-2 rounded-lg text-[13px] font-semibold border bg-white focus-ring"
              style={{ borderColor: "var(--color-border)" }}
            >
              Cancel
            </button>
            <button
              type="submit"
              disabled={centerBusy}
              className="px-4 py-2 rounded-lg text-[13px] font-semibold text-white btn-press focus-ring disabled:opacity-50"
              style={{ background: "var(--color-accent)" }}
            >
              {centerBusy ? "Saving…" : editingCenter ? "Update Center" : "Create Center"}
            </button>
          </div>
        </form>
      </AccessibleModal>
    </div>
  );
}

export default PassBookingsPage;
