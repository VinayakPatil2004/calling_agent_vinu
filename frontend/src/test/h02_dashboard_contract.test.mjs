import test from "node:test";
import assert from "node:assert/strict";
import fs from "node:fs";
import path from "node:path";
import { fileURLToPath } from "node:url";

import { normalizeOverviewPayload } from "../utils/overviewContracts.js";

const __dirname = path.dirname(fileURLToPath(import.meta.url));
const DASHBOARD_PATH = path.resolve(__dirname, "..", "pages", "DashboardContent.jsx");

test("normalizeOverviewPayload preserves backend total/completed volume_chart keys and rejects malformed payloads", () => {
  const populated = normalizeOverviewPayload({
    total_calls: 12,
    completed_calls: 9,
    volume_chart: [
      { date: "2026-12-03", total: 5, completed: 4, other: 1 },
      { date: "2026-12-04", total: 7, completed: 5, other: 2 },
    ],
  });
  assert.equal(populated.volume_chart.length, 2);
  assert.deepEqual(populated.volume_chart[0], {
    date: "2026-12-03",
    total: 5,
    completed: 4,
    other: 1,
  });

  const empty = normalizeOverviewPayload({ total_calls: 0, volume_chart: [] });
  assert.deepEqual(empty.volume_chart, []);

  for (const bad of [null, undefined, [], "bad"]) {
    assert.throws(() => normalizeOverviewPayload(bad), /Invalid overview response/);
  }
});

test("DashboardContent.jsx binds Recharts Area series to exact backend keys total and completed (H-02)", () => {
  const src = fs.readFileSync(DASHBOARD_PATH, "utf8");
  assert.match(src, /dataKey="total"/);
  assert.match(src, /dataKey="completed"/);
  assert.equal(src.includes('dataKey="total_calls"'), false);
  assert.equal(src.includes('dataKey="completed_calls"'), false);
  assert.match(src, /normalizeOverviewPayload/);
  assert.match(src, /<LoadingState/);
  assert.match(src, /<EmptyState/);
  assert.match(src, /<ErrorBanner/);
});
