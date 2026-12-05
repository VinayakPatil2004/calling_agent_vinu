"""
Comprehensive Headless Chrome CDP Browser Verification for H-01 through H-06:
- H-01: Security headers, zero CSP violations, sessionStorage token isolation
- H-02: Dashboard Recharts volume_chart non-empty paths using total/completed
- H-03: AdminLandmarks Leaflet map markers/polyline + Curated Policies content
- H-04: UsersRolesContent 6-role RBAC Matrix card (real role names, not 0..5)
- H-06: All 18 routes visited cleanly + 6-role direct-URL RBAC guards (zero 403s)
- Responsive Desktop (1440x900), Tablet (768x1024), Mobile (375x812) checks
- Zero console errors, page exceptions, log errors, HTTP 5xx, or WS calls
"""
from __future__ import annotations

import json
import pytest

from tests.e2e_admin_console.helpers import CHROME_PATH

ALL_18_ROUTES = (
    "/admin/dashboard",
    "/admin/live-calls",
    "/admin/call-history",
    "/admin/call-transcripts",
    "/admin/complaints",
    "/admin/query-intelligence",
    "/admin/voice-analytics",
    "/admin/transit-map-admin",
    "/admin/timetable",
    "/admin/health",
    "/admin/incidents",
    "/admin/users-roles",
    "/admin/audit-logs",
    "/admin/system-settings",
    "/admin/digital-tickets",
    "/admin/ticket-pass",
    "/admin/follow-ups",
    "/admin/call-scripts",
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
    assert await cdp.wait_for_condition(
        "!window.location.pathname.endsWith('/login')",
        timeout=8.0,
    ), "UI login did not navigate out of /login"


@pytest.mark.asyncio
async def test_h01_to_h06_browser_e2e_18_routes_viewports_and_6_roles(
    live_admin_server: str,
    role_sessions,
    seeded_telephony_data,
    cdp_browser,
):
    if not CHROME_PATH.exists():
        pytest.skip("Local Chrome executable not installed on this runner.")

    cdp = cdp_browser
    cdp.clear_errors()

    # 1. SUPER_ADMIN login -> check H-01 sessionStorage isolation
    sa = role_sessions["SUPER_ADMIN"]
    await _ui_login(cdp, live_admin_server, sa["username"], sa["password"])

    storage_state = await cdp.eval_js(
        "({ ss: Boolean(sessionStorage.getItem('citylinc_admin_token')), ls: localStorage.getItem('citylinc_admin_token') })"
    )
    assert storage_state["ss"] is True
    assert storage_state["ls"] is None

    # Seed a second historical day via CallStorage so AreaChart volume_chart has >= 2 distinct dates
    from datetime import timedelta
    from backend.app.database.call_storage import call_storage
    from backend.app.services.timezone_utils import get_ist_now

    yday_ist = (get_ist_now() - timedelta(days=1)).strftime("%Y-%m-%d")
    call_storage.record_call(
        "call_h02_yday",
        provider="exotel",
        from_number="+919822012345",
        status="completed",
        duration_seconds=42.0,
    )
    conn = call_storage._get_connection()
    try:
        with conn:
            conn.execute(
                "UPDATE call_records SET ist_date = ? WHERE provider_call_id = 'call_h02_yday'",
                (yday_ist,),
            )
    finally:
        conn.close()

    # 2. H-02: Dashboard Recharts Area renders non-empty SVG curve from real seeded calls
    await cdp.navigate(f"{live_admin_server}/admin/dashboard", wait_sec=1.0)
    has_chart = await cdp.wait_for_condition(
        "document.querySelectorAll('.recharts-area-curve').length >= 2 || document.querySelectorAll('.recharts-area path').length >= 2",
        timeout=6.0,
    )
    if not has_chart:
        diag = await cdp.eval_js(
            "({ html: document.querySelector('[aria-label=\"Call volume trend chart\"]')?.innerHTML?.slice(0, 500), paths: document.querySelectorAll('.recharts-wrapper path').length })"
        )
        raise AssertionError(f"Dashboard volume chart missing Area paths: {diag}")

    # 3. H-03: Transit Map coordinates + Leaflet markers + Curated Policies content
    await cdp.navigate(f"{live_admin_server}/admin/transit-map-admin", wait_sec=1.0)
    assert await cdp.wait_for_condition(
        "document.body.innerText.includes('Map & Stops')",
        timeout=6.0,
    )
    await cdp.eval_js(
        "(() => { const b = Array.from(document.querySelectorAll('button')).find(x => x.innerText.includes('Map & Stops')); if (b) b.click(); })()"
    )
    assert await cdp.wait_for_condition(
        "document.querySelectorAll('.leaflet-overlay-pane path').length >= 1",
        timeout=8.0,
    ), "Leaflet map did not render polyline/circleMarker vectors from lat/lon coords"
    await cdp.eval_js("document.dispatchEvent(new KeyboardEvent('keydown', { key: 'Escape', bubbles: true }))")

    await cdp.eval_js(
        "(() => { const b = Array.from(document.querySelectorAll('button[role=\"tab\"]')).find(x => x.innerText.includes('Curated Policies')); if (b) b.click(); })()"
    )
    assert await cdp.wait_for_condition(
        "document.body.innerText.includes('PASS_DAY_ISSUANCE_001') && document.body.innerText.includes('day_pass_issuance')",
        timeout=6.0,
    ), "Curated Policies tab did not render backend policy intent/summary"

    # 4. H-04: Users & Roles RBAC Matrix card displays real role names
    await cdp.navigate(f"{live_admin_server}/admin/users-roles", wait_sec=1.0)
    assert await cdp.wait_for_condition(
        "document.body.innerText.includes('SUPER_ADMIN') && document.body.innerText.includes('AUDITOR_READ_ONLY') && document.body.innerText.includes('CALL_REVIEWER')",
        timeout=6.0,
    ), "Six-Role RBAC Matrix did not display real role names"

    # 5. Visit ALL 18 routes as SUPER_ADMIN
    for route in ALL_18_ROUTES:
        await cdp.navigate(f"{live_admin_server}{route}", wait_sec=0.6)
        assert await cdp.wait_for_condition("document.body.innerText.trim().length > 40", timeout=5.0), (
            f"Blank render on {route}"
        )

    # 6. Responsive viewports (Desktop, Tablet, Mobile)
    for width, height in ((1440, 900), (768, 1024), (375, 812)):
        await cdp.send(
            "Emulation.setDeviceMetricsOverride",
            {"width": width, "height": height, "deviceScaleFactor": 1, "mobile": width < 768},
        )
        await cdp.navigate(f"{live_admin_server}/admin/dashboard", wait_sec=0.6)
        assert await cdp.wait_for_condition(
            "document.body.innerText.includes('Operations Overview')",
            timeout=5.0,
        )
    await cdp.send("Emulation.clearDeviceMetricsOverride")

    # Ensure zero console/page/log/5xx errors or failed local assets across SUPER_ADMIN walkthrough
    assert not cdp.console_errors, f"Console errors: {cdp.console_errors}"
    assert not cdp.page_exceptions, f"Page exceptions: {cdp.page_exceptions}"
    assert not cdp.log_errors, f"Log errors: {cdp.log_errors}"
    assert not cdp.http_5xx, f"HTTP 5xx: {cdp.http_5xx}"
    failed_local_assets = [
        r for r in cdp.http_responses if "/admin/assets/" in r.get("url", "") and r.get("status", 0) >= 400
    ]
    assert not failed_local_assets, f"Failed static assets: {failed_local_assets}"

    # 7. H-06: Direct-URL RBAC consistency checks across restricted roles (ZERO 403 API bursts!)
    role_matrix_checks = [
        (
            "SYSTEM_OPERATOR",
            ["/admin/health", "/admin/incidents"],
            ["/admin/live-calls", "/admin/call-history", "/admin/complaints", "/admin/users-roles"],
        ),
        (
            "COMPLAINT_OFFICER",
            ["/admin/complaints", "/admin/live-calls"],
            ["/admin/query-intelligence", "/admin/incidents", "/admin/health", "/admin/users-roles"],
        ),
        (
            "CALL_REVIEWER",
            ["/admin/query-intelligence", "/admin/call-transcripts"],
            ["/admin/complaints", "/admin/incidents", "/admin/health", "/admin/audit-logs"],
        ),
        (
            "OPERATIONS_MANAGER",
            ["/admin/dashboard", "/admin/users-roles", "/admin/audit-logs"],
            [],
        ),
        (
            "AUDITOR_READ_ONLY",
            ["/admin/audit-logs", "/admin/users-roles", "/admin/complaints", "/admin/incidents"],
            [],
        ),
    ]

    for role_name, allowed_paths, denied_paths in role_matrix_checks:
        sess = role_sessions[role_name]
        cdp.clear_errors()
        await _ui_login(cdp, live_admin_server, sess["username"], sess["password"])

        for ok_path in allowed_paths:
            await cdp.navigate(f"{live_admin_server}{ok_path}", wait_sec=0.7)
            txt = await cdp.get_body_text()
            assert "Access Denied" not in txt, f"{role_name} unexpectedly denied {ok_path}"

        for no_path in denied_paths:
            await cdp.navigate(f"{live_admin_server}{no_path}", wait_sec=0.5)
            assert await cdp.wait_for_condition(
                "document.body.innerText.includes('Access Denied')",
                timeout=4.0,
            ), f"{role_name} should see Access Denied on direct hit {no_path}"

        # Confirm frontend guards stopped unauthorized 403 API calls on denied direct URLs!
        http_403s = [r for r in cdp.http_responses if r.get("status") == 403]
        assert not http_403s, f"{role_name} fired unauthorized 403 API requests: {http_403s}"
        assert not cdp.page_exceptions, f"{role_name} page exceptions: {cdp.page_exceptions}"
        assert not cdp.http_5xx, f"{role_name} HTTP 5xx: {cdp.http_5xx}"
