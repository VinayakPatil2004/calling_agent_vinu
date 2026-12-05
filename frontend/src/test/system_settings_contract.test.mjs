import test from "node:test";
import assert from "node:assert/strict";
import fs from "node:fs";
import path from "node:path";

const FRONTEND_SRC = path.resolve(import.meta.dirname, "..");

test("SystemSettingsContent & client expose Sarvam rotation, password update, and agent pipeline usage safely", () => {
  const clientSrc = fs.readFileSync(path.join(FRONTEND_SRC, "api", "client.js"), "utf8");
  const settingsSrc = fs.readFileSync(path.join(FRONTEND_SRC, "pages", "SystemSettingsContent.jsx"), "utf8");

  // Client API bindings
  assert.match(clientSrc, /getSystemRuntimeSettings\s*:/);
  assert.match(clientSrc, /updateSarvamApiKey\s*:/);
  assert.match(clientSrc, /changeOwnPassword\s*:/);

  // RBAC & governance invariants preserved
  assert.ok(settingsSrc.includes("if (!user)"), "Missing unauthenticated user guard");
  assert.ok(settingsSrc.includes("PILOT_MODE_ENABLED=False"), "Pilot mode read-only invariant missing");
  assert.ok(settingsSrc.includes('value="BLOCKED"'), "Live voice panel BLOCKED status missing");

  // Credential forms & Agent usage sections present
  assert.ok(settingsSrc.includes('id="sarvam-api-key-input"'), "Missing Sarvam API key input");
  assert.ok(settingsSrc.includes("updateSarvamApiKey"), "Missing Sarvam API key mutation wiring");
  assert.ok(settingsSrc.includes('id="self-current-pw"'), "Missing self-service current password input");
  assert.ok(settingsSrc.includes("changeOwnPassword"), "Missing self-service password change wiring");
  assert.ok(settingsSrc.includes("How the Calling Agent Works"), "Missing Agent workflow usage explanation");
});
