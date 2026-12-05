import test from "node:test";
import assert from "node:assert/strict";
import fs from "node:fs";
import path from "node:path";
import { fileURLToPath } from "node:url";

const __dirname = path.dirname(fileURLToPath(import.meta.url));
const SRC_DIR = path.resolve(__dirname, "..");

test("ErrorBoundary.jsx implements safe fallback without leaking stack traces or secrets and recovers on reset or route change (H-05)", async () => {
  const ebSrc = fs.readFileSync(path.join(SRC_DIR, "components", "ui", "ErrorBoundary.jsx"), "utf8");
  assert.match(ebSrc, /static getDerivedStateFromError\(\)/);
  assert.match(ebSrc, /componentDidCatch\(\)/);
  assert.match(ebSrc, /componentDidUpdate\(prevProps\)/);
  assert.match(ebSrc, /role="alert"/);
  assert.match(ebSrc, /Try Again/);
  assert.match(ebSrc, /Return to Overview/);

  // Must NEVER display error.stack, componentStack, tokens, or secrets in rendered fallback
  assert.equal(ebSrc.includes(".stack"), false);
  assert.equal(ebSrc.includes("componentStack"), false);
  assert.equal(ebSrc.includes("sessionStorage"), false);
  assert.equal(ebSrc.includes("localStorage"), false);

  // Verify App.jsx wraps both root and inner <Routes> with resetKey={currentPath}
  const appSrc = fs.readFileSync(path.join(SRC_DIR, "App.jsx"), "utf8");
  assert.match(appSrc, /import \{ ErrorBoundary \} from "\.\/components\/ui\/ErrorBoundary"/);
  assert.match(appSrc, /resetKey=\{currentPath\}/);
  assert.match(appSrc, /onNavigateHome=\{\(\) => navigate\("\/dashboard", \{ replace: true \}\)\}/);
});
