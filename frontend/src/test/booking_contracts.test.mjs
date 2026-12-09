import test from "node:test";
import assert from "node:assert/strict";
import fs from "node:fs";
import path from "node:path";
import { fileURLToPath } from "node:url";

import { ApiError, TOKEN_KEY, adminApi, subscribeBookingStream } from "../api/client.js";
import { hasUserPermission } from "../auth/rbac.js";
import { NAV_ITEMS, getRouteMetadata, resolveCanonicalRoutePath } from "../data/navConfig.js";
import {
  BOOKING_STATUS_OPTIONS,
  BUSINESS_TIMEZONE,
  MOBILE_VALIDATION_ERROR,
  createIdempotencyKey,
  executeManualBookingSubmit,
  filterOpenSlots,
  formatIsoToDisplayDate,
  formatPassCategory,
  formatSourceChannel,
  getAllowedBookingActions,
  getIstNowParts,
  getTodayIsoIst,
  isBookingSubmitDisabled,
  isSlotBookableInIst,
  normalizeIndianMobileNumber,
  resolveBookingStatusFilter,
  resolveCreateModalSlotSelection,
  unwrapBookingResponse,
  validateAppointmentDate,
  validateCenterForm,
  validateManualBookingFields,
  validateManualBookingForm,
  validateSlotGenerateForm,
} from "../utils/bookingContracts.js";

const __dirname = path.dirname(fileURLToPath(import.meta.url));
const SRC_ROOT = path.resolve(__dirname, "..");

test("Navigation routes Pass Bookings under Operations with bookings:read permission and alias", () => {
  const navEntry = NAV_ITEMS.find((i) => i.path === "/ticket-pass");
  assert.ok(navEntry, "Missing /ticket-pass nav item");
  assert.equal(navEntry.label, "Pass Bookings");
  assert.equal(navEntry.section, "Operations");
  assert.equal(navEntry.permission, "bookings:read");
  assert.equal(navEntry.statusTag, undefined);
  assert.equal(resolveCanonicalRoutePath("/pass-bookings"), "/ticket-pass");
  assert.equal(getRouteMetadata("/pass-bookings")?.label, "Pass Bookings");

  const appSrc = fs.readFileSync(path.join(SRC_ROOT, "App.jsx"), "utf8");
  assert.match(appSrc, /PassBookingsPage/);
  assert.match(appSrc, /path="\/ticket-pass"/);
  assert.match(appSrc, /path="\/pass-bookings"/);
});

test("Booking validation & lifecycle action helpers enforce clear errors and transitions", () => {
  assert.equal(
    validateManualBookingForm({
      center_id: "",
      slot_id: "s1",
      applicant_name: "Asha",
      applicant_phone: "9822001122",
      pass_category: "open_ended_pass",
    }),
    "Select an active pass center."
  );
  assert.equal(
    validateManualBookingForm({
      center_id: "c1",
      slot_id: "s1",
      applicant_name: "Asha Patil",
      applicant_phone: "12345",
      pass_category: "open_ended_pass",
    }),
    "Enter a valid 10-digit Indian mobile number (starting with 6-9)."
  );
  assert.equal(
    validateManualBookingForm({
      center_id: "c1",
      slot_id: "s1",
      applicant_name: "Asha Patil",
      applicant_phone: "9822001122",
      pass_category: "student_pass",
    }),
    ""
  );

  assert.match(
    validateCenterForm({
      code: "X",
      name: "Test",
      address: "Addr",
      open_time: "09:00",
      close_time: "17:00",
      working_days: [0],
      slot_duration_minutes: 30,
      default_slot_capacity: 5,
    }),
    /Center code/
  );
  assert.match(
    validateSlotGenerateForm({ center_id: "c1", date_from: "2026-12-10", date_to: "2026-12-09" }),
    /End date/
  );

  assert.deepEqual(getAllowedBookingActions("CONFIRMED"), {
    canConfirmHold: false,
    canCheckIn: true,
    canComplete: false,
    canMarkNoShow: true,
    canReschedule: true,
    canCancel: true,
  });
  assert.deepEqual(getAllowedBookingActions("COMPLETED"), {
    canConfirmHold: false,
    canCheckIn: false,
    canComplete: false,
    canMarkNoShow: false,
    canReschedule: false,
    canCancel: false,
  });
  assert.equal(formatPassCategory("student_pass"), "Student Pass");
  assert.equal(formatSourceChannel("telephony_exotel"), "Exotel Voice Call");
  assert.match(createIdempotencyKey(), /^adm-/);
});

test("adminApi booking endpoints forward filters, idempotency header, and never swallow API errors", async () => {
  const sessionMap = new Map([[TOKEN_KEY, "jwt-booking-test"]]);
  globalThis.sessionStorage = {
    getItem: (k) => (sessionMap.has(k) ? sessionMap.get(k) : null),
    setItem: (k, v) => sessionMap.set(k, String(v)),
    removeItem: (k) => sessionMap.delete(k),
  };

  const calls = [];
  const origFetch = globalThis.fetch;
  globalThis.fetch = async (url, opts) => {
    calls.push({ url, opts });
    if (url.includes("/bookings?") && opts.method !== "POST") {
      return new Response(
        JSON.stringify({
          items: [{ booking_id: "b1", booking_ref: "PAS-20261208-ABC123", status: "CONFIRMED" }],
          total: 1,
          kpis: { todays_bookings: 1, pending_checkins: 1, completed_appointments: 0, available_slots: 4 },
        }),
        { status: 200, headers: { "content-type": "application/json" } }
      );
    }
    if (url.endsWith("/bookings") && opts.method === "POST") {
      return new Response(
        JSON.stringify({ detail: "Selected appointment slot is full.", code: "SLOT_FULL" }),
        { status: 409, headers: { "content-type": "application/json" } }
      );
    }
    return new Response(
      JSON.stringify({ booking: { booking_id: "b1", booking_ref: "PAS-20261208-ABC123", status: "CANCELLED" }, history: [{ history_id: "h1" }] }),
      { status: 200, headers: { "content-type": "application/json" } }
    );
  };

  try {
    const res = await adminApi.listBookings({ center_id: "c1", status: "CONFIRMED", q: "PAS-" });
    assert.equal(res.total, 1);
    assert.match(calls[0].url, /center_id=c1/);
    assert.match(calls[0].url, /status=CONFIRMED/);

    // Slot-full 409 must reject cleanly (never produce false success)
    await assert.rejects(
      () => adminApi.createBooking({ center_id: "c1", slot_id: "s1" }, "idem-123"),
      (err) => err instanceof ApiError && err.status === 409 && /full/i.test(err.message)
    );
    const sentIdem = new Headers(calls[1].opts.headers).get("Idempotency-Key");
    assert.equal(sentIdem, "idem-123");

    const cancelled = unwrapBookingResponse(await adminApi.cancelBooking("b1", "Requested"));
    assert.equal(cancelled.status, "CANCELLED");
    assert.equal(cancelled.history.length, 1);
  } finally {
    globalThis.fetch = origFetch;
  }
});

test("PassBookingsPage wires empty/loading/error/filter/confirmation states, RBAC, and status badges cleanly", () => {
  const pageSrc = fs.readFileSync(path.join(SRC_ROOT, "pages", "PassBookingsPage.jsx"), "utf8");
  assert.match(pageSrc, /hasPermission\("bookings:read"\)/);
  assert.match(pageSrc, /hasPermission\("bookings:write"\)/);
  assert.match(pageSrc, /<LoadingState/);
  assert.match(pageSrc, /<EmptyState/);
  assert.match(pageSrc, /<ErrorBanner/);
  assert.match(pageSrc, /<ConfirmDialog/);
  assert.match(pageSrc, /Cancel Pass Booking/);
  assert.match(pageSrc, /Mark Appointment No-Show/);
  assert.match(pageSrc, /Reschedule Slot/);
  assert.match(pageSrc, /subscribeBookingStream/);

  // KPI Cards must pass visible `label=` prop (matching KpiCard.jsx) and preserve dark-blue tones
  for (const requiredLabel of [
    'label="Today\'s Bookings"',
    'label="Pending Check-ins"',
    'label="Completed Appointments"',
    'label="Available Slots"',
  ]) {
    assert.ok(pageSrc.includes(requiredLabel), `Missing visible KPI ${requiredLabel}`);
  }
  assert.match(pageSrc, /tone="accent"/);
  assert.match(pageSrc, /tone="blue"/);
  assert.match(pageSrc, /tone="indigo"/);
  assert.match(pageSrc, /tone="neutral"/);

  // Booking status filter defaults to "" ("All Statuses"), preserves valid URL filter, never defaults to COMPLETED
  assert.equal(resolveBookingStatusFilter(null), "");
  assert.equal(resolveBookingStatusFilter(""), "");
  assert.equal(resolveBookingStatusFilter("UNKNOWN"), "");
  assert.equal(resolveBookingStatusFilter("confirmed"), "CONFIRMED");
  assert.equal(resolveBookingStatusFilter("COMPLETED"), "COMPLETED");
  assert.match(pageSrc, /<option value="">All Statuses<\/option>/);
  assert.match(pageSrc, /resolveBookingStatusFilter\(searchParams\.get\("status"\)\)/);

  const badgeSrc = fs.readFileSync(path.join(SRC_ROOT, "components", "ui", "ConsolePrimitives.jsx"), "utf8");
  for (const st of BOOKING_STATUS_OPTIONS.filter((s) => s !== "EXPIRED")) {
    assert.ok(badgeSrc.includes(st), `StatusBadge missing color mapping for ${st}`);
  }

  // Permission sanity check for read-only auditor vs operator
  assert.equal(hasUserPermission({ permissions: ["bookings:read"] }, "bookings:read"), true);
  assert.equal(hasUserPermission({ permissions: ["bookings:read"] }, "bookings:write"), false);
});

test("subscribeBookingStream uses Authorization header (no query token) and parses SSE events", async () => {
  const sessionMap = new Map([[TOKEN_KEY, "jwt-sse-secret"]]);
  globalThis.sessionStorage = {
    getItem: (k) => (sessionMap.has(k) ? sessionMap.get(k) : null),
    setItem: (k, v) => sessionMap.set(k, String(v)),
    removeItem: (k) => sessionMap.delete(k),
  };

  const encoder = new TextEncoder();
  const events = [];
  const statuses = [];
  let requestedUrl = "";
  let requestedAuth = "";

  const origFetch = globalThis.fetch;
  globalThis.fetch = async (url, opts) => {
    requestedUrl = url;
    requestedAuth = new Headers(opts.headers).get("Authorization");
    const stream = new ReadableStream({
      start(controller) {
        controller.enqueue(encoder.encode('event: connected\ndata: {"kpis":{"todays_bookings":2}}\n\n'));
        controller.enqueue(encoder.encode('event: booking.created\ndata: {"booking_ref":"PAS-1"}\n\n'));
        controller.close();
      },
    });
    return new Response(stream, { status: 200, headers: { "content-type": "text/event-stream" } });
  };

  try {
    const ctrl = new AbortController();
    subscribeBookingStream({
      signal: ctrl.signal,
      onStatusChange: (s) => statuses.push(s),
      onEvent: (ev) => events.push(ev),
    });
    await new Promise((r) => setTimeout(r, 30));

    assert.equal(requestedUrl.includes("jwt-sse-secret"), false);
    assert.equal(requestedAuth, "Bearer jwt-sse-secret");
    assert.equal(statuses[0], "live");
    assert.equal(events[0].event, "connected");
    assert.equal(events[0].data.kpis.todays_bookings, 2);
    assert.equal(events[1].event, "booking.created");
  } finally {
    globalThis.fetch = origFetch;
  }
});

test("Mobile number validation & normalization mirror backend phone_normalizer rules without raw leaks", () => {
  for (const validInput of [
    "9876543210",
    "09876543210",
    "919876543210",
    "+919876543210",
    "+91 98765-43210",
    "(09876) 543210",
  ]) {
    const res = normalizeIndianMobileNumber(validInput);
    assert.equal(res.valid, true, `Expected ${validInput} to be valid`);
    assert.equal(res.normalized, "+919876543210");
    assert.equal(res.error, "");
  }

  for (const invalidInput of [
    "",
    "   ",
    "12345",
    "5876543210",
    "98765432101234",
    "98765abc10",
    "+09876543210",
    "+19876543210",
    "98+76543210",
  ]) {
    const res = normalizeIndianMobileNumber(invalidInput);
    assert.equal(res.valid, false, `Expected invalid input to fail`);
    assert.equal(res.normalized, "");
    assert.equal(res.error, MOBILE_VALIDATION_ERROR);
    if (invalidInput.trim()) {
      assert.equal(res.error.includes(invalidInput.trim()), false);
    }
  }
});

test("Appointment date format DD/MM/YYYY display and past/invalid date rejection work cleanly", () => {
  assert.equal(formatIsoToDisplayDate("2026-12-08"), "08/12/2026");
  assert.equal(formatIsoToDisplayDate("2026-02-30"), "");
  assert.equal(validateAppointmentDate("2026-12-07", "2026-12-08"), "Appointment date cannot be in the past.");
  assert.equal(validateAppointmentDate("2026-12-08", "2026-12-08"), "");
  assert.equal(
    validateAppointmentDate("2027-03-01", "2026-12-08", "2027-02-06"),
    "Appointment date is outside the configured booking window."
  );
});

test("New booking form submission safety: empty slots, missing fields, past dates, slot race, duplicates & errors", async () => {
  const openSlot = {
    slot_id: "slot-1000",
    center_id: "ctr-demo",
    slot_date: "2026-12-10",
    start_time: "10:00",
    end_time: "10:30",
    available_count: 2,
    capacity: 2,
    is_blocked: false,
  };
  const blockedSlot = { ...openSlot, slot_id: "slot-blocked", is_blocked: true };
  const fullSlot = { ...openSlot, slot_id: "slot-full", available_count: 0 };

  // 4. No available slots disables Confirm Booking
  assert.deepEqual(filterOpenSlots([blockedSlot, fullSlot]), []);
  assert.equal(resolveCreateModalSlotSelection([blockedSlot, fullSlot], "slot-1000").slotId, "");
  assert.equal(
    isBookingSubmitDisabled({
      busy: false,
      slotsLoading: false,
      availableSlots: [],
      form: { center_id: "ctr-demo", slot_date: "2026-12-10", slot_id: "" },
      todayIso: "2026-12-08",
    }),
    true
  );

  // 3. Missing slot_id disables Confirm Booking and prevents submission
  assert.equal(
    isBookingSubmitDisabled({
      busy: false,
      slotsLoading: false,
      availableSlots: [openSlot],
      form: { center_id: "ctr-demo", slot_date: "2026-12-10", slot_id: "" },
      todayIso: "2026-12-08",
    }),
    true
  );
  let createCalls = 0;
  let slotCheckCalls = 0;
  const missingSlotRes = await executeManualBookingSubmit({
    form: {
      center_id: "ctr-demo",
      slot_date: "2026-12-10",
      slot_id: "",
      applicant_name: "Rajesh Kulkarni",
      applicant_phone: "9876543210",
      pass_category: "open_ended_pass",
    },
    availableSlots: [openSlot],
    idempotencyKey: "adm-k1",
    busyRef: { current: false },
    todayIso: "2026-12-08",
    listPassSlots: async () => {
      slotCheckCalls += 1;
      return { items: [openSlot] };
    },
    createBooking: async () => {
      createCalls += 1;
      return {};
    },
  });
  assert.equal(missingSlotRes.status, "validation_error");
  assert.equal(slotCheckCalls, 0);
  assert.equal(createCalls, 0);

  // 1. Missing applicant name prevents submission
  let nameValidationError = null;
  const missingNameRes = await executeManualBookingSubmit({
    form: {
      center_id: "ctr-demo",
      slot_date: "2026-12-10",
      slot_id: "slot-1000",
      applicant_name: " ",
      applicant_phone: "9876543210",
      pass_category: "open_ended_pass",
    },
    availableSlots: [openSlot],
    idempotencyKey: "adm-k2",
    busyRef: { current: false },
    todayIso: "2026-12-08",
    onValidationError: (v) => {
      nameValidationError = v;
    },
    listPassSlots: async () => ({ items: [openSlot] }),
    createBooking: async () => {
      createCalls += 1;
      return {};
    },
  });
  assert.equal(missingNameRes.status, "validation_error");
  assert.match(nameValidationError.errors.applicant_name, /full name/i);
  assert.equal(createCalls, 0);

  // 2. Invalid mobile number prevents submission
  const invalidPhoneCheck = validateManualBookingFields(
    {
      center_id: "ctr-demo",
      slot_date: "2026-12-10",
      slot_id: "slot-1000",
      applicant_name: "Rajesh Kulkarni",
      applicant_phone: "9876543210999",
      pass_category: "open_ended_pass",
    },
    { availableSlots: [openSlot], todayIso: "2026-12-08", requireDate: true }
  );
  assert.equal(invalidPhoneCheck.isValid, false);
  assert.equal(invalidPhoneCheck.errors.applicant_phone, MOBILE_VALIDATION_ERROR);

  // 5. Past appointment dates are rejected
  assert.equal(
    isBookingSubmitDisabled({
      busy: false,
      slotsLoading: false,
      availableSlots: [openSlot],
      form: { center_id: "ctr-demo", slot_date: "2026-12-07", slot_id: "slot-1000" },
      todayIso: "2026-12-08",
    }),
    true
  );
  const pastDateRes = await executeManualBookingSubmit({
    form: {
      center_id: "ctr-demo",
      slot_date: "2026-12-07",
      slot_id: "slot-1000",
      applicant_name: "Rajesh Kulkarni",
      applicant_phone: "9876543210",
      pass_category: "open_ended_pass",
    },
    availableSlots: [openSlot],
    idempotencyKey: "adm-k3",
    busyRef: { current: false },
    todayIso: "2026-12-08",
    listPassSlots: async () => ({ items: [openSlot] }),
    createBooking: async () => {
      createCalls += 1;
      return {};
    },
  });
  assert.equal(pastDateRes.status, "validation_error");
  assert.match(pastDateRes.error, /past/i);
  assert.equal(createCalls, 0);

  // 6. Valid slot enables submission when all required fields are valid & normalizes mobile number
  const validForm = {
    center_id: "ctr-demo",
    slot_date: "2026-12-10",
    slot_id: "slot-1000",
    applicant_name: " Rajesh Kulkarni ",
    applicant_phone: "09876543210",
    pass_category: "student_pass",
    language: "mr-IN",
    notes: "ID verified",
  };
  assert.equal(
    isBookingSubmitDisabled({
      busy: false,
      slotsLoading: false,
      availableSlots: [openSlot],
      form: validForm,
      todayIso: "2026-12-08",
    }),
    false
  );
  let sentPayload = null;
  let sentIdemKey = null;
  let successBooking = null;
  const successRes = await executeManualBookingSubmit({
    form: validForm,
    availableSlots: [openSlot],
    idempotencyKey: "adm-valid-1",
    busyRef: { current: false },
    todayIso: "2026-12-08",
    listPassSlots: async () => ({ items: [openSlot] }),
    createBooking: async (payload, idemKey) => {
      sentPayload = payload;
      sentIdemKey = idemKey;
      return { booking: { booking_id: "b-new", booking_ref: "PAS-20261210-AAA111", status: "CONFIRMED" } };
    },
    onSuccess: (created) => {
      successBooking = created;
    },
  });
  assert.equal(successRes.status, "created");
  assert.equal(sentPayload.applicant_phone, "+919876543210");
  assert.equal(sentPayload.applicant_name, "Rajesh Kulkarni");
  assert.equal(sentIdemKey, "adm-valid-1");
  assert.equal(successBooking.booking_ref, "PAS-20261210-AAA111");

  // 7. Slot becoming full before submission produces controlled error & never calls createBooking
  let staleSlotError = "";
  let refreshedSlotId = "keep-me";
  let slotRaceCreateCalls = 0;
  let slotRaceSuccessCalls = 0;
  const slotBecameFullRes = await executeManualBookingSubmit({
    form: validForm,
    availableSlots: [openSlot],
    idempotencyKey: "adm-race-1",
    busyRef: { current: false },
    todayIso: "2026-12-08",
    listPassSlots: async () => ({ items: [] }),
    createBooking: async () => {
      slotRaceCreateCalls += 1;
      return {};
    },
    onSlotsRefreshed: (_fresh, nextSlotId) => {
      refreshedSlotId = nextSlotId;
    },
    onError: (msg) => {
      staleSlotError = msg;
    },
    onSuccess: () => {
      slotRaceSuccessCalls += 1;
    },
  });
  assert.equal(slotBecameFullRes.status, "slot_unavailable");
  assert.equal(slotRaceCreateCalls, 0);
  assert.equal(slotRaceSuccessCalls, 0);
  assert.equal(refreshedSlotId, "");
  assert.match(staleSlotError, /No open slots remain/i);

  // 8. Duplicate clicks do not create duplicate bookings (busyRef blocks concurrent click)
  const sharedBusyRef = { current: false };
  let slowCreateCount = 0;
  let releaseCreate;
  const slowCreateGate = new Promise((resolve) => {
    releaseCreate = resolve;
  });
  const firstClick = executeManualBookingSubmit({
    form: validForm,
    availableSlots: [openSlot],
    idempotencyKey: "adm-dup-1",
    busyRef: sharedBusyRef,
    todayIso: "2026-12-08",
    listPassSlots: async () => ({ items: [openSlot] }),
    createBooking: async () => {
      slowCreateCount += 1;
      await slowCreateGate;
      return { booking: { booking_id: "b-dup", booking_ref: "PAS-20261210-DUP111", status: "CONFIRMED" } };
    },
  });
  const secondClick = await executeManualBookingSubmit({
    form: validForm,
    availableSlots: [openSlot],
    idempotencyKey: "adm-dup-1",
    busyRef: sharedBusyRef,
    todayIso: "2026-12-08",
    listPassSlots: async () => ({ items: [openSlot] }),
    createBooking: async () => {
      slowCreateCount += 1;
      return {};
    },
  });
  assert.equal(secondClick.status, "ignored_busy");
  releaseCreate();
  const firstDone = await firstClick;
  assert.equal(firstDone.status, "created");
  assert.equal(slowCreateCount, 1);
  assert.equal(sharedBusyRef.current, false);

  // 9. API errors do not falsely display booking success
  let apiErrMessage = "";
  let apiErrSuccessCount = 0;
  const apiFailRes = await executeManualBookingSubmit({
    form: validForm,
    availableSlots: [openSlot],
    idempotencyKey: "adm-fail-1",
    busyRef: { current: false },
    todayIso: "2026-12-08",
    listPassSlots: async () => ({ items: [openSlot] }),
    createBooking: async () => {
      throw new ApiError(409, "Selected appointment slot is full.");
    },
    onError: (msg) => {
      apiErrMessage = msg;
    },
    onSuccess: () => {
      apiErrSuccessCount += 1;
    },
  });
  assert.equal(apiFailRes.status, "api_error");
  assert.equal(apiErrMessage, "Selected appointment slot is full.");
  assert.equal(apiErrSuccessCount, 0);
});

test("New booking modal JSX exposes accessible labels, hints, grouped sections, and disabled empty slot option", () => {
  const pageSrc = fs.readFileSync(path.join(SRC_ROOT, "pages", "PassBookingsPage.jsx"), "utf8");

  // 10. Accessible labels and form sections
  assert.match(pageSrc, /htmlFor="bk-new-name"[\s\S]{0,120}Applicant Full Name \*/);
  assert.match(pageSrc, /id="bk-new-name"/);
  assert.match(pageSrc, /htmlFor="bk-new-phone"[\s\S]{0,120}Mobile Number \*/);
  assert.match(pageSrc, /id="bk-new-phone"/);
  assert.match(pageSrc, /htmlFor="bk-new-date"[\s\S]{0,120}Appointment Date \(DD\/MM\/YYYY\) \*/);
  assert.match(pageSrc, /id="bk-new-date"/);
  assert.match(pageSrc, /htmlFor="bk-new-slot"[\s\S]{0,120}Available Time Slot \*/);
  assert.match(pageSrc, /htmlFor="bk-new-center"[\s\S]{0,120}Pass Center \*/);
  assert.match(pageSrc, /htmlFor="bk-new-category"[\s\S]{0,120}Pass Category \*/);

  assert.match(pageSrc, /<legend[\s\S]{0,260}Appointment Details/);
  assert.match(pageSrc, /<legend[\s\S]{0,260}Applicant Details/);
  assert.match(pageSrc, /<legend[\s\S]{0,260}Pass Details/);

  assert.match(pageSrc, /<form noValidate onSubmit=\{handleCreateBooking\}/);
  assert.match(pageSrc, /<option value="" disabled>\s*No open slots on this date\s*<\/option>/);
  assert.match(pageSrc, /disabled=\{isCreateSubmitDisabled\}/);
  assert.match(pageSrc, /aria-invalid=/);
  assert.match(pageSrc, /aria-describedby=/);
  assert.match(pageSrc, /role="alert"/);
});

test("Asia/Kolkata slot expiration excludes past dates and started/expired today slots", async () => {
  assert.equal(BUSINESS_TIMEZONE, "Asia/Kolkata");

  // Exact bug-report clock: 2026-12-08 16:14 IST (= 10:44 UTC)
  const ist1614 = new Date("2026-12-08T10:44:00.000Z");
  assert.deepEqual(getIstNowParts(ist1614), { dateIso: "2026-12-08", timeHhmm: "16:14" });
  assert.equal(getTodayIsoIst(ist1614), "2026-12-08");

  // Cross-midnight boundary: 2026-12-08 19:00 UTC is already 2026-12-09 00:30 IST
  const utcEveningIstNextDay = new Date("2026-12-08T19:00:00.000Z");
  assert.deepEqual(getIstNowParts(utcEveningIstNextDay), { dateIso: "2026-12-09", timeHhmm: "00:30" });
  assert.equal(getTodayIsoIst(utcEveningIstNextDay), "2026-12-09");

  const expiredMorning = {
    slot_id: "s-0900",
    center_id: "c1",
    slot_date: "2026-12-08",
    start_time: "09:00",
    end_time: "09:30",
    available_count: 10,
    capacity: 10,
    is_blocked: false,
  };
  const startedSlot = {
    ...expiredMorning,
    slot_id: "s-1600",
    start_time: "16:00",
    end_time: "16:30",
  };
  const exactNowSlot = {
    ...expiredMorning,
    slot_id: "s-1614",
    start_time: "16:14",
    end_time: "16:44",
  };
  const pastDateSlot = {
    ...expiredMorning,
    slot_id: "s-yesterday",
    slot_date: "2026-12-07",
    start_time: "18:00",
    end_time: "18:30",
  };
  const futureTodaySlot = {
    ...expiredMorning,
    slot_id: "s-1630",
    start_time: "16:30",
    end_time: "17:00",
  };
  const tomorrowSlot = {
    ...expiredMorning,
    slot_id: "s-tomorrow",
    slot_date: "2026-12-09",
    start_time: "09:00",
    end_time: "09:30",
  };
  const serverExpiredFlagged = {
    ...futureTodaySlot,
    slot_id: "s-srv-exp",
    is_expired: true,
  };

  assert.equal(isSlotBookableInIst(expiredMorning, ist1614), false);
  assert.equal(isSlotBookableInIst(startedSlot, ist1614), false);
  assert.equal(isSlotBookableInIst(exactNowSlot, ist1614), false);
  assert.equal(isSlotBookableInIst(pastDateSlot, ist1614), false);
  assert.equal(isSlotBookableInIst(serverExpiredFlagged, ist1614), false);
  assert.equal(isSlotBookableInIst(futureTodaySlot, ist1614), true);
  assert.equal(isSlotBookableInIst(tomorrowSlot, ist1614), true);

  const visible = filterOpenSlots(
    [pastDateSlot, expiredMorning, startedSlot, exactNowSlot, serverExpiredFlagged, futureTodaySlot, tomorrowSlot],
    ist1614
  );
  assert.deepEqual(
    visible.map((s) => s.slot_id),
    ["s-1630", "s-tomorrow"]
  );

  // If modal only receives expired morning slot on 2026-12-08 at 16:14 IST, Confirm Booking is disabled
  assert.equal(
    isBookingSubmitDisabled({
      busy: false,
      slotsLoading: false,
      availableSlots: [expiredMorning],
      form: { center_id: "c1", slot_date: "2026-12-08", slot_id: "s-0900" },
      now: ist1614,
    }),
    true
  );

  // If slot passes its start_time before submit click (clock reaches 16:31 IST), executeManualBookingSubmit rejects without API call
  const ist1631 = new Date("2026-12-08T11:01:00.000Z");
  let createCalled = 0;
  const expiredOnClick = await executeManualBookingSubmit({
    form: {
      center_id: "c1",
      slot_date: "2026-12-08",
      slot_id: "s-1630",
      applicant_name: "Asha Patil",
      applicant_phone: "9876543210",
      pass_category: "open_ended_pass",
    },
    availableSlots: [futureTodaySlot],
    idempotencyKey: "adm-exp-1",
    busyRef: { current: false },
    now: ist1631,
    listPassSlots: async () => ({ items: [] }),
    createBooking: async () => {
      createCalled += 1;
      return {};
    },
  });
  assert.equal(expiredOnClick.status, "validation_error");
  assert.equal(createCalled, 0);
});

test("PassBookingsPage surfaces PASS_BOOKING_ENABLED status banner and blocks create/reschedule when disabled", () => {
  const pageSrc = fs.readFileSync(path.join(SRC_ROOT, "pages", "PassBookingsPage.jsx"), "utf8");
  assert.match(pageSrc, /booking-disabled-banner/);
  assert.match(pageSrc, /PASS_BOOKING_ENABLED=false/);
  assert.match(pageSrc, /setBookingEnabled\(res\.booking_enabled\)/);
  assert.match(pageSrc, /disabled=\{!bookingEnabled \|\| activeCenters\.length === 0\}/);
  assert.match(pageSrc, /actions\.canReschedule && bookingEnabled/);
});
