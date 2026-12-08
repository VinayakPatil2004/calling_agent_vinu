/**
 * Validation, formatting, and contract helpers for Bus Pass Appointment Bookings.
 */

export const PASS_CATEGORIES = Object.freeze([
  { value: "student_pass", label: "Student Pass" },
  { value: "open_ended_pass", label: "Open Ended Pass" },
  { value: "fixed_route_pass", label: "Fixed Route Pass" },
  { value: "senior_pass", label: "Senior Citizen Pass" },
  { value: "divyang_pass", label: "Divyang Pass" },
]);

export const BOOKING_STATUS_OPTIONS = Object.freeze([
  "HOLD",
  "CONFIRMED",
  "CHECKED_IN",
  "COMPLETED",
  "CANCELLED",
  "NO_SHOW",
  "EXPIRED",
]);

export const MOBILE_VALIDATION_ERROR =
  "Enter a valid 10-digit Indian mobile number (starting with 6-9).";

export function resolveBookingStatusFilter(rawStatus) {
  const clean = String(rawStatus || "").trim().toUpperCase();
  return BOOKING_STATUS_OPTIONS.includes(clean) ? clean : "";
}

export const SOURCE_CHANNEL_OPTIONS = Object.freeze([
  { value: "admin_manual", label: "Admin Console" },
  { value: "telephony_exotel", label: "Exotel Voice Call" },
  { value: "web_voice", label: "Web Voice" },
  { value: "web_chat", label: "Web Chat" },
  { value: "webrtc_voice", label: "WebRTC Call" },
]);

export function formatPassCategory(value) {
  const clean = String(value || "").trim().toLowerCase();
  const hit = PASS_CATEGORIES.find((c) => c.value === clean);
  return hit ? hit.label : value || "—";
}

export function formatSourceChannel(value) {
  const clean = String(value || "").trim().toLowerCase();
  const hit = SOURCE_CHANNEL_OPTIONS.find((s) => s.value === clean);
  return hit ? hit.label : value || "—";
}

export function createIdempotencyKey() {
  if (typeof globalThis !== "undefined" && globalThis.crypto?.randomUUID) {
    return `adm-${globalThis.crypto.randomUUID()}`;
  }
  return `adm-${Date.now()}-${Math.random().toString(16).slice(2, 10)}`;
}

export const BUSINESS_TIMEZONE = "Asia/Kolkata";

/**
 * Computes current calendar date (YYYY-MM-DD) and 24h time (HH:MM) in Asia/Kolkata (IST),
 * independent of the browser's local timezone setting.
 */
export function getIstNowParts(now = new Date()) {
  const target = now instanceof Date && !Number.isNaN(now.getTime()) ? now : new Date();
  const fmt = new Intl.DateTimeFormat("en-GB", {
    timeZone: BUSINESS_TIMEZONE,
    year: "numeric",
    month: "2-digit",
    day: "2-digit",
    hour: "2-digit",
    minute: "2-digit",
    hourCycle: "h23",
  });
  const parts = {};
  for (const p of fmt.formatToParts(target)) {
    if (p.type !== "literal") parts[p.type] = p.value;
  }
  const hour = parts.hour === "24" ? "00" : String(parts.hour || "00").padStart(2, "0");
  const minute = String(parts.minute || "00").padStart(2, "0");
  return {
    dateIso: `${parts.year}-${parts.month}-${parts.day}`,
    timeHhmm: `${hour}:${minute}`,
  };
}

/**
 * Returns today's business date in ISO YYYY-MM-DD for Asia/Kolkata (IST).
 */
export function getTodayIsoIst(now = new Date()) {
  return getIstNowParts(now).dateIso;
}

/**
 * Authoritative today ISO date in Asia/Kolkata (never relies on browser local timezone).
 */
export function getTodayIsoLocal(now = new Date()) {
  return getTodayIsoIst(now);
}

function resolveReferenceClock(now, todayIso) {
  if (now instanceof Date && !Number.isNaN(now.getTime())) {
    return {
      refNow: now,
      effTodayIso: todayIso || getTodayIsoIst(now),
    };
  }
  if (todayIso) {
    const parsed = parseIsoDateParts(todayIso);
    const refNow = parsed ? new Date(`${parsed.iso}T00:00:00+05:30`) : new Date();
    return { refNow, effTodayIso: todayIso };
  }
  const refNow = new Date();
  return { refNow, effTodayIso: getTodayIsoIst(refNow) };
}

/**
 * Parses and strictly validates an ISO YYYY-MM-DD calendar date.
 */
export function parseIsoDateParts(isoDate) {
  const raw = String(isoDate || "").trim();
  const match = /^(\d{4})-(\d{2})-(\d{2})$/.exec(raw);
  if (!match) return null;
  const year = Number(match[1]);
  const month = Number(match[2]);
  const day = Number(match[3]);
  const check = new Date(Date.UTC(year, month - 1, day));
  if (
    check.getUTCFullYear() !== year ||
    check.getUTCMonth() !== month - 1 ||
    check.getUTCDate() !== day
  ) {
    return null;
  }
  return { year, month, day, iso: raw };
}

/**
 * Formats an ISO YYYY-MM-DD date string for unambiguous DD/MM/YYYY display.
 */
export function formatIsoToDisplayDate(isoDate) {
  const parts = parseIsoDateParts(isoDate);
  if (!parts) return "";
  return `${String(parts.day).padStart(2, "0")}/${String(parts.month).padStart(2, "0")}/${parts.year}`;
}

export function validateAppointmentDate(
  isoDate,
  todayIso = getTodayIsoLocal(),
  maxDateIso = ""
) {
  const parts = parseIsoDateParts(isoDate);
  if (!parts) {
    return "Enter a valid appointment date (DD/MM/YYYY).";
  }
  if (todayIso && parts.iso < todayIso) {
    return "Appointment date cannot be in the past.";
  }
  if (maxDateIso && parts.iso > maxDateIso) {
    return "Appointment date is outside the configured booking window.";
  }
  return "";
}

/**
 * Frontend counterpart to backend/app/services/phone_normalizer.py:normalize_mobile_number.
 * Accepts 10-digit (6-9...), 0-prefixed 11-digit, 91-prefixed 12-digit, or +91XXXXXXXXXX
 * (with optional whitespace, hyphens, parentheses, or dots). Never echoes raw input in errors.
 */
export function normalizeIndianMobileNumber(rawNumber) {
  if (typeof rawNumber !== "string") {
    return { valid: false, normalized: "", error: MOBILE_VALIDATION_ERROR };
  }
  const cleaned = rawNumber.trim().replace(/[\s\-().]/g, "");
  if (!cleaned) {
    return { valid: false, normalized: "", error: MOBILE_VALIDATION_ERROR };
  }

  const hasPlus = cleaned.startsWith("+");
  const digitsOnly = hasPlus ? cleaned.slice(1) : cleaned;
  if (!/^\d+$/.test(digitsOnly)) {
    return { valid: false, normalized: "", error: MOBILE_VALIDATION_ERROR };
  }

  let subscriberDigits = "";
  if (hasPlus) {
    if (digitsOnly.startsWith("91") && digitsOnly.length === 12) {
      subscriberDigits = digitsOnly.slice(2);
    } else {
      return { valid: false, normalized: "", error: MOBILE_VALIDATION_ERROR };
    }
  } else if (digitsOnly.length === 10) {
    subscriberDigits = digitsOnly;
  } else if (digitsOnly.length === 11 && digitsOnly.startsWith("0")) {
    subscriberDigits = digitsOnly.slice(1);
  } else if (digitsOnly.length === 12 && digitsOnly.startsWith("91")) {
    subscriberDigits = digitsOnly.slice(2);
  } else {
    return { valid: false, normalized: "", error: MOBILE_VALIDATION_ERROR };
  }

  if (!/^[6-9]\d{9}$/.test(subscriberDigits)) {
    return { valid: false, normalized: "", error: MOBILE_VALIDATION_ERROR };
  }

  return {
    valid: true,
    normalized: `+91${subscriberDigits}`,
    error: "",
  };
}

/**
 * Returns true iff the slot is unblocked, has open capacity, and starts strictly in the
 * future in Asia/Kolkata (IST).
 */
export function isSlotBookableInIst(slot, now = new Date()) {
  if (!slot || !slot.slot_id) return false;
  if (slot.is_blocked || slot.center_active === false || slot.is_expired === true) return false;
  if (Number(slot.available_count ?? 0) <= 0) return false;

  const dateParts = parseIsoDateParts(slot.slot_date);
  if (!dateParts) return false;

  const startStr = String(slot.start_time || "").trim();
  if (!/^(?:[01]\d|2[0-3]):[0-5]\d$/.test(startStr)) return false;

  const { dateIso: todayIst, timeHhmm: nowIstHhmm } = getIstNowParts(now);
  if (dateParts.iso < todayIst) return false;
  if (dateParts.iso === todayIst && startStr <= nowIstHhmm) return false;
  return true;
}

export function filterOpenSlots(slots, now = new Date()) {
  if (!Array.isArray(slots)) return [];
  return slots.filter((s) => isSlotBookableInIst(s, now));
}

export function resolveCreateModalSlotSelection(slots, currentSlotId = "", now = new Date()) {
  const openSlots = filterOpenSlots(slots, now);
  if (openSlots.length === 0) {
    return { openSlots: [], slotId: "" };
  }
  const kept = currentSlotId && openSlots.some((s) => s.slot_id === currentSlotId);
  return {
    openSlots,
    slotId: kept ? currentSlotId : openSlots[0].slot_id,
  };
}

export function unwrapBookingResponse(payload) {
  if (!payload || typeof payload !== "object" || Array.isArray(payload)) {
    throw new Error("Invalid booking response from server.");
  }
  const booking = Object.prototype.hasOwnProperty.call(payload, "booking")
    ? payload.booking
    : payload;
  if (!booking || typeof booking !== "object" || Array.isArray(booking) || !booking.booking_id) {
    throw new Error("Invalid booking response: missing booking details.");
  }
  const rawHistory = Object.prototype.hasOwnProperty.call(payload, "history")
    ? payload.history
    : booking.history;
  return {
    ...booking,
    history: Array.isArray(rawHistory) ? rawHistory : [],
  };
}

export function validateManualBookingFields(form, options = {}) {
  const {
    availableSlots = null,
    now,
    todayIso,
    maxDateIso = "",
    requireDate = false,
  } = options;
  const { refNow, effTodayIso } = resolveReferenceClock(now, todayIso);

  const errors = {
    center_id: "",
    slot_date: "",
    slot_id: "",
    applicant_name: "",
    applicant_phone: "",
    pass_category: "",
  };

  if (!String(form?.center_id || "").trim()) {
    errors.center_id = "Select an active pass center.";
  }

  if (requireDate || form?.slot_date !== undefined) {
    const dateErr = validateAppointmentDate(form?.slot_date, effTodayIso, maxDateIso);
    if (dateErr) errors.slot_date = dateErr;
  }

  const openSlots = Array.isArray(availableSlots) ? filterOpenSlots(availableSlots, refNow) : null;
  const cleanSlotId = String(form?.slot_id || "").trim();
  if (openSlots !== null && openSlots.length === 0) {
    errors.slot_id = "No open slots on this date. Select another date or generate slots.";
  } else if (!cleanSlotId) {
    errors.slot_id = "Select an available appointment slot.";
  } else if (openSlots !== null && !openSlots.some((s) => s.slot_id === cleanSlotId)) {
    errors.slot_id = "Selected appointment slot is unavailable. Select another open slot.";
  }

  const cleanName = String(form?.applicant_name || "").trim();
  if (cleanName.length < 2) {
    errors.applicant_name = "Enter applicant full name (at least 2 characters).";
  } else if (cleanName.length > 120) {
    errors.applicant_name = "Applicant full name must not exceed 120 characters.";
  }

  const phoneCheck = normalizeIndianMobileNumber(form?.applicant_phone);
  if (!phoneCheck.valid) {
    errors.applicant_phone = phoneCheck.error;
  }

  const cleanCategory = String(form?.pass_category || "").trim();
  if (!PASS_CATEGORIES.some((c) => c.value === cleanCategory)) {
    errors.pass_category = "Select a pass category.";
  }

  const orderedKeys = [
    "center_id",
    "slot_date",
    "slot_id",
    "applicant_name",
    "applicant_phone",
    "pass_category",
  ];
  const firstError = orderedKeys.map((k) => errors[k]).find(Boolean) || "";

  return {
    errors,
    firstError,
    normalizedPhone: phoneCheck.normalized,
    isValid: !firstError,
  };
}

export function validateManualBookingForm(form, options = {}) {
  return validateManualBookingFields(form, options).firstError;
}

export function isBookingSubmitDisabled({
  busy = false,
  slotsLoading = false,
  availableSlots = [],
  form = {},
  now,
  todayIso,
  maxDateIso = "",
} = {}) {
  if (busy || slotsLoading) return true;
  if (!String(form?.center_id || "").trim()) return true;
  const { refNow, effTodayIso } = resolveReferenceClock(now, todayIso);
  if (validateAppointmentDate(form?.slot_date, effTodayIso, maxDateIso)) return true;
  const openSlots = filterOpenSlots(availableSlots, refNow);
  if (openSlots.length === 0) return true;
  const cleanSlotId = String(form?.slot_id || "").trim();
  if (!cleanSlotId) return true;
  return !openSlots.some((s) => s.slot_id === cleanSlotId);
}

/**
 * Single-flight manual booking submit coordinator with pre-submit slot availability
 * revalidation, normalized phone payload, and controlled API error handling.
 */
export async function executeManualBookingSubmit({
  form,
  availableSlots,
  idempotencyKey,
  busyRef,
  listPassSlots,
  createBooking,
  now,
  todayIso,
  maxDateIso = "",
  onBusyChange,
  onValidationError,
  onSlotsRefreshed,
  onError,
  onSuccess,
}) {
  if (busyRef?.current) {
    return { status: "ignored_busy" };
  }

  const { refNow, effTodayIso } = resolveReferenceClock(now, todayIso);
  const validation = validateManualBookingFields(form, {
    availableSlots,
    now: refNow,
    todayIso: effTodayIso,
    maxDateIso,
    requireDate: true,
  });
  if (!validation.isValid) {
    onValidationError?.(validation);
    return { status: "validation_error", error: validation.firstError, validation };
  }

  if (busyRef) busyRef.current = true;
  onBusyChange?.(true);

  try {
    const freshRes = await listPassSlots({
      center_id: form.center_id,
      date_from: form.slot_date,
      date_to: form.slot_date,
      only_available: true,
      include_blocked: false,
      limit: 100,
    });
    const freshOpenSlots = filterOpenSlots(freshRes?.items, refNow);
    const stillOpen = freshOpenSlots.some((s) => s.slot_id === form.slot_id);
    onSlotsRefreshed?.(freshOpenSlots, stillOpen ? form.slot_id : "");

    if (!stillOpen) {
      const slotMsg =
        freshOpenSlots.length === 0
          ? "No open slots remain on this date. Select another date or generate slots."
          : "Selected appointment slot is no longer available (it may have become full or blocked). Choose another open slot.";
      onError?.(slotMsg);
      return { status: "slot_unavailable", error: slotMsg };
    }

    const res = await createBooking(
      {
        center_id: form.center_id,
        slot_id: form.slot_id,
        applicant_name: String(form.applicant_name || "").trim(),
        applicant_phone: validation.normalizedPhone,
        pass_category: form.pass_category,
        language: form.language || "mr-IN",
        source_channel: "admin_manual",
        notes: String(form.notes || "").trim() || undefined,
      },
      idempotencyKey
    );
    const created = unwrapBookingResponse(res);
    onSuccess?.(created);
    return { status: "created", booking: created };
  } catch (err) {
    const errMsg = err instanceof Error ? err.message : "Failed to create booking.";
    onError?.(errMsg);
    return { status: "api_error", error: errMsg };
  } finally {
    if (busyRef) busyRef.current = false;
    onBusyChange?.(false);
  }
}

export function validateCenterForm(form, isCreate = true) {
  if (isCreate) {
    const code = String(form?.code || "").trim().toUpperCase();
    if (!/^[A-Z0-9][A-Z0-9_-]{1,31}$/.test(code)) {
      return "Center code must be 2-32 uppercase letters, digits, underscores, or dashes.";
    }
  }
  if (!String(form?.name || "").trim() || !String(form?.address || "").trim()) {
    return "Center name and address are required.";
  }
  if (!form?.open_time || !form?.close_time || form.close_time <= form.open_time) {
    return "Closing time must be strictly after opening time.";
  }
  const dur = Number(form?.slot_duration_minutes);
  const cap = Number(form?.default_slot_capacity);
  if (!Number.isFinite(dur) || dur < 5 || dur > 480) {
    return "Slot duration must be between 5 and 480 minutes.";
  }
  if (!Number.isFinite(cap) || cap < 1 || cap > 1000) {
    return "Default slot capacity must be between 1 and 1000.";
  }
  if (!Array.isArray(form?.working_days) || form.working_days.length === 0) {
    return "Select at least one working day.";
  }
  return "";
}

export function validateSlotGenerateForm(form) {
  if (!form?.center_id) return "Select an active pass center.";
  if (!form?.date_from) return "Select a start date.";
  if (form?.date_to && form.date_to < form.date_from) {
    return "End date cannot be earlier than start date.";
  }
  if (form?.capacity !== undefined && form?.capacity !== "" && form?.capacity !== null) {
    const cap = Number(form.capacity);
    if (!Number.isFinite(cap) || cap < 1 || cap > 1000) {
      return "Override capacity must be between 1 and 1000.";
    }
  }
  return "";
}

export function getAllowedBookingActions(status) {
  const s = String(status || "").toUpperCase();
  return {
    canConfirmHold: s === "HOLD",
    canCheckIn: s === "CONFIRMED",
    canComplete: s === "CHECKED_IN",
    canMarkNoShow: s === "CONFIRMED" || s === "CHECKED_IN",
    canReschedule: s === "HOLD" || s === "CONFIRMED",
    canCancel: s === "HOLD" || s === "CONFIRMED" || s === "CHECKED_IN",
  };
}
