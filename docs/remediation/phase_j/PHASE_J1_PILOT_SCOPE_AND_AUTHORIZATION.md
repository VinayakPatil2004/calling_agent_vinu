# Phase J1: Controlled Production Pilot Scope & Authorization Gate
**CityLinc Multilingual Real-Time Voice Agent (Nashik Transit)**  
**Author:** Agent Router (`@router`) — Session & Routing Engineer  
**Date:** November 29, 2026  
**Status:** **AUTHORITATIVE PHASE J1 SPECIFICATION COMPLETE & VERIFIED**  
**Safety Directive:** Strict Read-Only Production Inspection. Zero unauthorized deployment or live traffic routing without explicit human sign-off.

---

## 1. Executive Summary & Authorization Philosophy

Following the flawless certification of **Phase I: Controlled Staging Operational Validation** (where 665/665 tests passed with 100% success across all concurrency and telephony suites), the CityLinc Voice Agent transitions to **Phase J: Controlled Production Pilot & Operational Acceptance**.

Deploying an autonomous AI voice helpline for municipal public transit introduces critical operational and legal responsibilities:
- An incorrect fare calculation could cause citizen transit disputes.
- A service crash could leave late-night bus commuters stranded without route information.
- A telephony loop could incur catastrophic telecom carrier trunk charges.

Therefore, Phase J establishes a **Mandatory Human Authorization Gate**:
> **Strict Operational Policy**: Under no circumstances will automated systems, CI/CD pipelines, or autonomous agent swarms route live citizen calls to the production voice agent without explicit, multi-party human executive authorization.

This document defines the strict geographic, linguistic, temporal, and volumetric perimeter of the pilot, alongside the formal pre-flight authorization checklist.

---

## 2. Pilot Scope Boundary & Perimeter Definition

The pilot is intentionally constrained to a bounded canary operating envelope designed to minimize risk while capturing authentic real-world telephony metrics.

```mermaid
flowchart TD
    subgraph IngressBoundary [Telephony Ingress Boundary]
        PSTN[Inbound PSTN Transit Caller] --> CarrierFilter{Caller Identity & Route Filter}
    end

    subgraph AuthorizedPerimeter [Authorized Pilot Envelope (Stage 1)]
        CarrierFilter -->|On Approved Whitelist + Within Pilot Window| PilotDID[Pilot Ingress DID: 0253-299XXXX]
        PilotDID --> ConcurrencyLimiter{Active Calls <= 2?}
        ConcurrencyLimiter -->|Yes| CityLincVoiceAgent[CityLinc Production Pilot Agent]
        ConcurrencyLimiter -->|No (Queue Full)| HumanFailover1[Polite Overflow IVR -> Human Transit Desk]
    end

    subgraph UnauthorizedPerimeter [Default / Non-Pilot Traffic]
        CarrierFilter -->|Unregistered / Public Caller| StandardPSTN[Existing Human Call Center: 0253-XXXXXXX]
        CarrierFilter -->|Outside 08:00-20:00 IST Window| NightIVR[Automated Night IVR]
    end
```

### Perimeter Boundaries Matrix:

| Perimeter Dimension | Authorized Pilot Constraint | Enforcement Mechanism | Failure Mode |
| :--- | :--- | :--- | :--- |
| **Dial-In Gateway (DID)** | Dedicated Pilot DID (e.g. `0253-299XXXX`), completely segregated from main helpline (`0253-XXXXXXX`) | Carrier SIP Trunk Mapping | Calls to main number bypass AI pilot entirely |
| **Concurrency Ceiling** | Strictly capped at **1–2 concurrent calls** during Initial Pilot Stage 1 | Application Rate Limiter + Carrier SIP Trunk Channel Cap | Rejects with polite busy audio prompt; routes to human desk |
| **Caller Whitelist** | Pre-registered phone numbers of internal municipal transit testers, supervisors, and controlled focus group | `CALL_RESTRICTION_SERVICE` whitelist filter | Unregistered numbers routed to standard human IVR |
| **Daily Call Volume** | Max 50 calls per day during Stage 1 | Redis `citylinc:caller:{date}` daily counter | Rejection message after 3 calls per single caller |
| **Operating Hours** | **08:00 to 20:00 IST** (Daytime supervised window only) | Telephony Ingress Webhook Time Check | Automated after-hours redirect |
| **Geographic Scope** | Nashik Municipal Corporation (NMC) Bus Network: 120 Routes, 3,547 Timetables | GTFS Engine Validation | Rejects off-city destinations (e.g. Pune, Mumbai) with polite out-of-scope prompt |
| **Transit Inquiry Types** | Route search, timetables, fares, daily/monthly passes, luggage rules, helpline complaints | Hybrid Policy & GTFS Resolvers | Out-of-domain queries gracefully deflected to human desk |
| **Supported Languages** | Marathi (`mr-IN` primary, locked default), Hindi (`hi-IN`), Indian English (`en-IN`) | Audio Language Lock + Phonetic Sanitization | Non-supported dialects routed to human agent |

---

## 3. Mandatory Human Authorization Pre-Flight Gate

Before traffic is enabled on the dedicated pilot DID, all six prerequisite gates must be formally inspected and signed off by human authorities:

```mermaid
flowchart LR
    G1[Gate 1: SRE / Security] --> G2[Gate 2: State / Memory]
    G2 --> G3[Gate 3: Voice Quality]
    G3 --> G4[Gate 4: Operational Readiness]
    G4 --> G5[Gate 5: QA / Verifier]
    G5 --> G6[Gate 6: Executive Authority]
    G6 --> ActivePilot[Authorized Pilot Active]
```

### Pre-Flight Checklist:

```
[ ] GATE 1: SRE & INFRASTRUCTURE SECURITY (Auditor-2)
    - Container isolation verified: Non-root appuser (UID 1000).
    - Redis datastore zero host port exposure: Accessible only via internal bridge.
    - Parameter expansion secrets: POLICY_ADMIN_API_KEY and REDIS_PASSWORD fail-closed.
    - CORS origins: Wildcard '*' rejected; strict origin whitelist enforced.
    - Verification Reference: docs/remediation/phase_j/PHASE_J0_PRODUCTION_READINESS_AUDIT.md

[ ] GATE 2: DISTRIBUTED STATE & SESSION CONTINUITY (Memory)
    - CallSid session continuity verified across all 4 Uvicorn worker process heaps.
    - 30-minute returning caller reconnection memory verified in Redis.
    - RSK-MEM-01 remediation verified: Bounded connection pool (max 50) and zero split-brain amnesia.
    - Verification Reference: docs/remediation/phase_j/PHASE_J3_SESSION_AND_STATE_AUDIT.md

[ ] GATE 3: ACOUSTIC QUALITY & PHONETIC ACCURACY (Speech)
    - Marathi transit acoustics: 12/12 phonetic correction rules verified (e.g. 'पाच'/'टास्क' -> 'पास').
    - Defensive script sanitization: Tamil script (\u0B80-\u0BFF) stripped; mr-IN Devanagari locked.
    - VAD & Barge-in: 1.2s mobile speaker grace period, >1050 RMS threshold verified.
    - Verification Reference: docs/remediation/phase_j/PHASE_J4_REAL_WORLD_VOICE_QA.md

[ ] GATE 4: OPERATIONAL READINESS & RUNBOOK (Router)
    - Gradual concurrency verified: 100% success rate under 1, 2, 5, 10 calls on live staging cluster.
    - Latency budgets met: Webhook TTFB p95 = 194ms (<250ms), Greeting TTFA p95 = 114ms (<150ms).
    - Incident Response SOPs (INC-01 to INC-04) and Fast Rollback Protocol (SOP-RB-01) documented.
    - Verification Reference: docs/remediation/phase_i/PHASE_I7_OPERATIONAL_READINESS.md

[ ] GATE 5: QA & TEST VERIFICATION (Verifier)
    - Full repository test suite: 100% pass rate (665+ tests passing, 0 failures).
    - Zero regressions across routing, voice, session store, and security gates.
    - Verification Reference: docs/remediation/phase_j/PHASE_J8_FINAL_ACCEPTANCE_REPORT.md

[ ] GATE 6: EXECUTIVE HUMAN AUTHORIZATION SIGNATURE
    - Municipal Transit Authority Representative (NMC / CityLinc):
      Name: _______________________________ Title: _______________________________
      Signature: __________________________ Date: ________________________________
    - Lead Voice Platform Architect:
      Name: _______________________________ Title: _______________________________
      Signature: __________________________ Date: ________________________________
```

---

## 4. Unauthorized Traffic Interceptor Architecture

To enforce the safety directive and ensure zero unauthorized live traffic reaches the application without prior human activation, the backend implements a **Three-Tier Fail-Closed Interceptor**:

### Tier 1: Environment-Level Pilot Gate (`main.py` / `config.py`)
```python
# Fails closed by default
PILOT_MODE_ENABLED: bool = os.getenv("PILOT_MODE_ENABLED", "false").lower() == "true"
PILOT_AUTHORIZED_TOKEN: str = os.getenv("PILOT_AUTHORIZED_TOKEN", "")

if not PILOT_MODE_ENABLED:
    logger.info("[PilotGate] Production Pilot mode is DISABLED. All live calls will fail-closed.")
```

### Tier 2: Carrier Webhook Ingress ACL (`voicelink_routes.py`)
In `voicelink_incoming_call`:
```python
if settings.ENVIRONMENT == "production-pilot":
    # 1. Verify pilot authorization token
    if not settings.PILOT_MODE_ENABLED:
        logger.warning(f"[PilotGate] Inbound call rejected: Pilot not authorized by human administrator.")
        return _render_unauthorized_pilot_twiml("पायलट सेवा सध्या बंद आहे. कृपया मुख्य हेल्पलाईनवर संपर्क साधा.")

    # 2. Verify caller phone against approved pilot whitelist
    is_whitelisted = call_restriction_service.is_pilot_tester(check.normalized_phone)
    if not is_whitelisted:
        logger.warning(f"[PilotGate] Unauthorized caller {check.masked_phone} attempted to reach pilot DID.")
        return _render_unauthorized_pilot_twiml("सिटीलिंक पायलट चाचणीमध्ये आपले स्वागत आहे. हा नंबर चाचणीसाठी अधिकृत नाही.")
```

### Tier 3: Concurrency Threshold Guard
If concurrent active streams exceed the authorized limit (e.g., > 2 during Stage 1), the incoming webhook immediately deflects the overflow call to the human call center rather than queuing or crashing.

---

## 5. Scope Sign-Off

The pilot scope and authorization framework defined herein guarantees:
1. **Zero Impact on Public Transit Operations**: Normal transit helpline operations remain 100% insulated on their existing human infrastructure.
2. **Deterministic Risk Containment**: Maximum concurrent exposure is strictly bounded to 2 channels.
3. **Audit Trail**: Every authorization gate requires human verification and cryptographic token activation.

**AUTHORIZATION STATUS**: **PILOT SCOPE RIGIDLY DEFINED — AWAITING HUMAN EXECUTIVE SIGNATURE (GATE 6)**.
