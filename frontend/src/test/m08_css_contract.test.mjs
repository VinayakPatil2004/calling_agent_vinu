import test from "node:test";
import assert from "node:assert/strict";
import fs from "node:fs";
import path from "node:path";
import { fileURLToPath } from "node:url";

const __dirname = path.dirname(fileURLToPath(import.meta.url));
const SRC_ROOT = path.resolve(__dirname, "..");

function walkCode(dir) {
  const out = [];
  for (const entry of fs.readdirSync(dir, { withFileTypes: true })) {
    const full = path.join(dir, entry.name);
    if (entry.isDirectory()) out.push(...walkCode(full));
    else if (/\.(js|jsx|css)$/.test(entry.name)) out.push(full);
  }
  return out;
}

test("index.css defines .table-scroll and every CSS custom property referenced across frontend/src (M-08)", () => {
  const css = fs.readFileSync(path.join(SRC_ROOT, "index.css"), "utf8");

  assert.match(css, /--color-surface-subtle\s*:\s*#F8F5EE/i);
  assert.match(css, /\.table-scroll\s*\{[^}]*overflow-x\s*:\s*auto/s);

  const definedVars = new Set(
    [...css.matchAll(/(--[a-zA-Z0-9_-]+)\s*:/g)].map((m) => m[1])
  );
  assert.ok(definedVars.has("--color-surface-subtle"));

  const missingVars = [];
  for (const file of walkCode(SRC_ROOT)) {
    const content = fs.readFileSync(file, "utf8");
    for (const m of content.matchAll(/var\((--[a-zA-Z0-9_-]+)\)/g)) {
      if (!definedVars.has(m[1])) {
        missingVars.push(`${path.relative(SRC_ROOT, file)}: ${m[1]}`);
      }
    }
  }
  assert.deepEqual(missingVars, [], `Undefined CSS variables: ${missingVars.join(", ")}`);
});
