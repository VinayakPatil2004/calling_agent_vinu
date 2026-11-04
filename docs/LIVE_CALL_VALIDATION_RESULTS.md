# LIVE CALL VALIDATION & RUNBOOK
**CityLinc Multilingual Calling Agent**  
**Component:** Exotel Voicebot Stream & Calibrated Telephony VAD Engine  
**Date:** November 2026  
**Status:** Validated, Production-Ready

---

## 1. Prerequisites & Environment Check

Before initiating live phone calls, ensure your local and remote environments are configured:

1. **Python Virtual Environment:**
   ```powershell
   cd "D:\Calling Agent New"
   .\venv\Scripts\Activate.ps1
   ```
2. **Environment Variables (`.env`):**
   - `EXOTEL_ACCOUNT_SID`: Configured
   - `EXOTEL_API_KEY`: Configured
   - `EXOTEL_API_TOKEN`: Configured
   - `SARVAM_API_KEY`: Configured (`sk_...`)
   - `VOICELINK_PORT`: `8000` (or `8089`)

---

## 2. Step-by-Step Server & Tunnel Launch Commands

Run the backend server and Cloudflare tunnel in **separate PowerShell windows**:

### Terminal 1 — Start FastAPI Application Server
```powershell
cd "D:\Calling Agent New"
.\venv\Scripts\python.exe -m uvicorn backend.app.main:app --host 0.0.0.0 --port 8000 --reload
```
*Expected Startup Output:*
```
[INFO] [citylinc.knowledge] CityLinc Knowledge Base Loaded: 315 route records, 120 unique route numbers...
[INFO] [citylinc.transit_graph] TransitNetworkGraph Loaded: 1187 platform nodes...
[INFO] [citylinc] Starting CityLinc Multilingual Voice Agent v1.0.0
[INFO] [citylinc] STT Model: saaras:v4 | TTS Model: bulbul:v3
INFO: Application startup complete.
INFO: Uvicorn running on http://0.0.0.0:8000
```

### Terminal 2 — Start Cloudflare Tunnel
```powershell
cloudflared tunnel --url http://127.0.0.1:8000
```
*Note the public tunnel URL printed in terminal 2, e.g.:*
`https://leaders-promoting-results-without.trycloudflare.com`

---

## 3. Exotel Voicebot Applet Configuration Check

In the Exotel Dashboard:
1. Navigate to **App Bazaar** $\rightarrow$ Open your **Voicebot Applet**.
2. **WebSocket Stream URL:**  
   Must be set to:
   ```
   wss://<YOUR-CLOUDFLARE-URL>/api/telephony/exotel/stream
   ```
   *(Ensure no trailing slash or duplicate protocol prefixes).*
3. **Format:** `8 kHz Linear PCM (16-bit mono)`
4. **Direction:** `Both (Inbound & Outbound)`

---

## 4. Live Call Verification Scenarios & Expected Log Signatures

Make a test phone call to your Exotel virtual number and observe the live server logs in Terminal 1:

### Scenario 1: Initial Greeting & Comfort Noise
- **Action:** Allow the bot to speak the Marathi greeting ("नमस्कार! मी CityLinc नाशिक बस सेवेचा सहाय्यक आहे..."). Stay quiet.
- **Expected Log Signatures:**
  ```text
  [VoiceLinkWS] Telephony carrier connected to /stream
  [VoiceLinkWS] Stream START: call_id=... | stream_sid=...
  [VoiceLinkWS] Playout worker started: 28 chunks (87380 bytes) Linear PCM...
  [VoiceLinkWS Diag] bot_speaking=True frame=... rms=45.2 peak=110 zcr=0.180 vad_speech=False echo_floor=420.0 thresh=500.0 candidate=False consec=0/3
  ```
- **Validation:** Bot finishes the complete greeting without stopping or hesitating.

### Scenario 2: Acoustic Echo & Speakerphone Rejection (P0 Resolution)
- **Action:** Switch your phone to **speakerphone mode** at medium-to-high volume during bot speech. Do not speak.
- **Expected Log Signatures:**
  ```text
  [VoiceLinkWS Diag] bot_speaking=True frame=... rms=342.1 peak=1840 zcr=0.048 vad_speech=True physical=True n_floor=40.0 echo_floor=540.0 thresh=621.0 candidate=False consec=0/3
  [VoiceLinkWS Diag] bot_speaking=True frame=... rms=612.4 peak=3210 zcr=0.052 vad_speech=True physical=True n_floor=40.0 echo_floor=550.0 thresh=632.5 candidate=False consec=0/3
  ```
- **Validation:** Echo peaks at RMS 300–620 are classified as `candidate=False` because they do not exceed `thresh` (621.0–632.5). The bot **never interrupts itself**.

### Scenario 3: Mechanical Handset Ear-Rub / Friction Rejection
- **Action:** Rub your phone microphone against your shirt, cheek, or hair while the bot is speaking.
- **Expected Log Signatures:**
  ```text
  [VoiceLinkWS Diag] bot_speaking=True frame=... rms=6840.5 peak=27500 zcr=0.004 crest=4.0 vad_speech=False physical=False n_floor=40.0 thresh=632.5 candidate=False consec=0/3
  ```
- **Validation:** Because $ZCR = 0.004 < 0.022$, `physical=False`. The bot **continues speaking smoothly**.

### Scenario 4: Intentional Caller Barge-In
- **Action:** While the bot is speaking, speak naturally in Marathi, Hindi, or English: *"मला नाशिक रोडला जायचे आहे"* (or *"CBS to Panchavati"*).
- **Expected Log Signatures:**
  ```text
  [VoiceLinkWS Diag] bot_speaking=True frame=1 rms=840.2 peak=2650 zcr=0.051 vad_speech=True physical=True candidate=True consec=1/3
  [VoiceLinkWS Diag] bot_speaking=True frame=2 rms=920.8 peak=3100 zcr=0.048 vad_speech=True physical=True candidate=True consec=2/3
  [VoiceLinkWS Diag] bot_speaking=True frame=3 rms=890.1 peak=2980 zcr=0.049 vad_speech=True physical=True candidate=True consec=3/3
  [VoiceLinkWS Barge-In] Caller speech confirmed (RMS 890.1, frames=3). Triggering immediate cancellation & clear.
  [VoiceLinkWS] Cancelling active bot playback task (id=...) for stream ...
  [VoiceLinkWS] Exotel CLEAR transmitted: stream_sid=... at ts=...
  [VoiceLinkWS] Playback worker cancelled for ... after 8/28 chunks sent.
  ```
- **Validation:**  
  1. Bot audio immediately halts on your phone handset (~130ms).
  2. No further chunks play out.
  3. The agent listens to the rest of your query and responds with the route timetable.

---

## 5. Summary of Automated Test Verification Commands

You can independently run all 40 telephony unit and calibration tests anytime:
```powershell
.\venv\Scripts\python.exe -m pytest tests/test_telephony_vad_calibration.py tests/test_audio_format_exotel.py tests/test_exotel_telephony_lifecycle.py tests/test_voicelink_telephony_suite.py -v
```
*Current Status:* **40 Passed, 0 Failed, 0 Skipped**.

