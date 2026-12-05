import test from "node:test";
import assert from "node:assert/strict";
import fs from "node:fs";
import path from "node:path";
import { fileURLToPath } from "node:url";

const __dirname = path.dirname(fileURLToPath(import.meta.url));
const SRC_ROOT = path.resolve(__dirname, "..");

function walkJsx(dir) {
  const files = [];
  for (const entry of fs.readdirSync(dir, { withFileTypes: true })) {
    const full = path.join(dir, entry.name);
    if (entry.isDirectory()) files.push(...walkJsx(full));
    else if (entry.name.endsWith(".jsx")) files.push(full);
  }
  return files;
}

function relativeLuminance(hex) {
  const clean = hex.replace("#", "");
  const [r, g, b] = [0, 2, 4].map((i) => {
    const c = parseInt(clean.slice(i, i + 2), 16) / 255;
    return c <= 0.03928 ? c / 12.92 : ((c + 0.055) / 1.055) ** 2.4;
  });
  return 0.2126 * r + 0.7152 * g + 0.0722 * b;
}

function contrastRatio(hex1, hex2) {
  const l1 = relativeLuminance(hex1);
  const l2 = relativeLuminance(hex2);
  return (Math.max(l1, l2) + 0.05) / (Math.min(l1, l2) + 0.05);
}

test("All table <th> headers across frontend/src include scope='col' and WCAG AA muted contrast passes (L-02)", () => {
  const css = fs.readFileSync(path.join(SRC_ROOT, "index.css"), "utf8");
  const mutedMatch = css.match(/--color-text-muted\s*:\s*(#[0-9a-fA-F]{6})/);
  assert.ok(mutedMatch, "--color-text-muted hex token missing");
  const mutedHex = mutedMatch[1];
  assert.ok(
    contrastRatio(mutedHex, "#FFFFFF") >= 4.5 && contrastRatio(mutedHex, "#FAF7F2") >= 4.5,
    `Muted color ${mutedHex} contrast below WCAG AA 4.5:1`
  );

  for (const file of walkJsx(SRC_ROOT)) {
    const src = fs.readFileSync(file, "utf8");
    const rel = path.relative(SRC_ROOT, file);
    const thTags = [...src.matchAll(/<th(?:\s[^>]*)?>/g)].map((m) => m[0]);
    for (const tag of thTags) {
      assert.match(tag, /scope="col"/, `${rel} contains <th> without scope="col": ${tag}`);
    }
  }
});

test("Clickable rows support keyboard Enter/Space, modal inputs are labeled, and Modal locks body scroll (L-02)", () => {
  for (const rel of ["pages/ComplaintsPage.jsx", "pages/IncidentsPage.jsx", "pages/AuditLogsPage.jsx"]) {
    const src = fs.readFileSync(path.join(SRC_ROOT, rel), "utf8");
    assert.match(src, /<tr[\s\S]*?tabIndex=\{0\}[\s\S]*?onKeyDown=/);
  }

  const cmpSrc = fs.readFileSync(path.join(SRC_ROOT, "pages", "ComplaintsPage.jsx"), "utf8");
  assert.match(cmpSrc, /htmlFor="cmp-transition-notes"/);
  assert.match(cmpSrc, /htmlFor="cmp-resolution-notes"/);
  assert.match(cmpSrc, /htmlFor="cmp-internal-comment"/);

  const incSrc = fs.readFileSync(path.join(SRC_ROOT, "pages", "IncidentsPage.jsx"), "utf8");
  assert.match(incSrc, /htmlFor="inc-timeline-note"/);

  const modalSrc = fs.readFileSync(path.join(SRC_ROOT, "components", "ui", "Modal.jsx"), "utf8");
  assert.match(modalSrc, /document\.body\.style\.overflow = "hidden"/);
  assert.match(modalSrc, /activeModalLocks/);

  const appSrc = fs.readFileSync(path.join(SRC_ROOT, "App.jsx"), "utf8");
  assert.equal(appSrc.includes("rgba(255,255,255,0.45)"), false);
});
