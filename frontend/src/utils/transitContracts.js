/**
 * Contract helpers for Transit Map coordinates ({ lat, lon }) and
 * Curated Policies ({ intent, question_variants, answer.{mr,hi,en} }).
 */

function toFiniteCoord(val) {
  if (typeof val === "number") return Number.isFinite(val) ? val : null;
  if (typeof val === "string" && val.trim() !== "") {
    const parsed = Number(val);
    return Number.isFinite(parsed) ? parsed : null;
  }
  return null;
}

export function extractRouteMapGeometry(geoRoute) {
  if (!geoRoute || typeof geoRoute !== "object" || Array.isArray(geoRoute)) {
    return { points: [], polyline: [] };
  }

  const rawStops = Array.isArray(geoRoute.stops) ? geoRoute.stops : [];
  const points = [];
  for (const s of rawStops) {
    if (!s || typeof s !== "object") continue;
    const lat = toFiniteCoord(s.lat);
    const lon = toFiniteCoord(s.lon !== undefined ? s.lon : s.lng);
    if (lat === null || lon === null || lat === 0 || lon === 0) continue;
    if (lat < -90 || lat > 90 || lon < -180 || lon > 180) continue;
    points.push({
      lat,
      lon,
      name: String(s.name || s.stationname || s.stop_name || "Stop"),
    });
  }

  const rawPoly = Array.isArray(geoRoute.polyline) ? geoRoute.polyline : [];
  const polyline = [];
  for (const pair of rawPoly) {
    if (!Array.isArray(pair) || pair.length < 2) continue;
    const lat = toFiniteCoord(pair[0]);
    const lon = toFiniteCoord(pair[1]);
    if (lat === null || lon === null || lat === 0 || lon === 0) continue;
    if (lat < -90 || lat > 90 || lon < -180 || lon > 180) continue;
    polyline.push([lat, lon]);
  }

  return {
    points,
    polyline: polyline.length > 1 ? polyline : points.map((p) => [p.lat, p.lon]),
  };
}

export function normalizePolicyRow(policy, index = 0) {
  if (!policy || typeof policy !== "object" || Array.isArray(policy)) {
    return {
      id: `POL-${index + 1}`,
      category: "—",
      intent: "",
      title: "—",
      answerSummary: "—",
    };
  }

  const variants = Array.isArray(policy.question_variants)
    ? policy.question_variants.filter((v) => typeof v === "string" && v.trim())
    : [];
  const intentLabel =
    typeof policy.intent === "string" && policy.intent.trim()
      ? policy.intent.trim()
      : "";
  const formattedIntent = intentLabel ? intentLabel.replace(/_/g, " ") : "";

  const title =
    (typeof policy.title === "string" && policy.title.trim()) ||
    (typeof policy.question === "string" && policy.question.trim()) ||
    variants[0] ||
    formattedIntent ||
    "—";

  let answerSummary = "—";
  if (policy.answer && typeof policy.answer === "object" && !Array.isArray(policy.answer)) {
    answerSummary =
      policy.answer.en || policy.answer.mr || policy.answer.hi || "—";
  } else if (typeof policy.answer === "string" && policy.answer.trim()) {
    answerSummary = policy.answer.trim();
  } else if (policy.answer_mr || policy.answer_en || policy.content) {
    answerSummary = policy.answer_mr || policy.answer_en || policy.content;
  }

  return {
    id: String(policy.id || `POL-${index + 1}`),
    category: String(policy.category || "—"),
    intent: intentLabel,
    title: String(title),
    answerSummary: String(answerSummary || "—"),
  };
}

export function createSafePopupContent(label, doc = typeof document !== "undefined" ? document : null) {
  const safeText = String(label || "Stop");
  if (!doc || typeof doc.createElement !== "function") {
    return safeText;
  }
  const span = doc.createElement("span");
  span.textContent = safeText;
  return span;
}
