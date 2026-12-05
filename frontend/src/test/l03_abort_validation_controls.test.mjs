import test from "node:test";
import assert from "node:assert/strict";
import fs from "node:fs";
import path from "node:path";
import { fileURLToPath } from "node:url";

const __dirname = path.dirname(fileURLToPath(import.meta.url));
const SRC_ROOT = path.resolve(__dirname, "..");

test("Detail modals and secondary preloads use AbortController / useLatestRequest signals (L-03)", () => {
  const callsSrc = fs.readFileSync(path.join(SRC_ROOT, "pages", "CallHistoryContent.jsx"), "utf8");
  assert.match(callsSrc, /detailReq = useLatestRequest\(\)/);
  assert.match(callsSrc, /adminApi\.getCallDetail\(callId,\s*signal\)/);
  assert.match(callsSrc, /sort_by:\s*sortBy/);
  assert.match(callsSrc, /sort_order:\s*sortOrder/);

  const mapSrc = fs.readFileSync(path.join(SRC_ROOT, "components", "AdminLandmarks.jsx"), "utf8");
  assert.match(mapSrc, /getKnowledgeSummary\(ctrl\.signal\)/);
  assert.match(mapSrc, /detailReq = useLatestRequest\(\)/);
  assert.match(mapSrc, /getKnowledgeRouteDetail\(routeId,\s*signal\)/);
  assert.match(mapSrc, /getLocationRouteDetail\(routeId,\s*signal\)/);

  const ttSrc = fs.readFileSync(path.join(SRC_ROOT, "pages", "TimetableContent.jsx"), "utf8");
  assert.match(ttSrc, /listKnowledgeRoutes\(\{ limit: 500, offset: 0 \},\s*ctrl\.signal\)/);
  assert.match(ttSrc, /return \(\) => ctrl\.abort\(\)/);

  const audSrc = fs.readFileSync(path.join(SRC_ROOT, "pages", "AuditLogsPage.jsx"), "utf8");
  assert.match(audSrc, /dateFrom && dateTo && dateFrom > dateTo/);

  const latestReqSrc = fs.readFileSync(path.join(SRC_ROOT, "hooks", "useLatestRequest.js"), "utf8");
  assert.match(latestReqSrc, /useMemo\(\s*\(\)\s*=>\s*\(\{\s*next,\s*isLatest\s*\}\),\s*\[next,\s*isLatest\]\s*\)/);
});
