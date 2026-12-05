import React, { useCallback, useEffect, useRef, useState } from "react";
import L from "leaflet";
import "leaflet/dist/leaflet.css";
import { Bus, Eye, MapPin, RefreshCw, Search } from "lucide-react";
import { adminApi, ApiError, isAbortError } from "../api/client";
import { useAuth } from "../auth/rbac";
import { useLatestRequest } from "../hooks/useLatestRequest";
import {
  createSafePopupContent,
  extractRouteMapGeometry,
  normalizePolicyRow,
} from "../utils/transitContracts";
import { AccessibleModal } from "./ui/Modal";
import {
  EmptyState,
  ErrorBanner,
  LoadingState,
  PageHeader,
  PaginationFooter,
  StatusBadge,
} from "./ui/ConsolePrimitives";

export function AdminLandmarks() {
  const { hasPermission } = useAuth();
  const canRead = hasPermission("knowledge:read");
  const [tab, setTab] = useState("routes");
  const [summary, setSummary] = useState(null);
  const [items, setItems] = useState([]);
  const [faresData, setFaresData] = useState(null);
  const [total, setTotal] = useState(0);
  const [offset, setOffset] = useState(0);
  const [limit] = useState(50);
  const [q, setQ] = useState("");
  const [loading, setLoading] = useState(true);
  const [error, setError] = useState(null);

  const [routeDetail, setRouteDetail] = useState(null);
  const [geoRoute, setGeoRoute] = useState(null);
  const [detailLoading, setDetailLoading] = useState(false);

  const mapContainerRef = useRef(null);
  const mapRef = useRef(null);
  const { next, isLatest } = useLatestRequest();
  const detailReq = useLatestRequest();

  useEffect(() => {
    if (!canRead) return;
    const ctrl = new AbortController();
    adminApi
      .getKnowledgeSummary(ctrl.signal)
      .then((res) => {
        if (!ctrl.signal.aborted) setSummary(res);
      })
      .catch(() => {});
    return () => ctrl.abort();
  }, [canRead]);

  const loadTab = useCallback(
    async (targetTab = tab, targetOffset = offset, searchTerm = q) => {
      if (!canRead) {
        setLoading(false);
        return;
      }
      const { seq, signal } = next();
      setLoading(true);
      setError(null);
      try {
        if (targetTab === "routes") {
          const res = await adminApi.listKnowledgeRoutes({ q: searchTerm.trim() || undefined, limit, offset: targetOffset }, signal);
          if (isLatest(seq)) {
            setItems(res.items || []);
            setTotal(res.total || 0);
          }
        } else if (targetTab === "stops") {
          const res = await adminApi.listKnowledgeStops({ q: searchTerm.trim() || undefined, limit, offset: targetOffset }, signal);
          if (isLatest(seq)) {
            setItems(res.items || []);
            setTotal(res.total || 0);
          }
        } else if (targetTab === "policies") {
          const res = await adminApi.listKnowledgePolicies({ q: searchTerm.trim() || undefined }, signal);
          if (isLatest(seq)) {
            setItems(res.items || []);
            setTotal(res.total || (res.items || []).length);
          }
        } else if (targetTab === "fares") {
          const res = await adminApi.getKnowledgeFares(signal);
          if (isLatest(seq)) {
            setFaresData(res);
            setItems(res.slabs || []);
            setTotal(res.slabs_count || (res.slabs || []).length);
          }
        }
      } catch (err) {
        if (!isAbortError(err) && isLatest(seq)) {
          setError(err instanceof ApiError ? err.message : "Failed to load transit knowledge.");
        }
      } finally {
        if (isLatest(seq)) {
          setLoading(false);
        }
      }
    },
    [canRead, tab, offset, q, limit, next, isLatest]
  );

  useEffect(() => {
    loadTab(tab, offset, q);
  }, [canRead, tab, offset]); // eslint-disable-line react-hooks/exhaustive-deps

  const openRouteDetail = async (routeId) => {
    const { seq, signal } = detailReq.next();
    setDetailLoading(true);
    setRouteDetail(null);
    setGeoRoute(null);
    try {
      const [kr, geo] = await Promise.all([
        adminApi.getKnowledgeRouteDetail(routeId, signal),
        adminApi.getLocationRouteDetail(routeId, signal).catch((err) => {
          if (isAbortError(err)) throw err;
          return null;
        }),
      ]);
      if (detailReq.isLatest(seq)) {
        setRouteDetail(kr);
        setGeoRoute(geo);
      }
    } catch (err) {
      if (!isAbortError(err) && detailReq.isLatest(seq)) {
        setError(err instanceof ApiError ? err.message : "Failed to load route detail.");
      }
    } finally {
      if (detailReq.isLatest(seq)) {
        setDetailLoading(false);
      }
    }
  };

  useEffect(() => {
    if (!routeDetail || !mapContainerRef.current) return;
    if (mapRef.current) {
      mapRef.current.remove();
      mapRef.current = null;
    }
    const { points: pts, polyline } = extractRouteMapGeometry(geoRoute);

    const center = pts.length > 0 ? [pts[0].lat, pts[0].lon] : [19.9975, 73.7898];
    const map = L.map(mapContainerRef.current).setView(center, 12);
    L.tileLayer("https://{s}.tile.openstreetmap.org/{z}/{x}/{y}.png", {
      attribution: "&copy; OpenStreetMap contributors",
    }).addTo(map);
    if (polyline.length > 1) {
      const poly = L.polyline(polyline, { color: "#1B3B6F", weight: 4 }).addTo(map);
      map.fitBounds(poly.getBounds(), { padding: [20, 20] });
    }
    pts.forEach(({ lat, lon, name }) => {
      L.circleMarker([lat, lon], { radius: 4, color: "#E86A4A", fillOpacity: 0.9 })
        .bindPopup(createSafePopupContent(name))
        .addTo(map);
    });
    mapRef.current = map;

    return () => {
      if (mapRef.current) {
        mapRef.current.remove();
        mapRef.current = null;
      }
    };
  }, [routeDetail, geoRoute]);

  if (!canRead) {
    return (
      <div className="p-4 sm:p-6">
        <ErrorBanner message="Access Denied: Your role does not include knowledge:read permission." />
      </div>
    );
  }

  return (
    <div className="p-4 sm:p-6 space-y-4">
      <PageHeader
        title="Bus Routes & Transit Knowledge (Read-Only)"
        subtitle="Authoritative GTFS routes, stops, curated policies, and 32-stage fare tariffs served directly from /api/admin/knowledge/*."
        actions={
          <button
            type="button"
            onClick={() => loadTab(tab, offset, q)}
            className="inline-flex items-center gap-1.5 px-3 py-1.5 rounded-md border bg-white text-[13px] font-semibold focus-ring"
            style={{ borderColor: "var(--color-border-strong)" }}
          >
            <RefreshCw className="size-3.5" />
            Refresh
          </button>
        }
      />

      {summary && (
        <div className="grid grid-cols-2 sm:grid-cols-4 gap-3">
          <div className="card py-3 px-4">
            <div className="text-[11px] font-bold uppercase" style={{ color: "var(--color-text-muted)" }}>GTFS Routes</div>
            <div className="text-[18px] font-bold mt-0.5">{summary.routes_count}</div>
          </div>
          <div className="card py-3 px-4">
            <div className="text-[11px] font-bold uppercase" style={{ color: "var(--color-text-muted)" }}>Unique Stops</div>
            <div className="text-[18px] font-bold mt-0.5">{summary.stops_count}</div>
          </div>
          <div className="card py-3 px-4">
            <div className="text-[11px] font-bold uppercase" style={{ color: "var(--color-text-muted)" }}>Timetable Trips</div>
            <div className="text-[18px] font-bold mt-0.5">{summary.timetables_count}</div>
          </div>
          <div className="card py-3 px-4">
            <div className="text-[11px] font-bold uppercase" style={{ color: "var(--color-text-muted)" }}>Policies</div>
            <div className="text-[18px] font-bold mt-0.5">{summary.policies_count}</div>
          </div>
        </div>
      )}

      <div className="flex flex-wrap items-center justify-between gap-3">
        <div role="tablist" aria-label="Transit knowledge sections" className="flex flex-wrap gap-2">
          {[
            { id: "routes", label: "Routes" },
            { id: "stops", label: "Stops" },
            { id: "policies", label: "Curated Policies" },
            { id: "fares", label: "Fares & Passes" },
          ].map((t) => (
            <button
              key={t.id}
              type="button"
              role="tab"
              aria-selected={tab === t.id}
              onClick={() => {
                setTab(t.id);
                setOffset(0);
              }}
              className="px-3.5 py-1.5 rounded-md text-[13px] font-semibold border transition-theme focus-ring"
              style={{
                background: tab === t.id ? "var(--color-accent)" : "#FFFFFF",
                color: tab === t.id ? "#FFFFFF" : "var(--color-text-primary)",
                borderColor: tab === t.id ? "var(--color-accent)" : "var(--color-border-strong)",
              }}
            >
              {t.label}
            </button>
          ))}
        </div>

        {tab !== "fares" && (
          <form
            onSubmit={(e) => {
              e.preventDefault();
              setOffset(0);
              loadTab(tab, 0, q);
            }}
            className="flex items-center gap-2"
          >
            <div className="relative">
              <Search className="size-4 absolute left-2.5 top-1/2 -translate-y-1/2 pointer-events-none" style={{ color: "var(--color-text-muted)" }} />
              <input
                type="text"
                aria-label="Search transit dataset"
                value={q}
                onChange={(e) => setQ(e.target.value)}
                placeholder={`Search ${tab}…`}
                className="pl-8 pr-3 py-1.5 text-[13px]"
              />
            </div>
            <button
              type="submit"
              className="px-3 py-1.5 rounded-md text-[13px] font-semibold text-white"
              style={{ background: "var(--color-accent)" }}
            >
              Search
            </button>
          </form>
        )}
      </div>

      <ErrorBanner message={error} onRetry={() => loadTab(tab, offset, q)} />

      {loading ? (
        <LoadingState rows={6} label="Loading transit knowledge" />
      ) : (
        <div className="card p-0 overflow-hidden">
          {tab === "routes" && (
            <>
              {items.length === 0 ? (
                <div className="p-4"><EmptyState title="No matching routes" description="Try a different route number or stop name." /></div>
              ) : (
                <div className="overflow-x-auto">
                  <table>
                    <thead>
                      <tr>
                        <th scope="col">Route No</th>
                        <th scope="col">Route Name</th>
                        <th scope="col">Origin</th>
                        <th scope="col">Destination</th>
                        <th scope="col">Stops</th>
                        <th scope="col">Trips</th>
                        <th scope="col">Inspect</th>
                      </tr>
                    </thead>
                    <tbody>
                      {items.map((r) => (
                        <tr key={r.route_id}>
                          <td className="font-mono font-semibold text-[12.5px]"><Bus className="inline size-3.5 mr-1" />{r.route_number || r.rno}</td>
                          <td className="text-[12.5px]">{r.route_name}</td>
                          <td className="text-[12.5px]">{r.origin}</td>
                          <td className="text-[12.5px]">{r.destination}</td>
                          <td className="text-[12.5px]">{r.stops_count}</td>
                          <td className="text-[12.5px]">{r.zero_trip ? <StatusBadge value="ZERO TRIPS" /> : r.trips_count}</td>
                          <td>
                            <button
                              type="button"
                              onClick={() => openRouteDetail(r.route_id)}
                              className="inline-flex items-center gap-1 px-2.5 py-1 rounded border bg-white text-[12px] font-semibold"
                              style={{ borderColor: "var(--color-border-strong)" }}
                            >
                              <Eye className="size-3.5" />
                              Map &amp; Stops
                            </button>
                          </td>
                        </tr>
                      ))}
                    </tbody>
                  </table>
                </div>
              )}
              <PaginationFooter total={total} limit={limit} offset={offset} onChange={setOffset} />
            </>
          )}

          {tab === "stops" && (
            <>
              {items.length === 0 ? (
                <div className="p-4">
                  <EmptyState title="No matching stops" description="Try a different stop name, ID, or route number." />
                </div>
              ) : (
                <div className="overflow-x-auto">
                  <table>
                    <thead>
                      <tr>
                        <th scope="col">Station ID</th>
                        <th scope="col">Stop Name</th>
                        <th scope="col">Display Name</th>
                        <th scope="col">Serving Routes</th>
                      </tr>
                    </thead>
                    <tbody>
                      {items.map((s) => (
                        <tr key={s.station_id}>
                          <td className="font-mono text-[12px]"><MapPin className="inline size-3.5 mr-1" />{s.station_id}</td>
                          <td className="text-[12.5px] font-semibold">{s.stop_name}</td>
                          <td className="text-[12.5px]">{s.display_name}</td>
                          <td className="font-mono text-[12px]">{(s.routes || []).join(", ") || "—"}</td>
                        </tr>
                      ))}
                    </tbody>
                  </table>
                </div>
              )}
              <PaginationFooter total={total} limit={limit} offset={offset} onChange={setOffset} />
            </>
          )}

          {tab === "policies" && (
            items.length === 0 ? (
              <div className="p-4">
                <EmptyState title="No curated policies found" description="Try clearing the search query or refreshing policies." />
              </div>
            ) : (
              <div className="overflow-x-auto">
                <table>
                  <thead>
                    <tr>
                      <th scope="col">Policy ID</th>
                      <th scope="col">Category</th>
                      <th scope="col">Title / Question Variant</th>
                      <th scope="col">Answer Summary</th>
                    </tr>
                  </thead>
                  <tbody>
                    {items.map((rawPolicy, idx) => {
                      const p = normalizePolicyRow(rawPolicy, idx);
                      return (
                        <tr key={p.id}>
                          <td className="font-mono text-[12px]">{p.id}</td>
                          <td className="text-[12.5px]">{p.category}</td>
                          <td className="text-[12.5px]">
                            <div className="font-semibold">{p.title}</div>
                            {p.intent && (
                              <div className="font-mono text-[11px]" style={{ color: "var(--color-text-muted)" }}>
                                intent: {p.intent}
                              </div>
                            )}
                          </td>
                          <td className="text-[12.5px]">{p.answerSummary}</td>
                        </tr>
                      );
                    })}
                  </tbody>
                </table>
              </div>
            )
          )}

          {tab === "fares" && faresData && (
            <div className="p-4 space-y-4">
              <div className="text-[13px]" style={{ color: "var(--color-text-secondary)" }}>
                Tariff Version: <strong>{faresData.tariff_version}</strong> · Status: <strong>{faresData.tariff_status}</strong> · Daily Pass: <strong>₹{faresData.daily_pass_inr}</strong>
              </div>
              <div className="overflow-x-auto">
                <table>
                  <thead>
                    <tr>
                      <th scope="col">Stage</th>
                      <th scope="col">Distance Range (km)</th>
                      <th scope="col">Adult Fare (INR)</th>
                      <th scope="col">Child Fare (INR)</th>
                    </tr>
                  </thead>
                  <tbody>
                    {(faresData.slabs || []).map((slab) => (
                      <tr key={slab.stage}>
                        <td className="font-mono text-[12px]">{slab.stage}</td>
                        <td className="text-[12.5px]">{slab.min_km} – {slab.max_km ?? "62+"} km</td>
                        <td className="font-semibold">₹{slab.adult_fare_inr}</td>
                        <td>₹{slab.child_fare_inr}</td>
                      </tr>
                    ))}
                  </tbody>
                </table>
              </div>
            </div>
          )}
        </div>
      )}

      <AccessibleModal
        open={Boolean(routeDetail || detailLoading)}
        onClose={() => !detailLoading && setRouteDetail(null)}
        title={routeDetail ? `Route ${routeDetail.route?.route_number} — ${routeDetail.route?.route_name}` : "Loading Route Detail"}
        maxWidth="840px"
        busy={detailLoading}
      >
        {detailLoading || !routeDetail ? (
          <LoadingState rows={4} label="Loading route corridor and stops" />
        ) : (
          <div className="space-y-4">
            <div ref={mapContainerRef} className="h-64 w-full rounded-lg border" style={{ borderColor: "var(--color-border)" }} />
            <div className="text-[13px] font-semibold">
              Stops ({(routeDetail.stops || []).length}) · Trips ({routeDetail.trips_count})
            </div>
            <div className="max-h-56 overflow-y-auto border rounded-md" style={{ borderColor: "var(--color-border)" }}>
              <table>
                <thead>
                  <tr>
                    <th scope="col">Seq</th>
                    <th scope="col">Station ID</th>
                    <th scope="col">Stop Name</th>
                  </tr>
                </thead>
                <tbody>
                  {(routeDetail.stops || []).map((st, idx) => (
                    <tr key={`${st.stationid}-${idx}`}>
                      <td className="text-[12px]">{idx + 1}</td>
                      <td className="font-mono text-[12px]">{st.stationid}</td>
                      <td className="text-[12.5px]">{st.stationname}</td>
                    </tr>
                  ))}
                </tbody>
              </table>
            </div>
          </div>
        )}
      </AccessibleModal>
    </div>
  );
}
export default AdminLandmarks;
