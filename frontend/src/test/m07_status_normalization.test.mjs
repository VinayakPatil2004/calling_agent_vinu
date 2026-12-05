import test from "node:test";
import assert from "node:assert/strict";
import fs from "node:fs";
import path from "node:path";
import { fileURLToPath } from "node:url";

import {
  countQueryIntelligenceStatuses,
  getHealthCardTone,
  normalizeStatusUpper,
} from "../utils/statusHelpers.js";

const __dirname = path.dirname(fileURLToPath(import.meta.url));
const SRC_DIR = path.resolve(__dirname, "..");

test("getHealthCardTone handles lowercase backend healthy/standalone/degraded/unavailable statuses (M-07)", () => {
  assert.equal(getHealthCardTone("overall", "healthy"), "success");
  assert.equal(getHealthCardTone("overall", "degraded"), "warning");
  assert.equal(getHealthCardTone("overall", "unavailable"), "danger");

  assert.equal(getHealthCardTone("database", "healthy"), "accent");
  assert.equal(getHealthCardTone("database", "OK"), "accent");
  assert.equal(getHealthCardTone("database", "unavailable"), "danger");

  assert.equal(getHealthCardTone("redis", "healthy"), "success");
  assert.equal(getHealthCardTone("redis", "connected"), "success");
  assert.equal(getHealthCardTone("redis", "standalone"), "neutral");
  assert.equal(getHealthCardTone("redis", "degraded"), "warning");
});

test("countQueryIntelligenceStatuses handles lowercase and uppercase QI statuses cleanly (M-07)", () => {
  assert.equal(normalizeStatusUpper(" pending_approval "), "PENDING_APPROVAL");
  const counts = countQueryIntelligenceStatuses([
    { status: "pending_approval" },
    { status: "PENDING" },
    { status: "approved" },
    { status: "PROMOTED" },
    { status: "rejected" },
    {},
  ]);
  assert.deepEqual(counts, { pendingCount: 2, approvedCount: 2 });

  const healthSrc = fs.readFileSync(path.join(SRC_DIR, "pages", "SystemHealthPage.jsx"), "utf8");
  assert.match(healthSrc, /getHealthCardTone/);
  assert.equal(healthSrc.includes('=== "OK"'), false);
  assert.equal(healthSrc.includes('=== "CONNECTED"'), false);

  const qiSrc = fs.readFileSync(path.join(SRC_DIR, "pages", "QueryIntelligencePage.jsx"), "utf8");
  assert.match(qiSrc, /countQueryIntelligenceStatuses/);
});
