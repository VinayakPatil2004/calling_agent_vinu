/**
 * Contract helper for GET /api/admin/overview payload validation and volume_chart normalization.
 */

export function normalizeOverviewPayload(payload) {
  if (!payload || typeof payload !== "object" || Array.isArray(payload)) {
    throw new Error("Invalid overview response from server.");
  }
  const rawSeries = Array.isArray(payload.volume_chart) ? payload.volume_chart : [];
  const volumeChart = rawSeries
    .filter((pt) => pt && typeof pt === "object" && pt.date)
    .map((pt) => ({
      date: String(pt.date),
      total: Number(pt.total ?? 0) || 0,
      completed: Number(pt.completed ?? 0) || 0,
      other: Number(pt.other ?? 0) || 0,
    }));

  return {
    ...payload,
    volume_chart: volumeChart,
  };
}
