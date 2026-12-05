"""
Phase R3 Expanded Headless Chrome CDP E2E Verification.
Reconciled for the replaced React 19 Admin Console selectors & L-02 accessibility fixes:
1. Overview Intent Distribution & Complaint Status Distribution visualizations using real SQLite rows
2. Analytics date range filtering & CSV export
3. Confirmation dialogs for Complaint Closure, QI Rejection, Incident Closure, and Admin Account Deactivation
4. Modal keyboard navigation (Escape clean & dirty unsaved-changes guard)
5. Semantic accessibility audit (skip link, main landmark, single h1, 100% labeled controls, scope="col" on all <th>) across core routes
6. RBAC read-only UI visibility & backend authorization enforcement
"""
from __future__ import annotations

import asyncio
import base64
import json
from pathlib import Path
import pytest

from backend.app.database.call_storage import call_storage
from tests.e2e_admin_console.helpers import CHROME_PATH

SCREENSHOT_DIR = Path(
    r"C:\Users\wakad\.gemini\antigravity\brain\594ee60f-fc68-4ea8-8769-cc35dc01114d\scratch"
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
    assert await cdp.wait_for_condition("!window.location.pathname.endsWith('/login')", timeout=8.0)


async def _save_cdp_screenshot(cdp, filename: str) -> Path:
    res = await cdp.send("Page.captureScreenshot", {"format": "png"})
    b64 = (res.get("result") or {}).get("data") or res.get("data")
    assert b64, f"Missing screenshot data for {filename}"
    SCREENSHOT_DIR.mkdir(parents=True, exist_ok=True)
    out_path = SCREENSHOT_DIR / filename
    out_path.write_bytes(base64.b64decode(b64))
    return out_path


@pytest.mark.asyncio
async def test_t4_r3_overview_analytics_a11y_confirmations_and_modal_keyboard(
    live_admin_server: str,
    super_admin_session,
    role_sessions,
    api_client,
    cdp_browser,
):
    if not CHROME_PATH.exists():
        pytest.skip("Local headless Chrome executable not installed on this runner.")

    base_url = live_admin_server
    cdp = cdp_browser
    cdp.clear_errors()

    c_id = f"r3_call_{super_admin_session['username']}"
    call_storage.record_call(
        c_id,
        provider="exotel",
        from_number="+919876543211",
        status="completed",
        duration_seconds=95.0,
        transcription="Nashik route 101 timing",
    )
    call_storage.update_call_metadata(c_id, detected_language="mr-IN")
    call_storage.save_turn(
        call_id=c_id,
        turn_index=1,
        role="assistant",
        user_text="101 bus kiti wajta ahe?",
        bot_response="101 bus Tapovan madhun 20:15 la ahe.",
        speech_text="101 bus Tapovan madhun 20:15 la ahe.",
        language="mr-IN",
        intent="route_search",
        latency_ms=340.0,
    )
    call_storage.save_turn(
        call_id=c_id,
        turn_index=2,
        role="assistant",
        user_text="ticket kiti rupaye ahe?",
        bot_response="15 rupaye ticket ahe.",
        speech_text="15 rupaye ticket ahe.",
        language="mr-IN",
        intent="fare_inquiry",
        latency_ms=280.0,
    )

    sup_uid = super_admin_session["user"]["user_id"]
    cmp_obj = call_storage.create_complaint(
        category="fare",
        priority="HIGH",
        title="R3 Resolved Complaint For Close Confirm",
        description="Ready to close via confirmation dialog",
        created_by_user_id=sup_uid,
        created_by_username=super_admin_session["username"],
    )
    for st in ("UNDER_REVIEW", "ASSIGNED", "IN_PROGRESS", "RESOLVED"):
        call_storage.transition_complaint(
            complaint_id=cmp_obj["complaint_id"],
            to_status=st,
            actor_user_id=sup_uid,
            actor_username=super_admin_session["username"],
            notes=f"Seeded {st}",
            resolution_notes="Resolved in R3 setup" if st == "RESOLVED" else None,
        )

    qi_corr_id = call_storage.save_semantic_correction(
        user_utterance="r3_ambiguous_utterance_check",
        normalized_utterance="r3_ambiguous_utterance_check",
        detected_intent="unknown",
        corrected_intent="pass_inquiry",
        source_call_id=c_id,
        confidence=0.61,
        status="pending_approval",
    )

    inc_obj = call_storage.create_incident(
        title="R3 Resolved Incident Closure Check",
        description="Resolved telemetry spike ready for CLOSED confirm",
        severity="SEV-2",
        subsystem="tts",
        created_by_user_id=sup_uid,
        created_by_username=super_admin_session["username"],
    )
    for inc_st in ("INVESTIGATING", "MITIGATED", "RESOLVED"):
        call_storage.update_incident(
            inc_obj["incident_id"],
            status=inc_st,
            resolution_summary="TTS recovered" if inc_st == "RESOLVED" else None,
            actor_user_id=sup_uid,
            actor_username=super_admin_session["username"],
        )

    target_deact = role_sessions["CALL_REVIEWER"]

    await _ui_login(cdp, base_url, super_admin_session["username"], super_admin_session["password"])
    assert await cdp.wait_for_condition(
        "document.body.innerText.includes('Intent Distribution') && document.body.innerText.includes('Complaint Status Distribution')",
        timeout=7.0,
    )

    # 1. Verify Overview Intent & Complaint Status Distribution + responsive mobile check
    ov_text = await cdp.get_body_text()
    assert "route search" in ov_text.lower() and "fare inquiry" in ov_text.lower(), f"Expected real intents on Overview: {ov_text}"
    assert "RESOLVED" in ov_text and "ticket(s)" in ov_text
    await _save_cdp_screenshot(cdp, "r3_overview_desktop.png")

    await cdp.send(
        "Emulation.setDeviceMetricsOverride",
        {"width": 390, "height": 844, "deviceScaleFactor": 1, "mobile": True},
    )
    await asyncio.sleep(0.3)
    mob_ov = await cdp.eval_js("document.documentElement.scrollWidth - window.innerWidth")
    assert int(mob_ov) <= 0, f"Overview mobile overflowed by {mob_ov}px"
    await _save_cdp_screenshot(cdp, "r3_overview_mobile.png")
    await cdp.send(
        "Emulation.setDeviceMetricsOverride",
        {"width": 1440, "height": 920, "deviceScaleFactor": 1, "mobile": False},
    )

    # 2. Verify Analytics date range updates & CSV export
    await cdp.navigate(f"{base_url}/admin/voice-analytics", wait_sec=0.9)
    assert await cdp.wait_for_condition("document.body.innerText.includes('Voice Analytics & Trends')", timeout=5.0)
    await cdp.eval_js(
        """
        (() => {
            const dFrom = document.querySelector('input[aria-label="From date"]');
            const dTo = document.querySelector('input[aria-label="To date"]');
            const setter = Object.getOwnPropertyDescriptor(window.HTMLInputElement.prototype, 'value').set;
            setter.call(dFrom, '2026-11-01');
            dFrom.dispatchEvent(new Event('input', { bubbles: true }));
            dFrom.dispatchEvent(new Event('change', { bubbles: true }));
            setter.call(dTo, '2026-12-31');
            dTo.dispatchEvent(new Event('input', { bubbles: true }));
            dTo.dispatchEvent(new Event('change', { bubbles: true }));
            Array.from(document.querySelectorAll('button')).find(b => b.textContent.includes('Apply Window')).click();
        })()
        """
    )
    await asyncio.sleep(0.3)
    cdp.http_responses.clear()
    await cdp.eval_js("Array.from(document.querySelectorAll('button')).find(b => b.textContent.includes('Export CSV')).click()")
    for _ in range(50):
        if any("/analytics/export" in r["url"] and r["status"] == 200 for r in cdp.http_responses):
            break
        await asyncio.sleep(0.1)
    assert any("/analytics/export" in r["url"] and r["status"] == 200 for r in cdp.http_responses)

    # 3. Verify Unsaved-Changes Escape Guard on Create Complaint Modal & Complaint Closure ConfirmDialog
    await cdp.navigate(f"{base_url}/admin/complaints", wait_sec=0.9)
    assert await cdp.wait_for_condition(f"document.body.innerText.includes({json.dumps(cmp_obj['ticket_number'])})", timeout=5.0)

    await cdp.eval_js("Array.from(document.querySelectorAll('button')).find(b => b.textContent.includes('Register Complaint')).click()")
    assert await cdp.wait_for_condition("document.getElementById('cc-title') !== null", timeout=4.0)
    await cdp.eval_js(
        """
        (() => {
            const el = document.getElementById('cc-title');
            const setter = Object.getOwnPropertyDescriptor(window.HTMLInputElement.prototype, 'value').set;
            setter.call(el, 'Dirty draft title');
            el.dispatchEvent(new Event('input', { bubbles: true }));
        })()
        """
    )
    await cdp.send("Input.dispatchKeyEvent", {"type": "keyDown", "key": "Escape", "code": "Escape", "windowsVirtualKeyCode": 27})
    await cdp.send("Input.dispatchKeyEvent", {"type": "keyUp", "key": "Escape", "code": "Escape", "windowsVirtualKeyCode": 27})
    assert await cdp.wait_for_condition("document.body.innerText.includes('Discard unsaved changes?')", timeout=3.0)
    await cdp.eval_js("Array.from(document.querySelectorAll('button')).find(b => b.textContent.includes('Discard & Close')).click()")
    assert await cdp.wait_for_condition("document.querySelector('[role=\"dialog\"]') === null", timeout=3.0)

    # Open RESOLVED complaint via keyboard Enter on <tr> row (verifying L-02!)
    await cdp.eval_js(
        f"""
        (() => {{
            const rows = Array.from(document.querySelectorAll('table tbody tr'));
            const row = rows.find(r => r.innerText.includes({json.dumps(cmp_obj['ticket_number'])}));
            row.focus();
            row.dispatchEvent(new KeyboardEvent('keydown', {{ key: 'Enter', bubbles: true }}));
        }})()
        """
    )
    assert await cdp.wait_for_condition(
        "document.querySelector('[role=\"dialog\"][aria-modal=\"true\"]') !== null && Array.from(document.querySelectorAll('[role=\"dialog\"] button')).some(b => b.textContent.includes('Advance Stage → CLOSED'))",
        timeout=5.0,
    )
    await cdp.eval_js("Array.from(document.querySelectorAll('button')).find(b => b.textContent.includes('Advance Stage → CLOSED')).click()")
    assert await cdp.wait_for_condition("document.querySelector('[role=\"alertdialog\"]') && document.body.innerText.includes('Close Complaint Ticket')", timeout=4.0)
    await _save_cdp_screenshot(cdp, "r3_confirm_dialog.png")
    await cdp.eval_js("Array.from(document.querySelectorAll('[role=\"alertdialog\"] button')).find(b => b.textContent.trim() === 'Cancel').click()")
    await asyncio.sleep(0.25)
    assert await cdp.eval_js("document.querySelector('[role=\"alertdialog\"]') === null")
    assert "RESOLVED" in await cdp.eval_js("document.querySelector('[role=\"dialog\"]').innerText")

    await cdp.eval_js("Array.from(document.querySelectorAll('button')).find(b => b.textContent.includes('Advance Stage → CLOSED')).click()")
    assert await cdp.wait_for_condition("document.querySelector('[role=\"alertdialog\"]') !== null", timeout=3.0)
    await cdp.eval_js("Array.from(document.querySelectorAll('[role=\"alertdialog\"] button')).find(b => b.textContent.includes('Close Ticket')).click()")
    assert await cdp.wait_for_condition("document.body.innerText.includes('transitioned to CLOSED')", timeout=5.0)
    await cdp.send("Input.dispatchKeyEvent", {"type": "keyDown", "key": "Escape", "code": "Escape", "windowsVirtualKeyCode": 27})
    await cdp.send("Input.dispatchKeyEvent", {"type": "keyUp", "key": "Escape", "code": "Escape", "windowsVirtualKeyCode": 27})
    assert await cdp.wait_for_condition("document.querySelector('[role=\"dialog\"]') === null", timeout=3.0)

    # 4. Query Intelligence Rejection confirmation
    await cdp.navigate(f"{base_url}/admin/query-intelligence", wait_sec=0.9)
    await cdp.eval_js("Array.from(document.querySelectorAll('button')).find(b => b.textContent.includes('Sync Queue')).click()")
    assert await cdp.wait_for_condition("document.body.innerText.includes('r3_ambiguous_utterance_check')", timeout=6.0)
    await cdp.eval_js(
        """
        (() => {
            const rows = Array.from(document.querySelectorAll('table tbody tr'));
            const row = rows.find(r => r.innerText.includes('r3_ambiguous_utterance_check'));
            Array.from(row.querySelectorAll('button')).find(b => b.textContent.includes('Review')).click();
        })()
        """
    )
    assert await cdp.wait_for_condition(
        "document.querySelector('[role=\"dialog\"]') !== null && Array.from(document.querySelectorAll('[role=\"dialog\"] button')).some(b => b.textContent.trim() === 'Reject')",
        timeout=5.0,
    )
    await cdp.eval_js("Array.from(document.querySelectorAll('[role=\"dialog\"] button')).find(b => b.textContent.trim() === 'Reject').click()")
    assert await cdp.wait_for_condition("document.querySelector('[role=\"alertdialog\"]') && document.body.innerText.includes('Reject Query Suggestion')", timeout=4.0)
    await cdp.eval_js("Array.from(document.querySelectorAll('[role=\"alertdialog\"] button')).find(b => b.textContent.includes('Reject Query')).click()")
    assert await cdp.wait_for_condition("document.body.innerText.includes('Item rejected.')", timeout=5.0)

    # 5. Incident Closure confirmation
    await cdp.navigate(f"{base_url}/admin/incidents", wait_sec=0.9)
    assert await cdp.wait_for_condition(f"document.body.innerText.includes({json.dumps(inc_obj['incident_number'])})", timeout=5.0)
    await cdp.eval_js(
        f"""
        (() => {{
            const rows = Array.from(document.querySelectorAll('table tbody tr'));
            const row = rows.find(r => r.innerText.includes({json.dumps(inc_obj['incident_number'])}));
            row.click();
        }})()
        """
    )
    assert await cdp.wait_for_condition(
        "document.querySelector('[role=\"dialog\"]') !== null && Array.from(document.querySelectorAll('[role=\"dialog\"] button')).some(b => b.textContent.includes('Advance → CLOSED'))",
        timeout=5.0,
    )
    await cdp.eval_js("Array.from(document.querySelectorAll('[role=\"dialog\"] button')).find(b => b.textContent.includes('Advance → CLOSED')).click()")
    assert await cdp.wait_for_condition("document.querySelector('[role=\"alertdialog\"]') && document.body.innerText.includes('Close Operational Incident')", timeout=4.0)
    await cdp.eval_js("Array.from(document.querySelectorAll('[role=\"alertdialog\"] button')).find(b => b.textContent.includes('Close Incident')).click()")
    assert await cdp.wait_for_condition("document.body.innerText.includes('is now CLOSED')", timeout=5.0)
    await cdp.eval_js("document.querySelector('[role=\"dialog\"] button[aria-label=\"Close modal\"]').click()")

    # 6. Admin Account Deactivation confirmation
    await cdp.navigate(f"{base_url}/admin/users-roles", wait_sec=0.9)
    assert await cdp.wait_for_condition(f"document.body.innerText.includes({json.dumps(target_deact['username'])})", timeout=5.0)
    await cdp.eval_js(
        f"""
        (() => {{
            const rows = Array.from(document.querySelectorAll('table tbody tr'));
            const row = rows.find(r => r.innerText.includes({json.dumps(target_deact['username'])}));
            Array.from(row.querySelectorAll('button')).find(b => b.textContent.trim() === 'Deactivate').click();
        }})()
        """
    )
    assert await cdp.wait_for_condition("document.querySelector('[role=\"alertdialog\"]') && document.body.innerText.includes('Deactivate Admin User')", timeout=4.0)
    await cdp.eval_js("Array.from(document.querySelectorAll('[role=\"alertdialog\"] button')).find(b => b.textContent.trim() === 'Deactivate').click()")
    assert await cdp.wait_for_condition("document.body.innerText.includes('Deactivated')", timeout=5.0)

    # 7. Accessibility landmark, labeled controls & th scope="col" audit across routes
    a11y_routes = [
        "/admin/dashboard",
        "/admin/call-history",
        "/admin/complaints",
        "/admin/query-intelligence",
        "/admin/voice-analytics",
        "/admin/health",
        "/admin/incidents",
        "/admin/transit-map-admin",
        "/admin/timetable",
        "/admin/users-roles",
        "/admin/audit-logs",
    ]
    for route in a11y_routes:
        await cdp.navigate(f"{base_url}{route}", wait_sec=0.8)
        audit = await cdp.eval_js(
            """
            (() => {
                const skip = Boolean(document.querySelector('a[href="#main-content"]'));
                const main = Boolean(document.querySelector('main#main-content'));
                const h1 = document.querySelectorAll('h1').length;
                const badInputs = Array.from(document.querySelectorAll('input, select, textarea')).filter(el => {
                    if (el.type === 'hidden') return false;
                    const id = el.getAttribute('id');
                    const hasFor = id && document.querySelector(`label[for="${id}"]`);
                    return !el.getAttribute('aria-label') && !el.getAttribute('aria-labelledby') && !hasFor;
                }).length;
                const badTh = Array.from(document.querySelectorAll('table thead th')).filter(th => !th.getAttribute('scope')).length;
                return { skip, main, h1, badInputs, badTh };
            })()
            """
        )
        assert audit["skip"] and audit["main"] and audit["h1"] == 1, f"Landmark failure on {route}: {audit}"
        assert audit["badInputs"] == 0, f"Unlabeled form controls on {route}: {audit}"
        assert audit["badTh"] == 0, f"Table headers missing scope on {route}: {audit}"

    # Verify Knowledge tablist ARIA roles (4 tabs in replaced UI: Routes, Stops, Curated Policies, Fares & Passes)
    await cdp.navigate(f"{base_url}/admin/transit-map-admin", wait_sec=0.8)
    tabs_ok = await cdp.eval_js(
        "Boolean(document.querySelector('[role=\"tablist\"]')) && document.querySelectorAll('[role=\"tab\"][aria-selected]').length === 4"
    )
    assert tabs_ok

    # 8. AUDITOR_READ_ONLY UI visibility & backend 403 parity
    auditor = role_sessions["AUDITOR_READ_ONLY"]
    await cdp.eval_js("Array.from(document.querySelectorAll('button')).find(b => /sign out/i.test(b.textContent)).click()")
    assert await cdp.wait_for_condition("document.getElementById('login-username') !== null", timeout=5.0)
    await _ui_login(cdp, base_url, auditor["username"], auditor["password"])
    assert await cdp.wait_for_condition("document.body.innerText.includes('AUDITOR_READ_ONLY')", timeout=6.0)
    await cdp.navigate(f"{base_url}/admin/users-roles", wait_sec=0.8)
    aud_btns = await cdp.eval_js(
        "Array.from(document.querySelectorAll('button')).filter(b => /Create Admin User|Edit|Deactivate/.test(b.textContent)).length"
    )
    assert aud_btns == 0, "AUDITOR_READ_ONLY saw user mutation buttons"
    assert api_client.post(
        "/api/admin/complaints",
        headers=auditor["headers"],
        json={"category": "fare", "priority": "LOW", "title": "X", "description": "Y"},
    ).status_code == 403

    assert qi_corr_id
    cdp.assert_clean_runtime("Phase R3 Accessibility & Enhancements Verification")
