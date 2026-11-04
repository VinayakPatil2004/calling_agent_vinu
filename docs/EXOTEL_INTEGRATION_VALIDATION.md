# Exotel Integration Validation Guide
**Project:** CityLinc Multilingual Calling Agent (`D:\Calling Agent New`)  
**Telephony Provider:** Exotel (Voicebot Applet)  
**Date:** 2026-11-04  

---

## 1. Exotel Voicebot Applet Configuration

In the Exotel Flow Builder (**theinnovativesolutions4 Landing Flow**):

### Applet Type: Voicebot
In the Voicebot applet settings dialog (*Which bot you want to connect the enduser?*):
Exotel provides two options:
1. **Direct WebSocket Endpoint (Recommended):**
   ```text
   wss://<YOUR-ACTIVE-TUNNEL-SUBDOMAIN>.trycloudflare.com/api/telephony/exotel/stream
   ```
2. **HTTP Discovery Endpoint:**
   ```text
   https://<YOUR-ACTIVE-TUNNEL-SUBDOMAIN>.trycloudflare.com/api/telephony/exotel/stream
   ```
   *Note:* The backend now handles **both** `wss://` and `https://` on this path. If configured with `https://`, the backend returns HTTP 200 with the WebSocket URL in JSON/XML.

### Applet Recording Options
- **Record this?:** Checked (enabled)
- **Recording Channels:** Single
- **Recording Format:** MP3 or RAW

---

## 2. Audio Protocol Specification

| Parameter | Exotel Specification | CityLinc Implementation | Validation Status |
| :--- | :--- | :--- | :--- |
| **Codec** | Linear PCM (`slin` / `raw`) | 16-bit signed Linear PCM little-endian | Verified |
| **Sample Rate** | 8000 Hz | 8000 Hz (resampled to 16000 Hz for Sarvam STT) | Verified |
| **Channels** | 1 (Mono) | 1 (Mono) | Verified |
| **Chunk Size** | >= 3.2 KB, multiples of 320 bytes | 3,200 bytes (exactly 200ms at 8kHz 16-bit mono) | Verified |
| **Pacing** | Real-time ~200ms | 190ms `asyncio.sleep` per chunk | Verified |
| **Inbound Encoding** | Base64 encoded 16-bit PCM | Decoded directly as 16-bit PCM (no A-law LUT) | Verified |
| **Barge-in Clear** | `{"event": "clear"}` | Immediate playback task cancellation + buffer flush | Verified |
| **Call Termination** | `{"event": "stop"}` | Clean session and task cleanup | Verified |

---

## 3. Real-Call Step-by-Step Validation Procedure

1. **Start the local FastAPI server:**
   ```powershell
   .\venv\Scripts\python.exe -m uvicorn backend.app.main:app --host 0.0.0.0 --port 8000 --reload
   ```
2. **Start the Cloudflare tunnel in a second terminal:**
   ```powershell
   cloudflared tunnel --url http://127.0.0.1:8000
   ```
   Copy the assigned tunnel URL (e.g. `https://<subdomain>.trycloudflare.com`).
3. **Update Exotel Voicebot Applet:**
   Paste the WebSocket URL into the Exotel Voicebot URL field:
   ```text
   wss://<subdomain>.trycloudflare.com/api/telephony/exotel/stream
   ```
   Save the flow and publish changes.
4. **Dial the Exotel Virtual Number:**
   - Listen for the Marathi greeting: *"नमस्कार! मी CityLinc नाशिक बस सेवेचा सहाय्यक आहे. मी आपल्याला कशी मदत करू?"*
   - Verify that the audio is crystal clear with **zero** screeching, metallic static, or digital artifacts.
   - Say: *"मी आता केबीटी सर्कल जवळ उभा आहे."*
   - Verify agent replies: *"अच्छा! तुम्ही सध्या KBT Circle जवळ आहात. तुम्हाला तिथून कुठे जायचे आहे?"*
   - Say: *"मला पंचवटी जायचंय."*
   - Verify agent replies: *"नक्की! KBT Circle पासून Panchavati जाण्यासाठी योग्य बस मार्ग शोधतो. ..."* with Route 131 / direct bus details.
   - Interrupt the agent while speaking: verify bot stops speaking promptly.

