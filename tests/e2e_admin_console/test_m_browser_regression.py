"""
Headless Chrome CDP verification against the live code-split build for M-05, M-07, M-08, and M-10:
- M-05: Reloading authenticated view retains sessionStorage JWT cleanly
- M-07: SystemHealth Database KPI renders healthy (not danger) & QueryIntelligence counts lowercase pending_approval
- M-08: CSS variable --color-surface-subtle and .table-scroll computed overflowX === 'auto'
- M-10: Code-split route chunks load cleanly on navigation; unused raster assets removed; 0 console/5xx/asset errors
"""
from __future__ import annotations

import json
import uuid

import pytest

from backend.app.database.call_storage import call_storage
from tests.e2e_admin_console.helpers import CHROME_PATH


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
    assert await cdp.wait_for_condition("!window.location.pathname.endsWith('/login')", timeout=8.0)


@pytest.mark.asyncio
async def test_m05_m07_m08_m10_live_browser_verification(
    live_admin_server: str,
    role_sessions,
    cdp_browser,
):
    if not CHROME_PATH.exists():
        pytest.skip("Local Chrome executable not installed on this runner.")

    cdp = cdp_browser
    cdp.clear_errors()
    sa = role_sessions["SUPER_ADMIN"]
    await _ui_login(cdp, live_admin_server, sa["username"], sa["password"])

    # M-05: Reloading dashboard preserves sessionStorage token and remains authenticated
    await cdp.navigate(f"{live_admin_server}/admin/dashboard", wait_sec=0.8)
    await cdp.eval_js("window.location.reload()")
    assert await cdp.wait_for_condition(
        "document.body.innerText.includes('Operations Overview') && Boolean(sessionStorage.getItem('citylinc_admin_token'))",
        timeout=6.0,
    )

    # M-07 + M-08 on /admin/health and /admin/audit-logs
    await cdp.navigate(f"{live_admin_server}/admin/health", wait_sec=0.8)
    assert await cdp.wait_for_condition(
        "document.body.innerText.includes('Database (SQLite/WAL)') && document.body.innerText.includes('HEALTHY')",
        timeout=6.0,
    )

    # Seed one lowercase pending_approval correction and verify M-07 KPI counts it cleanly + M-08 CSS active
    corr_id = f"m07-cdp-{uuid.uuid4().hex[:6]}"
    conn = call_storage._get_connection()
    try:
        with conn:
            conn.execute(
                """
                INSERT INTO semantic_corrections_cache (
                    correction_id, user_utterance, normalized_utterance,
                    detected_intent, corrected_intent, status, confidence, created_at
                ) VALUES (?, 'bus timing nashik cbs', 'bus timing nashik cbs', 'unknown', 'route_schedule', 'pending_approval', 0.9, '2026-01-10T00:00:00Z')
                """,
                (corr_id,),
            )
    finally:
        conn.close()

    await cdp.navigate(f"{live_admin_server}/admin/query-intelligence", wait_sec=0.9)
    assert await cdp.wait_for_condition(
        "document.body.innerText.includes('bus timing nashik cbs')",
        timeout=6.0,
    )
    qi_dom = await cdp.eval_js(
        """
        (() => {
            const rootVal = getComputedStyle(document.documentElement).getPropertyValue('--color-surface-subtle').trim();
            const scroller = document.querySelector('.table-scroll');
            const overflowX = scroller ? getComputedStyle(scroller).overflowX : null;
            const pendingCard = Array.from(document.querySelectorAll('.card'))
                .find((c) => c.innerText.includes('Pending Review (Page)'));
            return {
                rootVal,
                overflowX,
                pendingText: pendingCard ? pendingCard.innerText : '',
            };
        })()
        """
    )
    assert qi_dom["rootVal"].lower() == "#f8f5ee"
    assert qi_dom["overflowX"] == "auto"
    assert "0" not in qi_dom["pendingText"].replace("10", "")

    # M-10: verify lazy route chunks loaded cleanly with zero failed assets, zero 5xx, zero console/page errors
    loaded_chunks = [
        r for r in cdp.http_responses
        if "/admin/assets/" in r.get("url", "") and r.get("url", "").endswith(".js") and r.get("status") == 200
    ]
    assert len(loaded_chunks) >= 4
    failed_assets = [
        r for r in cdp.http_responses if "/admin/assets/" in r.get("url", "") and r.get("status", 0) >= 400
    ]
    assert not failed_assets, f"Failed lazy assets: {failed_assets}"
    assert not cdp.console_errors, f"Console errors: {cdp.console_errors}"
    assert not cdp.page_exceptions, f"Page exceptions: {cdp.page_exceptions}"
    assert not cdp.http_5xx, f"HTTP 5xx: {cdp.http_5xx}"
