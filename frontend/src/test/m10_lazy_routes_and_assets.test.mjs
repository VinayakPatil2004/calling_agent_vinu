import test from "node:test";
import assert from "node:assert/strict";
import fs from "node:fs";
import path from "node:path";
import { fileURLToPath } from "node:url";

const __dirname = path.dirname(fileURLToPath(import.meta.url));
const SRC_ROOT = path.resolve(__dirname, "..");
const FRONTEND_ROOT = path.resolve(SRC_ROOT, "..");
const REPO_ROOT = path.resolve(FRONTEND_ROOT, "..");
const STATIC_ADMIN_DIR = path.join(REPO_ROOT, "backend", "app", "static", "admin");

test("App.jsx lazy-loads all module routes and unused raster assets are purged (M-10)", () => {
  const appSrc = fs.readFileSync(path.join(SRC_ROOT, "App.jsx"), "utf8");
  assert.match(appSrc, /Suspense/);
  assert.match(appSrc, /lazy\(/);
  assert.match(appSrc, /const DashboardContent = lazy\(/);
  assert.match(appSrc, /const AdminLandmarks = lazy\(/);

  const viteCfg = fs.readFileSync(path.join(FRONTEND_ROOT, "vite.config.js"), "utf8");
  assert.match(viteCfg, /manualChunks/);

  const removedFiles = [
    "admin-avatar.jpg",
    "bg-cityscape.png",
    "header-bus-banner.jpg",
    "sidebar-city-bus.jpg",
  ];
  for (const name of removedFiles) {
    assert.equal(
      fs.existsSync(path.join(FRONTEND_ROOT, "public", name)),
      false,
      `Unused raster asset still exists in frontend/public/: ${name}`
    );
  }
  assert.equal(fs.existsSync(path.join(FRONTEND_ROOT, "public", "citilinc-logo.png")), true);

  // Also verify built output chunks if backend/app/static/admin exists
  if (fs.existsSync(STATIC_ADMIN_DIR)) {
    for (const name of removedFiles) {
      assert.equal(
        fs.existsSync(path.join(STATIC_ADMIN_DIR, name)),
        false,
        `Unused raster asset still exists in backend/app/static/admin/: ${name}`
      );
    }
    const assetsDir = path.join(STATIC_ADMIN_DIR, "assets");
    if (fs.existsSync(assetsDir)) {
      const jsChunks = fs.readdirSync(assetsDir).filter((f) => f.endsWith(".js"));
      assert.ok(jsChunks.length >= 10, `Expected code-split route chunks, got ${jsChunks.length}`);
      for (const chunk of jsChunks) {
        const sizeKb = fs.statSync(path.join(assetsDir, chunk)).size / 1024;
        assert.ok(sizeKb < 500, `JS chunk ${chunk} exceeds 500 kB (${sizeKb.toFixed(1)} kB)`);
      }
    }
  }
});
