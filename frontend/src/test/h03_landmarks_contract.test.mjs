import test from "node:test";
import assert from "node:assert/strict";
import fs from "node:fs";
import path from "node:path";
import { fileURLToPath } from "node:url";

import {
  createSafePopupContent,
  extractRouteMapGeometry,
  normalizePolicyRow,
} from "../utils/transitContracts.js";

const __dirname = path.dirname(fileURLToPath(import.meta.url));
const LANDMARKS_PATH = path.resolve(__dirname, "..", "components", "AdminLandmarks.jsx");

test("extractRouteMapGeometry supports backend { lat, lon } and polyline while dropping invalid coords (H-03)", () => {
  const res = extractRouteMapGeometry({
    stops: [
      { station_id: 1, name: "CBS", lat: 19.9975, lon: 73.7898 },
      { station_id: 2, name: "Nimani", lat: 20.005, lon: 73.795 },
      { station_id: 3, name: "Broken Zero", lat: 0, lon: 0 },
      { station_id: 4, name: "Out of Range", lat: 120, lon: 73.79 },
      { station_id: 5, name: "Missing Lon", lat: 19.99 },
      null,
    ],
    polyline: [
      [19.9975, 73.7898],
      [20.001, 73.792],
      [20.005, 73.795],
    ],
  });

  assert.equal(res.points.length, 2);
  assert.deepEqual(res.points[0], { lat: 19.9975, lon: 73.7898, name: "CBS" });
  assert.deepEqual(res.points[1], { lat: 20.005, lon: 73.795, name: "Nimani" });
  assert.equal(res.polyline.length, 3);
  assert.deepEqual(res.polyline[1], [20.001, 73.792]);

  // Also preserves legacy lng fallback if present, and empty/malformed safety
  const lngFallback = extractRouteMapGeometry({
    stops: [{ lat: 19.98, lng: 73.77, stationname: "Dwarka" }],
  });
  assert.deepEqual(lngFallback.points, [{ lat: 19.98, lon: 73.77, name: "Dwarka" }]);
  assert.deepEqual(extractRouteMapGeometry(null), { points: [], polyline: [] });
});

test("normalizePolicyRow extracts backend intent, question_variants, and answer.{en,mr,hi} cleanly (H-03)", () => {
  const row = normalizePolicyRow(
    {
      id: "PASS_DAY_ISSUANCE_001",
      category: "pass_issuance",
      intent: "day_pass_issuance",
      question_variants: ["1 दिवसाचा पास कुठून काढू?", "where can I buy a 1 day bus pass?"],
      answer: {
        mr: "सिटीलिंकचा १ दिवसाचा ओपन पास (₹११०)",
        hi: "सिटीलिंक का 1 दिन का ओपन पास",
        en: "CityLinc's 1-day open pass (₹110)",
      },
    },
    0
  );
  assert.equal(row.id, "PASS_DAY_ISSUANCE_001");
  assert.equal(row.category, "pass_issuance");
  assert.equal(row.intent, "day_pass_issuance");
  assert.equal(row.title, "1 दिवसाचा पास कुठून काढू?");
  assert.equal(row.answerSummary, "CityLinc's 1-day open pass (₹110)");

  const mrOnly = normalizePolicyRow({ id: "P2", intent: "helpline_info", answer: { mr: "हेल्पलाइन 0253-2570000" } }, 1);
  assert.equal(mrOnly.title, "helpline info");
  assert.equal(mrOnly.answerSummary, "हेल्पलाइन 0253-2570000");

  const bad = normalizePolicyRow(null, 4);
  assert.equal(bad.id, "POL-5");
  assert.equal(bad.title, "—");
  assert.equal(bad.answerSummary, "—");
});

test("createSafePopupContent neutralizes HTML payloads via textContent DOM element (H-03)", () => {
  let assignedText = "";
  const fakeDoc = {
    createElement: (tag) => ({
      tag,
      set textContent(v) {
        assignedText = v;
      },
      get textContent() {
        return assignedText;
      },
    }),
  };
  const payload = '<img src=x onerror="alert(1)">';
  const node = createSafePopupContent(payload, fakeDoc);
  assert.equal(node.tag, "span");
  assert.equal(node.textContent, payload);

  const src = fs.readFileSync(LANDMARKS_PATH, "utf8");
  assert.match(src, /extractRouteMapGeometry/);
  assert.match(src, /normalizePolicyRow/);
  assert.match(src, /createSafePopupContent/);

  // M-06: verify every bindPopup call in AdminLandmarks uses createSafePopupContent (never raw strings)
  const bindMatches = [...src.matchAll(/\.bindPopup\(([^)]+)\)/g)];
  assert.ok(bindMatches.length >= 1);
  for (const m of bindMatches) {
    assert.match(m[1], /^createSafePopupContent\(/);
  }
});
