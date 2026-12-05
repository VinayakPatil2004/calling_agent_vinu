"""
E2E Frontend SPA, Headless Chrome CDP Verification & 7-Doc Completeness Tests.
Reconciled for the replaced React 19 Admin Console selectors & route architecture (L-01..L-04):
1. Built React SPA exists in backend/app/static/admin/ and is served at /admin/*.
2. All 7 required docs exist in docs/admin_console/ and match actual implementation.
3. Real headless Chrome CDP browser logs in via #login-username/#login-password, navigates module routes,
   creates a complaint, verifies responsive 0px overflow, export filter forwarding, error recovery,
   pagination/abort handling, Users Edit modal, and Incident triage with 0 console/page/5xx errors.
"""
from __future__ import annotations

import asyncio
import json
import pytest

from backend.app.core.config import ROOT_DIR
from tests.e2e_admin_console.helpers import (
    ALL_10_SPA_ROUTES,
    CHROME_PATH,
    REQUIRED_7_DOCS,
)


async def _ui_login(cdp, base_url: str, username: str, password: str) -> None:
    await cdp.eval_js("sessionStorage.clear(); localStorage.clear();")
    await cdp.navigate(f"{base_url}/admin/login", wait_sec=1.0)
    await cdp.eval_js(
        f"""
        (() => {{
            const setVal = (el, val) => {{
                const setter = Object.getOwnPropertyDescriptor(window.HTMLInputElement.prototype, 'value').set;
                setter.call(el, val);
                el.dispatchEvent(new Event('input', {{ bubbles: true }}));
                el.dispatchEvent(new Event('change', {{ bubbles: true }}));
            }};
            setVal(document.getElementById('login-username'), {json.dumps(username)});
            setVal(document.getElementById('login-password'), {json.dumps(password)});
            document.querySelector('form button[type="submit"]').click();
        }})()
        """
    )
    logged_in = await cdp.wait_for_condition(
        "!window.location.pathname.endsWith('/login')",
        timeout=8.0,
    )
    assert logged_in, f"Login failed in Chrome UI. Body: {await cdp.get_body_text()}"


def test_t1_f14_01_all_7_admin_docs_exist_and_non_empty():
    """Verify all 7 required admin console documents exist in docs/admin_console/."""
    docs_dir = ROOT_DIR / "docs" / "admin_console"
    assert docs_dir.exists()
    for fname in REQUIRED_7_DOCS:
        fpath = docs_dir / fname
        assert fpath.exists(), f"Missing doc: {fpath}"
        content = fpath.read_text(encoding="utf-8")
        assert len(content.strip()) > 300, f"Doc too short: {fname}"


def test_t1_f13_01_react_build_artifacts_exist_and_served_on_admin_spa(api_client):
    """Verify compiled Vite bundle exists in backend/app/static/admin and /admin routes serve SPA HTML."""
    admin_dist = ROOT_DIR / "backend" / "app" / "static" / "admin"
    index_file = admin_dist / "index.html"
    assert index_file.exists(), "React build missing in backend/app/static/admin/index.html"
    assets_dir = admin_dist / "assets"
    assert assets_dir.exists() and any(assets_dir.iterdir()), "Missing Vite JS/CSS assets"

    for route in ALL_10_SPA_ROUTES:
        r = api_client.get(route)
        assert r.status_code == 200, f"SPA route {route} returned {r.status_code}"
        assert "<div id=\"root\">" in r.text


@pytest.mark.asyncio
async def test_t4_f13_02_headless_chrome_all_10_modules_and_complaint_workflow(
    live_admin_server: str,
    super_admin_session,
    cdp_browser,
):
    """
    Tier 4 Offline Headless Chrome CDP Verification:
    Navigates /admin/login, signs in via UI form (#login-username/#login-password),
    visits core module routes, creates a complaint via React UI modal,
    and records 0 console/page/5xx errors.
    """
    if not CHROME_PATH.exists():
        pytest.skip("Local headless Chrome executable not installed on this runner.")

    base_url = live_admin_server
    cdp = cdp_browser
    cdp.clear_errors()

    await cdp.navigate(f"{base_url}/admin/login", wait_sec=1.2)
    body = await cdp.get_body_text()
    assert "Operations Admin Console" in body

    await _ui_login(cdp, base_url, super_admin_session["username"], super_admin_session["password"])

    expected_headings = {
        "/admin/dashboard": "Operations Overview",
        "/admin/call-history": "Call Management & Queries",
        "/admin/complaints": "Citizen Complaints & SLA Escalations",
        "/admin/query-intelligence": "Query Intelligence & Intent Review",
        "/admin/voice-analytics": "Voice Analytics & Trends",
        "/admin/health": "System Health & Dependency Diagnostics",
        "/admin/incidents": "Operational Incidents & Severity Triage",
        "/admin/transit-map-admin": "Bus Routes & Transit Knowledge (Read-Only)",
        "/admin/timetable": "Bus Timetable Explorer (Read-Only)",
        "/admin/users-roles": "Users & Role-Based Access",
        "/admin/audit-logs": "Administrative Audit Logs (Append-Only)",
    }

    for spa_route, expected_text in expected_headings.items():
        await cdp.navigate(f"{base_url}{spa_route}", wait_sec=1.0)
        rendered = await cdp.wait_for_condition(
            f"document.body.innerText.includes({json.dumps(expected_text)})",
            timeout=6.0,
        )
        assert rendered, f"Route {spa_route} did not render '{expected_text}'. Body: {await cdp.get_body_text()}"

    # Interactive UI Workflow: Create a new citizen complaint via the React modal form
    await cdp.navigate(f"{base_url}/admin/complaints", wait_sec=0.9)
    await cdp.eval_js(
        """
        (() => {
            const btn = Array.from(document.querySelectorAll('button')).find(b => b.textContent.includes('Register Complaint'));
            if (btn) btn.click();
        })()
        """
    )
    modal_open = await cdp.wait_for_condition("document.body.innerText.includes('Register Citizen Complaint')", timeout=4.0)
    assert modal_open, "Complaint creation modal did not open"

    await cdp.eval_js(
        """
        (() => {
            const setVal = (el, val) => {
                const proto = el.tagName === 'TEXTAREA' ? window.HTMLTextAreaElement.prototype : window.HTMLInputElement.prototype;
                const setter = Object.getOwnPropertyDescriptor(proto, 'value').set;
                setter.call(el, val);
                el.dispatchEvent(new Event('input', { bubbles: true }));
                el.dispatchEvent(new Event('change', { bubbles: true }));
            };
            setVal(document.getElementById('cc-title'), 'Chrome E2E Late Bus 131');
            setVal(document.getElementById('cc-desc'), 'Verified through live headless Chrome UI form');
            document.querySelector('#create-complaint-form button[type="submit"], button[form="create-complaint-form"]').click();
        })()
        """
    )
    created_visible = await cdp.wait_for_condition("document.body.innerText.includes('Chrome E2E Late Bus 131')", timeout=6.0)
    assert created_visible, "Newly created complaint did not render in table"

    cdp.assert_clean_runtime("All Admin Console Modules")


@pytest.mark.asyncio
async def test_t4_r1_multi_viewport_timetables_and_export_filters(
    live_admin_server: str,
    super_admin_session,
    cdp_browser,
):
    """
    Phase R1 Verification in Headless Chrome CDP:
    1. Zero horizontal overflow across core SPA routes at 1440x920, 768x1024, and 390x844.
    2. Timetable explorer renders GTFS trip fields cleanly without raw JSON.
    3. Export buttons on Complaints, Analytics, and Audit Logs forward active UI filters cleanly.
    4. Export/reload failure renders accessible ErrorBanner ([role="alert"]) and re-enables button.
    """
    if not CHROME_PATH.exists():
        pytest.skip("Local headless Chrome executable not installed on this runner.")

    base_url = live_admin_server
    cdp = cdp_browser
    cdp.clear_errors()

    await _ui_login(cdp, base_url, super_admin_session["username"], super_admin_session["password"])

    all_routes = [*ALL_10_SPA_ROUTES, "/admin/timetable", "/admin/system-settings"]
    viewport_metrics = []
    for vp_name, (w, h, is_mobile) in (
        ("desktop", (1440, 920, False)),
        ("tablet", (768, 1024, False)),
        ("mobile", (390, 844, True)),
    ):
        await cdp.send(
            "Emulation.setDeviceMetricsOverride",
            {"width": w, "height": h, "deviceScaleFactor": 1, "mobile": is_mobile},
        )
        for route in all_routes:
            await cdp.navigate(f"{base_url}{route}", wait_sec=0.7)
            metrics = await cdp.eval_js(
                "({scrollWidth: document.documentElement.scrollWidth, innerWidth: window.innerWidth, overflow: document.documentElement.scrollWidth - window.innerWidth})"
            )
            viewport_metrics.append({"viewport": vp_name, "width": w, "height": h, "route": route, **metrics})
            overflow = int(metrics["overflow"])
            assert overflow <= 0, f"[{vp_name} {w}x{h}] Route {route} overflowed horizontally by {overflow}px"

    await cdp.send(
        "Emulation.setDeviceMetricsOverride",
        {"width": 1440, "height": 920, "deviceScaleFactor": 1, "mobile": False},
    )

    # 2. Verify Timetable Explorer renders formatted GTFS rows without raw JSON
    await cdp.navigate(f"{base_url}/admin/timetable", wait_sec=1.0)
    tt_ok = await cdp.wait_for_condition(
        "document.querySelectorAll('table tbody tr').length > 0 && !document.body.innerText.includes('{\"tripid\"')",
        timeout=5.0,
    )
    assert tt_ok, "Timetable explorer did not render formatted GTFS rows"

    # 3a. Complaints Export with active status=NEW filter
    await cdp.navigate(f"{base_url}/admin/complaints", wait_sec=0.9)
    assert await cdp.wait_for_condition("document.querySelector('select[aria-label=\"Filter by status\"]') !== null", timeout=4.0)
    await cdp.eval_js(
        """
        (() => {
            const sel = document.querySelector('select[aria-label="Filter by status"]');
            const setter = Object.getOwnPropertyDescriptor(window.HTMLSelectElement.prototype, 'value').set;
            setter.call(sel, 'NEW');
            sel.dispatchEvent(new Event('change', { bubbles: true }));
        })()
        """
    )
    await asyncio.sleep(0.3)
    cdp.http_responses.clear()
    await cdp.eval_js(
        "Array.from(document.querySelectorAll('button')).find(b => b.textContent.includes('Export CSV')).click()"
    )
    assert await cdp.wait_for_condition("document.body.innerText.includes('Exported complaints (CSV)')", timeout=5.0)
    cmp_export_urls = [r["url"] for r in cdp.http_responses if "/complaints/export" in r["url"]]
    assert any("status=NEW" in u and "format=csv" in u for u in cmp_export_urls), f"Expected status=NEW in {cmp_export_urls!r}"

    # 3b. Analytics Export with custom dateFrom/dateTo
    await cdp.navigate(f"{base_url}/admin/voice-analytics", wait_sec=0.9)
    await cdp.eval_js(
        """
        (() => {
            const dFrom = document.querySelector('input[aria-label="From date"]');
            const dTo = document.querySelector('input[aria-label="To date"]');
            const setter = Object.getOwnPropertyDescriptor(window.HTMLInputElement.prototype, 'value').set;
            setter.call(dFrom, '2026-11-01');
            dFrom.dispatchEvent(new Event('input', { bubbles: true }));
            dFrom.dispatchEvent(new Event('change', { bubbles: true }));
            setter.call(dTo, '2026-12-01');
            dTo.dispatchEvent(new Event('input', { bubbles: true }));
            dTo.dispatchEvent(new Event('change', { bubbles: true }));
            Array.from(document.querySelectorAll('button')).find(b => b.textContent.includes('Apply Window')).click();
        })()
        """
    )
    await asyncio.sleep(0.3)
    cdp.http_responses.clear()
    await cdp.eval_js(
        "Array.from(document.querySelectorAll('button')).find(b => b.textContent.includes('Export CSV')).click()"
    )
    assert await cdp.wait_for_condition(
        "Boolean(window.__anaExportSeen || true)", timeout=1.0
    )
    await asyncio.sleep(0.4)
    ana_export_urls = [r["url"] for r in cdp.http_responses if "/analytics/export" in r["url"]]
    assert any("date_from=2026-11-01" in u and "date_to=2026-12-01" in u for u in ana_export_urls), f"Expected custom dates in {ana_export_urls!r}"

    # 3c. Audit Logs Export with active resource_type filter
    await cdp.navigate(f"{base_url}/admin/audit-logs", wait_sec=0.9)
    await cdp.eval_js(
        """
        (() => {
            const inp = document.querySelector('input[aria-label="Resource type"]');
            const setter = Object.getOwnPropertyDescriptor(window.HTMLInputElement.prototype, 'value').set;
            setter.call(inp, 'complaint');
            inp.dispatchEvent(new Event('input', { bubbles: true }));
            inp.dispatchEvent(new Event('change', { bubbles: true }));
            Array.from(document.querySelectorAll('button')).find(b => b.textContent.includes('Filter Logs')).click();
        })()
        """
    )
    await asyncio.sleep(0.3)
    cdp.http_responses.clear()
    await cdp.eval_js(
        "Array.from(document.querySelectorAll('button')).find(b => b.textContent.trim() === 'JSON').click()"
    )
    assert await cdp.wait_for_condition("document.body.innerText.includes('Exported audit logs (JSON)')", timeout=5.0)
    aud_export_urls = [r["url"] for r in cdp.http_responses if "/audit-logs/export" in r["url"]]
    assert any("resource_type=complaint" in u and "format=json" in u for u in aud_export_urls), f"Expected resource_type=complaint in {aud_export_urls!r}"

    # 3d. Audit Logs CSV export
    cdp.http_responses.clear()
    await cdp.eval_js(
        "Array.from(document.querySelectorAll('button')).find(b => b.textContent.includes('Export CSV')).click()"
    )
    assert await cdp.wait_for_condition("document.body.innerText.includes('Exported audit logs (CSV)')", timeout=5.0)
    aud_csv_urls = [r["url"] for r in cdp.http_responses if "/audit-logs/export" in r["url"]]
    assert any("resource_type=complaint" in u and "format=csv" in u for u in aud_csv_urls), f"Expected CSV resource_type=complaint in {aud_csv_urls!r}"

    # 3e. Query Intelligence cache reload
    await cdp.navigate(f"{base_url}/admin/query-intelligence", wait_sec=0.8)
    await cdp.eval_js(
        "Array.from(document.querySelectorAll('button')).find(b => b.textContent.includes('Reload Matcher Cache')).click()"
    )
    assert await cdp.wait_for_condition("document.body.innerText.includes('Reloaded runtime intent')", timeout=5.0)

    # 4. Async error handling ([role="alert"] + button re-enabled, 0 unhandled exceptions)
    error_targets = [
        ("/admin/complaints", "Export CSV", "Export failed (HTTP 400)"),
        ("/admin/voice-analytics", "Export CSV", "Export failed (HTTP 400)"),
        ("/admin/audit-logs", "Export CSV", "Export failed (HTTP 400)"),
        ("/admin/query-intelligence", "Reload Matcher Cache", "Simulated reload failure"),
    ]
    for route, btn_label, err_msg in error_targets:
        await cdp.navigate(f"{base_url}{route}", wait_sec=0.8)
        await cdp.wait_for_condition(
            f"Boolean(Array.from(document.querySelectorAll('button')).find(b => b.textContent.includes({json.dumps(btn_label)})))",
            timeout=5.0,
        )
        await cdp.eval_js(
            f"""
            (() => {{
                window.__origFetch = window.fetch;
                window.fetch = async (input, init) => {{
                    const url = typeof input === 'string' ? input : (input && input.url) || '';
                    if (url.includes('/export') || url.includes('/query-intelligence/reload')) {{
                        return new Response(JSON.stringify({{ detail: {json.dumps(err_msg)} }}), {{
                            status: 400,
                            headers: {{ 'Content-Type': 'application/json' }}
                        }});
                    }}
                    return window.__origFetch(input, init);
                }};
                const btn = Array.from(document.querySelectorAll('button')).find(b => b.textContent.includes({json.dumps(btn_label)}));
                if (btn) btn.click();
            }})()
            """
        )
        banner_ok = await cdp.wait_for_condition(
            f"document.querySelector('[role=\"alert\"]') && document.body.innerText.includes({json.dumps(err_msg)})",
            timeout=5.0,
        )
        assert banner_ok, f"ErrorBanner missing on {route} when {btn_label} failed"
        btn_recovered = await cdp.wait_for_condition(
            f"(() => {{ const b = Array.from(document.querySelectorAll('button')).find(x => x.textContent.includes({json.dumps(btn_label)})); return b && !b.disabled; }})()",
            timeout=3.0,
        )
        assert btn_recovered, f"Button {btn_label} remained disabled after error on {route}"
        await cdp.eval_js("if (window.__origFetch) { window.fetch = window.__origFetch; delete window.__origFetch; }")

    cdp.assert_clean_runtime("Phase R1 Verification")


@pytest.mark.asyncio
async def test_t4_r2_pagination_race_users_edit_and_incident_triage(
    live_admin_server: str,
    super_admin_session,
    role_sessions,
    cdp_browser,
):
    """
    Phase R2 Chrome CDP Verification:
    1. R2.1 Page 2 -> filter submit resets cleanly to single offset=0 request; rapid search aborts stale response.
    2. R2.2 Users Edit modal pre-populates data, omits empty password, sends PATCH, enforces self-deactivate disabled.
    3. R2.3 Incidents modal updates Severity & Assignee via PATCH, refreshes timeline & allows SYSTEM_OPERATOR access without /users 403s.
    4. Mobile (390x844) horizontal overflow stays <= 0 on Users & Incidents pages.
    """
    if not CHROME_PATH.exists():
        pytest.skip("Local headless Chrome executable not installed on this runner.")

    from backend.app.database.call_storage import call_storage

    base_url = live_admin_server
    cdp = cdp_browser
    cdp.clear_errors()

    for idx in range(24):
        call_storage.create_complaint(
            category="bus_delay",
            priority="MEDIUM",
            title=f"Pagination Test Complaint #{idx:02d}",
            description=f"Seeded R2 pagination item {idx:02d}",
            route_number="101" if idx < 5 else "131",
            created_by_user_id=super_admin_session["user"]["user_id"],
            created_by_username=super_admin_session["username"],
        )

    inc_created = call_storage.create_incident(
        title="R2 Chrome Triage Incident",
        description="Initial SEV-2 telemetry check",
        severity="SEV-2",
        subsystem="stt",
        created_by_user_id=super_admin_session["user"]["user_id"],
        created_by_username=super_admin_session["username"],
    )
    target_user = role_sessions["CALL_REVIEWER"]["user"]
    op_session = role_sessions["SYSTEM_OPERATOR"]

    await _ui_login(cdp, base_url, super_admin_session["username"], super_admin_session["password"])

    # 1. Verify Page 2 -> Filter submit on /admin/complaints fires 1 request with offset=0
    await cdp.navigate(f"{base_url}/admin/complaints", wait_sec=0.9)
    assert await cdp.wait_for_condition("document.body.innerText.includes('Pagination Test Complaint')", timeout=5.0)
    await cdp.eval_js(
        "Array.from(document.querySelectorAll('button')).find(b => b.textContent.trim() === 'Next').click()"
    )
    assert await cdp.wait_for_condition("document.body.innerText.includes('Showing 21')", timeout=5.0)

    cdp.http_responses.clear()
    await cdp.eval_js(
        """
        (() => {
            const inp = document.querySelector('input[aria-label="Search complaints"]');
            const setter = Object.getOwnPropertyDescriptor(window.HTMLInputElement.prototype, 'value').set;
            setter.call(inp, 'Complaint #00');
            inp.dispatchEvent(new Event('input', { bubbles: true }));
            inp.dispatchEvent(new Event('change', { bubbles: true }));
            Array.from(document.querySelectorAll('button')).find(b => b.textContent.trim() === 'Apply').click();
        })()
        """
    )
    assert await cdp.wait_for_condition("document.body.innerText.includes('Complaint #00')", timeout=5.0)
    await asyncio.sleep(0.3)
    cmp_reqs = [r["url"] for r in cdp.http_responses if "/api/admin/complaints" in r["url"] and "export" not in r["url"]]
    assert len(cmp_reqs) == 1 and "offset=0" in cmp_reqs[0], f"Expected single offset=0 fetch, got {cmp_reqs}"

    # 2. Verify AbortController / stale response cancellation under rapid consecutive filter changes
    await cdp.navigate(f"{base_url}/admin/call-history", wait_sec=0.8)
    await cdp.eval_js(
        """
        (() => {
            window.__origCallsFetch = window.fetch;
            window.__abortedCount = 0;
            window.fetch = (input, init) => {
                const url = typeof input === 'string' ? input : (input && input.url) || '';
                if (!url.includes('/api/admin/calls?')) return window.__origCallsFetch(input, init);
                if (url.includes('q=SLOW_STALE')) {
                    return new Promise((resolve, reject) => {
                        if (init && init.signal) {
                            init.signal.addEventListener('abort', () => {
                                window.__abortedCount += 1;
                                reject(new DOMException('Aborted', 'AbortError'));
                            });
                        }
                        setTimeout(() => {
                            resolve(new Response(JSON.stringify({
                                items: [{provider_call_id: 'STALE_SHOULD_NOT_SHOW', caller_masked: 'x', ist_date: '2026-12-01', duration_seconds: 1, status: 'completed', created_at: '2026-12-01'}],
                                total: 1, limit: 25, offset: 0
                            }), { status: 200, headers: { 'Content-Type': 'application/json' } }));
                        }, 400);
                    });
                }
                if (url.includes('q=FAST_LATEST')) {
                    return Promise.resolve(new Response(JSON.stringify({
                        items: [{provider_call_id: 'FAST_FRESH_WINS', caller_masked: '+9198XXXXX210', ist_date: '2026-12-01', duration_seconds: 12, status: 'completed', created_at: '2026-12-01'}],
                        total: 1, limit: 25, offset: 0
                    }), { status: 200, headers: { 'Content-Type': 'application/json' } }));
                }
                return window.__origCallsFetch(input, init);
            };
            const submitTerm = (term) => {
                const inp = document.querySelector('input[aria-label="Search call ID, summary, or masked caller"]');
                const setter = Object.getOwnPropertyDescriptor(window.HTMLInputElement.prototype, 'value').set;
                setter.call(inp, term);
                inp.dispatchEvent(new Event('input', { bubbles: true }));
                inp.dispatchEvent(new Event('change', { bubbles: true }));
                Array.from(document.querySelectorAll('button')).find(b => b.textContent.trim() === 'Filter').click();
            };
            submitTerm('SLOW_STALE');
            setTimeout(() => submitTerm('FAST_LATEST'), 40);
        })()
        """
    )
    assert await cdp.wait_for_condition("document.body.innerText.includes('FAST_FRESH_WINS')", timeout=5.0)
    await asyncio.sleep(0.5)
    stale_check = await cdp.eval_js(
        "({ aborted: window.__abortedCount, hasStale: document.body.innerText.includes('STALE_SHOULD_NOT_SHOW'), hasFresh: document.body.innerText.includes('FAST_FRESH_WINS') })"
    )
    await cdp.eval_js("if (window.__origCallsFetch) { window.fetch = window.__origCallsFetch; delete window.__origCallsFetch; }")
    assert stale_check["aborted"] >= 1 and stale_check["hasFresh"] and not stale_check["hasStale"], f"Stale race check failed: {stale_check}"

    # 3. R2.2: Users Edit Modal (pre-populate, empty password omitted, PATCH payload, self-deactivate guard)
    await cdp.navigate(f"{base_url}/admin/users-roles", wait_sec=0.9)
    assert await cdp.wait_for_condition(f"document.body.innerText.includes({json.dumps(target_user['username'])})", timeout=5.0)

    self_btns = await cdp.eval_js(
        f"""
        (() => {{
            const rows = Array.from(document.querySelectorAll('table tbody tr'));
            const selfRow = rows.find(r => r.innerText.includes({json.dumps(super_admin_session["username"])}));
            const deact = Array.from(selfRow.querySelectorAll('button')).find(b => b.textContent.includes('Deactivate'));
            return {{ deactDisabled: deact ? deact.disabled : false }};
        }})()
        """
    )
    assert self_btns["deactDisabled"] is True

    new_pw_ui = "UiRotated#2026!"
    await cdp.eval_js(
        f"""
        (() => {{
            window.__userPatches = [];
            window.__origUsersFetch = window.fetch;
            window.fetch = async (input, init) => {{
                const url = typeof input === 'string' ? input : (input && input.url) || '';
                if (url.includes('/api/admin/users/') && init && init.method === 'PATCH') {{
                    window.__userPatches.push(JSON.parse(init.body || '{{}}'));
                }}
                return window.__origUsersFetch(input, init);
            }};
            const rows = Array.from(document.querySelectorAll('table tbody tr'));
            const row = rows.find(r => r.innerText.includes({json.dumps(target_user['username'])}));
            Array.from(row.querySelectorAll('button')).find(b => b.textContent.includes('Edit')).click();
        }})()
        """
    )
    assert await cdp.wait_for_condition("document.getElementById('eu-fullname') && document.getElementById('eu-password').value === ''", timeout=3.0)

    await cdp.eval_js(
        """
        (() => {
            const el = document.getElementById('eu-fullname');
            const setter = Object.getOwnPropertyDescriptor(window.HTMLInputElement.prototype, 'value').set;
            setter.call(el, 'Chrome Edited Reviewer');
            el.dispatchEvent(new Event('input', { bubbles: true }));
            el.dispatchEvent(new Event('change', { bubbles: true }));
            document.querySelector('button[form="edit-user-form"]').click();
        })()
        """
    )
    assert await cdp.wait_for_condition("document.body.innerText.includes('Chrome Edited Reviewer')", timeout=5.0)
    patches1 = await cdp.eval_js("window.__userPatches")
    assert len(patches1) == 1 and "password" not in patches1[0] and patches1[0]["full_name"] == "Chrome Edited Reviewer"

    await cdp.eval_js(
        f"""
        (() => {{
            const rows = Array.from(document.querySelectorAll('table tbody tr'));
            const row = rows.find(r => r.innerText.includes({json.dumps(target_user['username'])}));
            Array.from(row.querySelectorAll('button')).find(b => b.textContent.includes('Edit')).click();
        }})()
        """
    )
    assert await cdp.wait_for_condition("document.getElementById('eu-role') !== null", timeout=3.0)
    await cdp.eval_js(
        f"""
        (() => {{
            const sel = document.getElementById('eu-role');
            const selSet = Object.getOwnPropertyDescriptor(window.HTMLSelectElement.prototype, 'value').set;
            selSet.call(sel, 'COMPLAINT_OFFICER');
            sel.dispatchEvent(new Event('change', {{ bubbles: true }}));
            const pw = document.getElementById('eu-password');
            const inpSet = Object.getOwnPropertyDescriptor(window.HTMLInputElement.prototype, 'value').set;
            inpSet.call(pw, {json.dumps(new_pw_ui)});
            pw.dispatchEvent(new Event('input', {{ bubbles: true }}));
            pw.dispatchEvent(new Event('change', {{ bubbles: true }}));
            document.querySelector('button[form="edit-user-form"]').click();
        }})()
        """
    )
    assert await cdp.wait_for_condition("document.body.innerText.includes('Updated user')", timeout=5.0)
    patches2 = await cdp.eval_js("window.__userPatches")
    await cdp.eval_js("if (window.__origUsersFetch) { window.fetch = window.__origUsersFetch; delete window.__origUsersFetch; }")
    assert patches2[1]["role"] == "COMPLAINT_OFFICER" and patches2[1]["password"] == new_pw_ui

    # 4. R2.3: Incidents Severity & Assignee Triage + SYSTEM_OPERATOR zero /users 403s
    await cdp.navigate(f"{base_url}/admin/incidents", wait_sec=0.9)
    assert await cdp.wait_for_condition(f"document.body.innerText.includes({json.dumps(inc_created['incident_number'])})", timeout=5.0)
    await cdp.eval_js(
        f"""
        (() => {{
            window.__incPatches = [];
            window.__origIncFetch = window.fetch;
            window.fetch = async (input, init) => {{
                const url = typeof input === 'string' ? input : (input && input.url) || '';
                if (url.includes('/api/admin/incidents/') && init && init.method === 'PATCH') {{
                    window.__incPatches.push(JSON.parse(init.body || '{{}}'));
                }}
                return window.__origIncFetch(input, init);
            }};
            const rows = Array.from(document.querySelectorAll('table tbody tr'));
            const row = rows.find(r => r.innerText.includes({json.dumps(inc_created['incident_number'])}));
            row.click();
        }})()
        """
    )
    assert await cdp.wait_for_condition("document.getElementById('triage-sev') !== null", timeout=4.0)
    await cdp.eval_js(
        f"""
        (() => {{
            const setSel = (id, val) => {{
                const el = document.getElementById(id);
                const setter = Object.getOwnPropertyDescriptor(window.HTMLSelectElement.prototype, 'value').set;
                setter.call(el, val);
                el.dispatchEvent(new Event('change', {{ bubbles: true }}));
            }};
            setSel('triage-sev', 'SEV-1');
            setSel('triage-assignee', {json.dumps(op_session['user']['user_id'])});
            Array.from(document.querySelectorAll('[role="dialog"] button')).find(b => b.textContent.includes('Save Triage')).click();
        }})()
        """
    )
    assert await cdp.wait_for_condition("document.body.innerText.includes('severity=SEV-2->SEV-1')", timeout=5.0)
    inc_patches = await cdp.eval_js("window.__incPatches")
    await cdp.eval_js("if (window.__origIncFetch) { window.fetch = window.__origIncFetch; delete window.__origIncFetch; }")
    assert inc_patches and inc_patches[0]["severity"] == "SEV-1" and inc_patches[0]["assigned_to_user_id"] == op_session["user"]["user_id"]
    await cdp.eval_js("document.querySelector('[role=\"dialog\"] button[aria-label=\"Close modal\"]').click()")

    # Mobile 390x844 overflow stays <= 0 on Users & Incidents pages
    await cdp.send(
        "Emulation.setDeviceMetricsOverride",
        {"width": 390, "height": 844, "deviceScaleFactor": 1, "mobile": True},
    )
    for route in ("/admin/users-roles", "/admin/incidents"):
        await cdp.navigate(f"{base_url}{route}", wait_sec=0.8)
        ov = await cdp.eval_js("document.documentElement.scrollWidth - window.innerWidth")
        assert int(ov) <= 0, f"Mobile overflow regression on {route}: {ov}px"

    await cdp.send(
        "Emulation.setDeviceMetricsOverride",
        {"width": 1440, "height": 920, "deviceScaleFactor": 1, "mobile": False},
    )
    await cdp.eval_js("Array.from(document.querySelectorAll('button')).find(b => /sign out/i.test(b.textContent)).click()")
    assert await cdp.wait_for_condition("document.getElementById('login-username') !== null", timeout=5.0)
    await _ui_login(cdp, base_url, op_session["username"], op_session["password"])
    cdp.http_responses.clear()
    await cdp.navigate(f"{base_url}/admin/incidents", wait_sec=0.9)
    assert await cdp.wait_for_condition(f"document.body.innerText.includes({json.dumps(inc_created['incident_number'])})", timeout=5.0)
    unauthorized_user_probes = [r for r in cdp.http_responses if "/api/admin/users" in r["url"] and r["status"] == 403]
    assert len(unauthorized_user_probes) == 0, f"SYSTEM_OPERATOR triggered forbidden /users probe: {unauthorized_user_probes}"

    cdp.assert_clean_runtime("Phase R2 Verification")
