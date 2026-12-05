"""
Real Headless Chrome CDP E2E verification for C-02:
Complaints & Incidents detail modal unwrapping, timeline/history rendering,
and workflow stage advancement in the compiled Admin Console React SPA.
"""
from __future__ import annotations

import json

import pytest

from tests.e2e_admin_console.helpers import CHROME_PATH


@pytest.mark.asyncio
async def test_c02_browser_complaint_and_incident_modals_and_transitions(
    api_client,
    live_admin_server: str,
    super_admin_session,
    cdp_browser,
):
    if not CHROME_PATH.exists():
        pytest.skip("Local Chrome executable not installed on this runner.")

    hdrs = super_admin_session["headers"]
    cmp_resp = api_client.post(
        "/api/admin/complaints",
        headers=hdrs,
        json={
            "category": "bus_delay",
            "priority": "HIGH",
            "title": "C02 Browser Complaint Title",
            "description": "C02 Detailed complaint description for modal rendering check",
            "route_number": "131",
            "stop_name": "CBS Nashik",
        },
    )
    assert cmp_resp.status_code == 201, cmp_resp.text
    ticket_num = cmp_resp.json()["complaint"]["ticket_number"]

    inc_resp = api_client.post(
        "/api/admin/incidents",
        headers=hdrs,
        json={
            "title": "C02 Browser Incident Title",
            "description": "C02 Detailed incident description for modal rendering check",
            "severity": "SEV-2",
            "subsystem": "stt",
        },
    )
    assert inc_resp.status_code == 201, inc_resp.text
    incident_num = inc_resp.json()["incident"]["incident_number"]

    cdp = cdp_browser
    cdp.clear_errors()

    # Log in cleanly via UI form
    await cdp.navigate(f"{live_admin_server}/admin/login", wait_sec=1.2)
    uname_json = json.dumps(super_admin_session["username"])
    pw_json = json.dumps(super_admin_session["password"])
    await cdp.eval_js(
        f"""
        (() => {{
            const setVal = (el, val) => {{
                const setter = Object.getOwnPropertyDescriptor(window.HTMLInputElement.prototype, 'value').set;
                setter.call(el, val);
                el.dispatchEvent(new Event('input', {{ bubbles: true }}));
                el.dispatchEvent(new Event('change', {{ bubbles: true }}));
            }};
            setVal(document.getElementById('login-username'), {uname_json});
            setVal(document.getElementById('login-password'), {pw_json});
            document.querySelector('form button[type="submit"]').click();
        }})()
        """
    )
    assert await cdp.wait_for_condition(
        "!window.location.pathname.endsWith('/login')",
        timeout=8.0,
    )

    # 1. Verify Complaint detail modal unwrap + history + Advance Stage transition
    await cdp.navigate(f"{live_admin_server}/admin/complaints", wait_sec=1.0)
    assert await cdp.wait_for_condition(
        f"document.body.innerText.includes({json.dumps(ticket_num)})",
        timeout=6.0,
    )
    await cdp.eval_js(
        f"""
        (() => {{
            const rows = Array.from(document.querySelectorAll('tbody tr'));
            const target = rows.find(r => r.innerText.includes({json.dumps(ticket_num)}));
            if (target) target.click();
        }})()
        """
    )
    assert await cdp.wait_for_condition(
        "document.body.innerText.includes('C02 Detailed complaint description for modal rendering check') && /lifecycle history \\(1\\)/i.test(document.body.innerText) && document.body.innerText.includes('Advance Stage')",
        timeout=6.0,
    )
    await cdp.eval_js(
        """
        (() => {
            const btn = Array.from(document.querySelectorAll('button')).find(b => b.innerText.includes('Advance Stage'));
            if (btn) btn.click();
        })()
        """
    )
    assert await cdp.wait_for_condition(
        "document.body.innerText.includes('transitioned to UNDER_REVIEW') && /lifecycle history \\(2\\)/i.test(document.body.innerText) && document.body.innerText.includes('Advance Stage → ASSIGNED')",
        timeout=6.0,
    )

    # 2. Verify Incident detail modal unwrap + updates + Advance transition
    await cdp.navigate(f"{live_admin_server}/admin/incidents", wait_sec=1.0)
    assert await cdp.wait_for_condition(
        f"document.body.innerText.includes({json.dumps(incident_num)})",
        timeout=6.0,
    )
    await cdp.eval_js(
        f"""
        (() => {{
            const rows = Array.from(document.querySelectorAll('tbody tr'));
            const target = rows.find(r => r.innerText.includes({json.dumps(incident_num)}));
            if (target) target.click();
        }})()
        """
    )
    assert await cdp.wait_for_condition(
        "document.body.innerText.includes('C02 Detailed incident description for modal rendering check') && /timeline updates \\(1\\)/i.test(document.body.innerText) && document.body.innerText.includes('Advance → INVESTIGATING')",
        timeout=6.0,
    )
    await cdp.eval_js(
        """
        (() => {
            const btn = Array.from(document.querySelectorAll('button')).find(b => b.innerText.includes('Advance → INVESTIGATING'));
            if (btn) btn.click();
        })()
        """
    )
    assert await cdp.wait_for_condition(
        "document.body.innerText.includes('is now INVESTIGATING') && /timeline updates \\(2\\)/i.test(document.body.innerText) && document.body.innerText.includes('Advance → MITIGATED')",
        timeout=6.0,
    )

    assert not cdp.console_errors, f"Console errors observed: {cdp.console_errors}"
    assert not cdp.page_exceptions, f"Page exceptions observed: {cdp.page_exceptions}"
    assert not cdp.log_errors, f"Log errors observed: {cdp.log_errors}"
    assert not cdp.http_5xx, f"HTTP 5xx errors observed: {cdp.http_5xx}"
