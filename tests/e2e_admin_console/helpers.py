"""
Shared opaque-box helpers, contract-flexibility extractors, PII/audit assertions,
and offline headless Chrome CDP driver for tests/e2e_admin_console/.

IMPORTANT: Do NOT import unimplemented/internal admin implementation modules
(e.g., backend.app.api.admin.* or backend.app.core.admin_auth) at module top level.
"""
from __future__ import annotations

import asyncio
import json
import re
import shutil
import socket
import sqlite3
import subprocess
import time
import urllib.request
from pathlib import Path
from typing import Any, Dict, Iterable, List, Optional, Sequence, Tuple

import websockets

ROOT_DIR = Path(__file__).resolve().parents[2]
CHROME_PATH = Path(r"C:\Program Files\Google\Chrome\Application\chrome.exe")
BASELINE_COMMIT = "bfd940861aedc47e81b2d2e74b1421bc0be207ad"

ALL_6_ROLES: Tuple[str, ...] = (
    "SUPER_ADMIN",
    "OPERATIONS_MANAGER",
    "COMPLAINT_OFFICER",
    "CALL_REVIEWER",
    "SYSTEM_OPERATOR",
    "AUDITOR_READ_ONLY",
)

COMPLAINT_STAGES: Tuple[str, ...] = (
    "NEW",
    "UNDER_REVIEW",
    "ASSIGNED",
    "IN_PROGRESS",
    "RESOLVED",
    "CLOSED",
)

INCIDENT_STAGES: Tuple[str, ...] = (
    "OPEN",
    "INVESTIGATING",
    "MITIGATED",
    "RESOLVED",
    "CLOSED",
)

INCIDENT_SEVERITIES: Tuple[str, ...] = ("SEV-1", "SEV-2", "SEV-3", "SEV-4")

LEGACY_7_TABLES: Tuple[str, ...] = (
    "daily_call_counters",
    "call_records",
    "active_sessions",
    "call_transcripts",
    "call_analytics",
    "call_evaluations",
    "semantic_corrections_cache",
)

ADMIN_8_TABLES: Tuple[str, ...] = (
    "admin_users",
    "admin_sessions",
    "complaints",
    "complaint_history",
    "query_intelligence_items",
    "incidents",
    "incident_updates",
    "admin_audit_logs",
)

ALL_10_SPA_ROUTES: Tuple[str, ...] = (
    "/admin/",
    "/admin/calls",
    "/admin/complaints",
    "/admin/query-intelligence",
    "/admin/analytics",
    "/admin/health",
    "/admin/incidents",
    "/admin/knowledge",
    "/admin/users",
    "/admin/audit-logs",
)

REQUIRED_7_DOCS: Tuple[str, ...] = (
    "ADMIN_CONSOLE_ARCHITECTURE.md",
    "ADMIN_DATABASE_DESIGN.md",
    "ADMIN_API_SPECIFICATION.md",
    "ADMIN_RBAC_AND_SECURITY.md",
    "ADMIN_IMPLEMENTATION_REPORT.md",
    "ADMIN_DEPLOYMENT_GUIDE.md",
    "ADMIN_OPERATIONS_RUNBOOK.md",
)


def free_tcp_port() -> int:
    """Allocates and returns an available loopback TCP port."""
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.bind(("127.0.0.1", 0))
        sock.listen(1)
        return int(sock.getsockname()[1])


def resolve_npm_executable() -> str:
    """Resolves npm executable across Windows (.CMD) and POSIX environments."""
    npm_path = shutil.which("npm") or shutil.which("npm.cmd") or shutil.which("npm.exe")
    if not npm_path:
        raise FileNotFoundError("npm executable not found on PATH.")
    return npm_path


# ---------------------------------------------------------------------------
# Contract-Flexibility Extraction Helpers
# ---------------------------------------------------------------------------

_DEFAULT_LIST_KEYS: Tuple[str, ...] = (
    "items",
    "results",
    "data",
    "calls",
    "complaints",
    "incidents",
    "users",
    "logs",
    "audit_logs",
    "routes",
    "stops",
    "timetables",
    "policies",
    "fares",
    "slabs",
    "queue",
    "entries",
    "updates",
    "history",
    "transcripts",
)

_DEFAULT_ITEM_KEYS: Tuple[str, ...] = (
    "item",
    "data",
    "user",
    "call",
    "complaint",
    "incident",
    "route",
    "result",
)


def extract_list(payload: Any, candidate_keys: Sequence[str] = _DEFAULT_LIST_KEYS) -> List[Any]:
    """Extracts a list from either a bare JSON array or a paginated/keyed dict envelope."""
    if isinstance(payload, list):
        return payload
    if isinstance(payload, dict):
        for key in candidate_keys:
            val = payload.get(key)
            if isinstance(val, list):
                return val
        # Fallback: single list value inside dict
        for val in payload.values():
            if isinstance(val, list):
                return val
    raise AssertionError(f"Expected list or list-containing envelope, got: {type(payload).__name__} -> {payload!r}")


def extract_item(payload: Any, candidate_keys: Sequence[str] = _DEFAULT_ITEM_KEYS) -> Dict[str, Any]:
    """Extracts an entity dict from either a flat object or a keyed wrapper."""
    if not isinstance(payload, dict):
        raise AssertionError(f"Expected JSON object, got {type(payload).__name__}: {payload!r}")
    for key in candidate_keys:
        if key in payload and isinstance(payload[key], dict):
            return payload[key]
    return payload


def first_present(mapping: Dict[str, Any], keys: Sequence[str], default: Any = None) -> Any:
    """Returns the first present key's value from mapping (preserving falsy 0/False/[] values)."""
    if not isinstance(mapping, dict):
        return default
    for k in keys:
        if k in mapping and mapping[k] is not None:
            return mapping[k]
    return default


def deep_find_values(obj: Any, candidate_keys: Sequence[str]) -> List[Any]:
    """Recursively collects values for any matching key names inside nested dicts/lists."""
    hits: List[Any] = []
    target_set = set(candidate_keys)
    if isinstance(obj, dict):
        for k, v in obj.items():
            if k in target_set:
                hits.append(v)
            hits.extend(deep_find_values(v, candidate_keys))
    elif isinstance(obj, list):
        for el in obj:
            hits.extend(deep_find_values(el, candidate_keys))
    return hits


def deep_contains_text(obj: Any, needle: str, case_sensitive: bool = False) -> bool:
    """Checks if needle appears anywhere inside serialized JSON structure."""
    serialized = json.dumps(obj, ensure_ascii=False, default=str) if not isinstance(obj, str) else obj
    if not case_sensitive:
        return needle.lower() in serialized.lower()
    return needle in serialized


# ---------------------------------------------------------------------------
# Auth & User HTTP Helpers
# ---------------------------------------------------------------------------

def try_login_admin(client: Any, username: str, password: str):
    """Posts credentials to /api/admin/auth/login and returns raw HTTP Response."""
    return client.post(
        "/api/admin/auth/login",
        json={"username": username, "password": password},
    )


def login_admin(client: Any, username: str, password: str) -> Dict[str, Any]:
    """Logs in an admin user and returns {access_token, user, headers, raw}."""
    resp = try_login_admin(client, username, password)
    assert resp.status_code == 200, (
        f"Admin login failed for '{username}': HTTP {resp.status_code} -> {resp.text}"
    )
    body = resp.json()
    token = body.get("access_token")
    assert isinstance(token, str) and len(token.split(".")) == 3, f"Expected 3-part JWT, got: {body!r}"
    user = body.get("user") if isinstance(body.get("user"), dict) else {}
    return {
        "access_token": token,
        "token_type": body.get("token_type", "bearer"),
        "expires_in": body.get("expires_in"),
        "user": user,
        "headers": {"Authorization": f"Bearer {token}"},
        "raw": body,
    }


def create_admin_user(
    client: Any,
    headers: Dict[str, str],
    username: str,
    password: str,
    role: str,
    full_name: Optional[str] = None,
    email: Optional[str] = None,
):
    """Creates an admin user via POST /api/admin/users and returns raw HTTP Response."""
    payload = {
        "username": username,
        "password": password,
        "role": role,
        "full_name": full_name or f"E2E {role.title().replace('_', ' ')}",
        "email": email or f"{username}@citylinc.e2e.local",
    }
    return client.post("/api/admin/users", headers=headers, json=payload)


# ---------------------------------------------------------------------------
# PII, Audit & SQLite Verification Helpers
# ---------------------------------------------------------------------------

def _expand_phone_variants(phone: str) -> List[str]:
    digits = re.sub(r"\D", "", phone or "")
    variants = [phone] if phone else []
    if len(digits) >= 10:
        tail10 = digits[-10:]
        variants.extend([tail10, f"+91{tail10}", f"91{tail10}", f"0{tail10}"])
    return [v for v in dict.fromkeys(variants) if len(v) >= 7]


def assert_no_raw_pii(
    payload: Any,
    raw_phones: Sequence[str] = (),
    secret_tokens: Sequence[str] = (),
) -> None:
    """
    Asserts serialized payload contains zero raw phone variants, zero secrets,
    and that any caller_masked field is genuinely masked.
    """
    serialized = json.dumps(payload, ensure_ascii=False, default=str) if not isinstance(payload, str) else payload

    for phone in raw_phones:
        for variant in _expand_phone_variants(phone):
            assert variant not in serialized, f"Raw phone PII '{variant}' leaked in payload: {serialized[:600]}"

    for secret in secret_tokens:
        if secret:
            assert secret not in serialized, f"Secret '{secret}' leaked in payload: {serialized[:600]}"

    # Check explicit caller_masked / phone fields if payload is JSON-like
    if not isinstance(payload, str):
        for masked_val in deep_find_values(payload, ("caller_masked", "caller_phone", "from_number")):
            if masked_val and isinstance(masked_val, str):
                # Must not expose 8+ consecutive digits in masked caller field
                assert not re.search(r"\d{7,}", masked_val), (
                    f"Unmasked caller digits found in caller_masked field: {masked_val!r}"
                )


def assert_audit_entry_exists(
    client: Any,
    headers: Dict[str, str],
    resource_type: Optional[str] = None,
    resource_id: Optional[str] = None,
    action_substr: Optional[str] = None,
    actor_username: Optional[str] = None,
) -> Dict[str, Any]:
    """Queries GET /api/admin/audit-logs and asserts at least one matching audit record exists."""
    params: Dict[str, Any] = {"limit": 100}
    if resource_type:
        params["resource_type"] = resource_type
    if actor_username:
        params["actor"] = actor_username
    resp = client.get("/api/admin/audit-logs", headers=headers, params=params)
    assert resp.status_code == 200, f"GET /api/admin/audit-logs failed: {resp.status_code} -> {resp.text}"
    rows = extract_list(resp.json(), ("items", "logs", "audit_logs", "results", "data"))
    for row in rows:
        if not isinstance(row, dict):
            continue
        if resource_type and str(row.get("resource_type", "")).lower() != resource_type.lower():
            continue
        if resource_id and str(row.get("resource_id", "")) != str(resource_id):
            continue
        if action_substr and action_substr.lower() not in str(row.get("action", "")).lower():
            continue
        if actor_username and str(row.get("actor_username", "")).lower() != actor_username.lower():
            continue
        return row
    raise AssertionError(
        f"Expected audit entry (resource_type={resource_type!r}, resource_id={resource_id!r}, "
        f"action_substr={action_substr!r}, actor={actor_username!r}) not found in {rows[:10]!r}"
    )


def assert_wal_and_fk(storage_engine: Any) -> None:
    """Verifies SQLite connection runs in WAL mode with foreign_keys=ON."""
    conn = storage_engine._get_connection()
    try:
        jm = conn.execute("PRAGMA journal_mode;").fetchone()[0]
        fk = conn.execute("PRAGMA foreign_keys;").fetchone()[0]
        assert str(jm).lower() == "wal", f"Expected SQLite WAL mode, got {jm!r}"
        assert int(fk) == 1, f"Expected PRAGMA foreign_keys=1, got {fk!r}"
    finally:
        conn.close()


def count_table_rows(db_path: Path, table_name: str) -> int:
    """Returns exact row count for table_name in SQLite file at db_path."""
    conn = sqlite3.connect(str(db_path))
    try:
        cur = conn.execute(f"SELECT COUNT(*) FROM {table_name}")
        return int(cur.fetchone()[0])
    finally:
        conn.close()


# ---------------------------------------------------------------------------
# Offline Headless Chrome CDP Driver (websockets + local Chrome)
# ---------------------------------------------------------------------------

class CDPBrowserSession:
    """
    Lightweight offline Chrome DevTools Protocol client over websockets.
    Captures console errors, uncaught JS exceptions, browser log errors, and HTTP 5xx responses.
    """

    def __init__(self, user_data_dir: Path, chrome_path: Path = CHROME_PATH):
        self.user_data_dir = Path(user_data_dir)
        self.chrome_path = Path(chrome_path)
        self.cdp_port = free_tcp_port()
        self.proc: Optional[subprocess.Popen] = None
        self.ws: Any = None
        self._msg_id = 0
        self._pending: Dict[int, asyncio.Future] = {}
        self._reader_task: Optional[asyncio.Task] = None

        self.console_errors: List[str] = []
        self.page_exceptions: List[str] = []
        self.log_errors: List[str] = []
        self.http_5xx: List[Dict[str, Any]] = []
        self.http_responses: List[Dict[str, Any]] = []

    async def __aenter__(self) -> "CDPBrowserSession":
        await self.start()
        return self

    async def __aexit__(self, exc_type, exc, tb) -> None:
        await self.close()

    async def start(self) -> None:
        if not self.chrome_path.exists():
            raise FileNotFoundError(f"Local Chrome binary not found at {self.chrome_path}")
        self.user_data_dir.mkdir(parents=True, exist_ok=True)
        cmd = [
            str(self.chrome_path),
            "--headless=new",
            f"--remote-debugging-port={self.cdp_port}",
            f"--user-data-dir={self.user_data_dir}",
            "--window-size=1440,920",
            "--disable-gpu",
            "--no-sandbox",
            "--disable-dev-shm-usage",
            "--no-first-run",
            "--no-default-browser-check",
            "about:blank",
        ]
        self.proc = subprocess.Popen(cmd, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)

        ws_url: Optional[str] = None
        for _ in range(30):
            try:
                with urllib.request.urlopen(f"http://127.0.0.1:{self.cdp_port}/json/list", timeout=1.5) as resp:
                    targets = json.loads(resp.read().decode("utf-8"))
                page_targets = [t for t in targets if t.get("type") == "page" and t.get("webSocketDebuggerUrl")]
                if page_targets:
                    ws_url = page_targets[0]["webSocketDebuggerUrl"]
                    break
            except Exception:
                await asyncio.sleep(0.25)

        if not ws_url:
            await self.close()
            raise RuntimeError(f"Chrome CDP page target unavailable on port {self.cdp_port}")

        self.ws = await websockets.connect(ws_url, max_size=50 * 1024 * 1024)
        self._reader_task = asyncio.create_task(self._pump_events())

        await self.send("Page.enable")
        await self.send("Runtime.enable")
        await self.send("Log.enable")
        await self.send("Network.enable")

    async def _pump_events(self) -> None:
        try:
            while self.ws is not None:
                raw = await self.ws.recv()
                msg = json.loads(raw)
                if "id" in msg:
                    fut = self._pending.pop(msg["id"], None)
                    if fut and not fut.done():
                        fut.set_result(msg)
                    continue

                method = msg.get("method")
                params = msg.get("params", {})
                if method == "Runtime.consoleAPICalled":
                    if params.get("type") == "error":
                        args = [a.get("value") or a.get("description") or "" for a in params.get("args", [])]
                        self.console_errors.append(" ".join(str(x) for x in args).strip())
                elif method == "Runtime.exceptionThrown":
                    details = params.get("exceptionDetails", {})
                    text = details.get("text") or ""
                    exc_desc = details.get("exception", {}).get("description", "")
                    self.page_exceptions.append(f"{text} {exc_desc}".strip())
                elif method == "Log.entryAdded":
                    entry = params.get("entry", {})
                    if entry.get("level") == "error":
                        self.log_errors.append(f"{entry.get('source', '')}: {entry.get('text', '')}".strip())
                elif method == "Network.responseReceived":
                    resp = params.get("response", {})
                    status = int(resp.get("status", 0) or 0)
                    rec = {"url": resp.get("url", ""), "status": status}
                    self.http_responses.append(rec)
                    if status >= 500:
                        self.http_5xx.append(rec)
        except Exception:
            pass

    async def send(self, method: str, params: Optional[Dict[str, Any]] = None, timeout: float = 10.0) -> Dict[str, Any]:
        assert self.ws is not None, "CDP WebSocket is not connected"
        self._msg_id += 1
        cid = self._msg_id
        loop = asyncio.get_running_loop()
        fut = loop.create_future()
        self._pending[cid] = fut
        payload: Dict[str, Any] = {"id": cid, "method": method}
        if params:
            payload["params"] = params
        await self.ws.send(json.dumps(payload))
        return await asyncio.wait_for(fut, timeout=timeout)

    async def navigate(self, url: str, wait_sec: float = 1.2) -> None:
        await self.send("Page.navigate", {"url": url})
        await asyncio.sleep(wait_sec)

    async def eval_js(self, expression: str) -> Any:
        res = await self.send(
            "Runtime.evaluate",
            {"expression": expression, "returnByValue": True, "awaitPromise": True},
        )
        inner = res.get("result", {}).get("result", {})
        if "value" in inner:
            return inner["value"]
        return inner

    async def get_current_url(self) -> str:
        val = await self.eval_js("window.location.href")
        return str(val or "")

    async def get_body_text(self) -> str:
        val = await self.eval_js("document.body ? document.body.innerText : ''")
        return str(val or "")

    async def wait_for_condition(self, js_expr: str, timeout: float = 6.0, interval: float = 0.2) -> Any:
        deadline = time.monotonic() + timeout
        last_val = None
        while time.monotonic() < deadline:
            last_val = await self.eval_js(js_expr)
            if last_val:
                return last_val
            await asyncio.sleep(interval)
        return last_val

    def clear_errors(self) -> None:
        self.console_errors.clear()
        self.page_exceptions.clear()
        self.log_errors.clear()
        self.http_5xx.clear()

    def assert_clean_runtime(self, context_label: str = "") -> None:
        # Filter noisy browser favicon 404s from Log.entryAdded while keeping real JS/API errors strict
        real_log_errors = [e for e in self.log_errors if "favicon.ico" not in e]
        assert not self.page_exceptions, f"[{context_label}] Uncaught JS page exceptions: {self.page_exceptions}"
        assert not self.console_errors, f"[{context_label}] Browser console.error messages: {self.console_errors}"
        assert not real_log_errors, f"[{context_label}] Browser error logs: {real_log_errors}"
        assert not self.http_5xx, f"[{context_label}] HTTP 5xx responses observed: {self.http_5xx}"

    async def close(self) -> None:
        if self._reader_task:
            self._reader_task.cancel()
            try:
                await self._reader_task
            except BaseException:
                pass
            self._reader_task = None
        if self.ws is not None:
            try:
                await self.ws.close()
            except Exception:
                pass
            self.ws = None
        if self.proc is not None:
            try:
                self.proc.terminate()
                self.proc.wait(timeout=4)
            except Exception:
                try:
                    self.proc.kill()
                except Exception:
                    pass
            self.proc = None
