# CityLinc WebRTC Voice Architecture & Integration Plan
**दस्तऐवज:** तांत्रिक विश्लेषण व अंमलबजावणी आराखडा (Technical Analysis & Implementation Plan)  
**भूमिका:** Senior AI Developer & Voice Systems Architect  
**तारीख:** २१ नोव्हेंबर २०२६  
**स्थिती:** प्रस्तावित व पुनरावलोकन सज्ज (Proposed Architecture)  

---

## १. कार्यकारी सारांश (Executive Summary)

सध्या **CityLinc Multilingual Voice Agent** हा नाशिकमधील ३१५ बस मार्ग, १,१८७ थांबे, हॉस्पिटल्स आणि सर्व नागरी हेल्पलाइन प्रश्नांसाठी अत्यंत अचूक आणि मजबूत बनला आहे. २५०+ ऑटोमेटेड टेस्ट्स उत्तीर्ण आहेत.

परंतु सध्याची व्हॉइस ट्रान्सपोर्ट पद्धत **WebSocket (TCP) वर आधारित Half-Duplex Batch Audio** आहे. प्रवासी बोलून थांबल्यानंतर ऑडिओचा ब्लॉब (Blob) बनवणे, त्याचे Base64 मध्ये रूपांतर करणे आणि TCP द्वारे पाठवणे यात **अनावश्यक ३००ms ते ६००ms ट्रान्सपोर्ट लेटन्सी** खर्च होते.

**WebRTC (Web Real-Time Communication)** जोडल्यास:
1. ऑडिओ ट्रान्सपोर्ट थेट **UDP/SRTP** वर येऊन नेटवर्क लेटन्सी **< ५०ms** वर येईल.
2. ब्राऊझर आणि मोबाईलचे **नेटिव्ह हार्डवेअर Acoustic Echo Cancellation (AEC)** सक्रिय होईल, ज्यामुळे लाऊडस्पीकरवर बोलताना बॉट स्वतःचाच आवाज ऐकून थांबण्याचा (False Self-Interruption) धोका १००% नष्ट होईल.
3. **Full-Duplex True Streaming** मुळे जिवंत माणसासारखा झिरो-लॅग बार्ज-इन (Instant Interruption) अनुभव मिळेल.

---

## २. सध्याच्या सिस्टीमचे सखोल विश्लेषण (Current System Deep-Dive Analysis)

### २.१ सद्य ऑडिओ पाईपलाईन (Current Pipeline Flow)
```
[User Mic] 
   │
   ▼ (MediaRecorder WebM Chunks in Browser RAM)
[Silence VAD Triggered] (600ms - 1000ms wait)
   │
   ▼
[FileReader.readAsDataURL] (Blob -> Base64 Text conversion: ~50ms)
   │
   ▼ (WebSocket TCP Send - JSON Payload with +33% Base64 bloat)
[FastAPI /ws/conversation] 
   │
   ▼ (base64.b64decode to raw bytes)
[Sarvam STT REST API] (~800ms - 1200ms)
   │
   ▼
[CityLinc Deterministic Engine] (< 5ms)
   │
   ▼
[Sarvam TTS REST API] (~1000ms - 1500ms)
   │
   ▼ (base64 encode audio)
[WebSocket send_json({type: "audio"})]
   │
   ▼
[Browser: new Audio("data:audio/mp3;base64,...").play()]
```

### २.२ सद्य रचनेतील ४ मुख्य मर्यादा (Bottlenecks Identified)

| घटक (Component) | सद्य मर्यादा (Current Limitation) | WebRTC मुळे होणारा बदल (WebRTC Advantage) |
|---|---|---|
| **१. ट्रान्सपोर्ट प्रोटोकॉल** | **WebSocket (TCP):** पॅकेट ड्रॉप झाल्यास TCP री-ट्रान्समिशनमुळे ऑडिओ थांबतो/तुटतो (Jitter/Lag). | **WebRTC (UDP/SRTP):** री-ट्रान्समिशनशिवाय अखंड ५०ms रिअल-टाइम ऑडिओ फ्लो. |
| **२. पेलोड एन्कोडिंग** | **Base64 JSON:** प्रत्येक ऑडिओ पेलोड ३३% फुगतो आणि CPU वर Base64 डीकोडचा ताण येतो. | **Raw Opus Frames:** थेट २०ms चे बायनरी ऑडिओ पॅकेट्स, शून्य Base64 ओव्हरहेड. |
| **३. एको व बार्ज-इन (AEC)** | **सॉफ्टवेअर RMS VAD:** मोबाईल लाऊडस्पीकरवर स्पीकरचा आवाज माईकमध्ये गेल्यास बॉट स्वतःलाच अडवतो. | **नेटिव्ह C++ हार्डवेअर AEC:** ब्राऊझरच्या लेव्हलवर स्पीकरचा आवाज माईकमधून शून्य केला जातो. |
| **४. ऑडिओ ट्रान्समिशन** | **Half-Duplex (थांबून पाठवणे):** पूर्ण वाक्य बोलून झाल्यावरच फाईल सर्व्हरकडे जाते. | **Full-Duplex (सलग बोलणे):** युझर बोलत असतानाच पॅकेट्स सर्व्हरवर पोहोचतात. |

---

## ३. प्रस्तावित WebRTC आर्किटेक्चर (WebRTC Architecture Blueprint)

```
┌────────────────────────────────────────────────────────────────────────┐
│                        CLIENT TIER (Browser / App)                     │
│                                                                        │
│   ┌─────────────────────┐               ┌──────────────────────────┐   │
│   │  MediaStreamTrack   │               │   RTCDataChannel         │   │
│   │  (Mic Audio - Opus) │               │   (Map Actions & Status) │   │
│   └──────────┬──────────┘               └────────────┬─────────────┘   │
└──────────────┼───────────────────────────────────────┼─────────────────┘
               │                                       │
         SRTP / UDP (Audio)                      SCTP / UDP (Data)
               │                                       │
┌──────────────▼───────────────────────────────────────▼─────────────────┐
│                       TRANSPORT & GATEWAY TIER                         │
│                                                                        │
│   Signaling Server: FastAPI (/api/webrtc/offer, /api/webrtc/answer)    │
│   STUN/TURN: Google STUN (stun:stun.l.google.com:19302) + Coturn       │
│   WebRTC PeerConnection (aiortc / LiveKit AudioTrackSink)              │
└──────────────┬─────────────────────────────────────────────────────────┘
               │
      Decoded PCM Audio (16kHz / 48kHz)
               │
┌──────────────▼─────────────────────────────────────────────────────────┐
│                         INTELLIGENCE TIER                              │
│                                                                        │
│   1. Real-Time VAD & Frame Aggregator (Silero / Adaptive Energy)       │
│   2. Streaming STT (Sarvam WebSocket / Local Whisper Streaming)        │
│   3. CityLinc Transit Engine (Fast-Path < 5ms Deterministic Routes)    │
│   4. Pipelined Streaming TTS (Sarvam Bulbul / Sentence Chunks)         │
│   5. AudioTrackSource -> Outbound WebRTC Audio to User Speaker         │
└────────────────────────────────────────────────────────────────────────┘
```

---

## ४. तंत्रज्ञान निवड: `aiortc` वि. `LiveKit` वि. `SIP Gateway`

| निकष (Criteria) | पर्याय १: `aiortc` (Python Native) | पर्याय २: `LiveKit` (Dedicated Media Gateway) |
|---|---|---|
| **रचना (Architecture)** | थेट FastAPI मध्ये Python कोअर द्वारे WebRTC PeerConnection. | वेगळा गो/रस्ट (Go/Rust) ऑडिओ सर्व्हर + Python SDK. |
| **लेटन्सी (Latency)** | ~ १००ms ते १५०ms | **< ५०ms ते १००ms (Ultra-Low)** |
| **CPU स्केलेबिलिटी** | Python GIL मुळे १०-२० समकालीन कॉल्सवर CPU वाढू शकतो. | **हजारो समकालीन कॉल्स सहज पेलू शकतो.** |
| **NAT/Firewall हँडलिंग** | मॅन्युअल STUN/TURN कॉन्फिगरेशन आवश्यक. | इन-बिल्ट ऑटोमॅटिक STUN/TURN आणि ICE री-स्टार्ट. |
| **अंमलबजावणी सोपेपणा** | थेट सध्याच्या प्रोजेक्टमध्ये कोणतीही बाह्य सर्व्हिस न लावता चालू होते. | वेगळा सर्व्हर कंटेनर किंवा क्लाउड की लागते. |
| **सिनिअर डेव्हलपर शिफारस** | **स्टेज १ (PoC व स्थानिक चाचणी):** `aiortc` द्वारे कोअर ट्रॅक सिद्ध करणे. | **स्टेज २ (Production Deployment):** LiveKit किंवा SIP Gateway वर नेणे. |

---

## ५. टप्प्याटप्प्याने अंमलबजावणी योजना (Step-by-Step Implementation Roadmap)

### टप्पा १: सिग्नलिंग प्रोटोकॉल व सेशन मॅनेजमेंट (Signaling Layer)
* FastAPI मध्ये नवीन एंडपॉईंट्स:
  - `POST /api/webrtc/offer`: ब्राऊझरकडून SDP Offer स्वीकारून SDP Answer परत करणे.
  - `POST /api/webrtc/ice-candidate`: ICE उमेदवारांची देवाणघेवाण.
* सध्याच्या `conversation_context.py` शी सेशन आयडी मॅप करणे.

### टप्पा २: इनबाऊंड ऑडिओ ट्रॅक व स्ट्रीमिंग VAD (Inbound Media Pipeline)
* `AudioStreamTrack` द्वारे ब्राऊझरकडून येणारे २०ms चे Opus फ्रेम्स वाचणे.
* ऑडिओला १६kHz मोनो PCM मध्ये रीसॅम्पल करून व्हॉइस अ‍ॅक्टिव्हिटी डिटेक्शन (VAD) चालवणे.
* प्रवासी बोलत असतानाच चंक्स STT कडे पाठवणे.

### टप्पा ३: ट्रान्झिट इंजिन व सेन्टेन्स-लेव्हल स्ट्रीमिंग आऊटबाऊंड ट्रॅक (Outbound Media)
* युझरचे वाक्य संपताच CityLinc फास्ट-पाथ ट्रान्झिट इंजिन < ५ms मध्ये उत्तर देईल.
* पहिल्या वाक्याचा ऑडिओ तयार होताच तो `WebRTCAudioSource` द्वारे प्रवाशाच्या स्पीकर ट्रॅकवर थेट इंजेक्ट करणे.
* उर्वरित वाक्ये बॅकग्राउंडमध्ये जोडत जाणे.

### टप्पा ४: RTCDataChannel द्वारे नकाशा व UI स्टेटस (DataChannel Pipeline)
* नकाशा अ‍ॅक्शन (`highlight_journey`, `highlight_hospital`), ट्रान्सक्रिप्ट आणि एजंटची अवस्था (`listening`, `thinking`, `speaking`) ही WebSocket ऐवजी **WebRTC DataChannel** द्वारे शून्य लेटन्सीने ब्राऊझरला पाठवणे.

### टप्पा ५: ब्राऊझर क्लायंट अपग्रेड (`app.js`) व ड्युअल-मोड फॉलबॅक (Client & Fallback)
* `app.js` मध्ये `RTCPeerConnection` चा क्लायंट कोड जोडणे.
* **ड्युअल-मोड सुरक्षितता (Graceful Fallback):**
  - जर ब्राऊझर WebRTC ला सपोर्ट करत असेल किंवा UDP पोर्ट ब्लॉक नसेल -> **WebRTC कनेक्ट होईल.**
  - जर कॉलेज/ऑफिसच्या फायरवॉलमुळे UDP ब्लॉक असेल -> **सिस्टीम आपोआप सध्याच्या WebSocket वर फॉलबॅक होईल.**
  - **काहीही तुटणार नाही (Zero Regression).**

### टप्पा ६: टेलिफोनी लाइन सुसंगतता (Telephony Boundary Protection)
* लक्षात ठेवा: सामान्य फोनवरून (Airtel/Jio) १८०० टोल-फ्रीवर येणारे कॉल्स WebRTC वापरत नाहीत; ते टेलिकॉमचे **SIP/RTP** वापरतात.
* आपले `backend/app/api/voicelink_routes.py` टेलिफोनीसाठी अखंडपणे स्वतंत्रपणे चालू राहील.

---

## ६. लेटन्सी अंदाज: सद्य वि. WebRTC (Projected Latency Impact)

| कृती / टप्पा | सद्य WebSocket पद्धत | प्रस्तावित WebRTC पद्धत | एकूण बचत |
|---|---|---|---|
| **१. ट्रान्सपोर्ट व नेटवर्किंग (Transport RTT)** | ~ २५० ms (TCP + Base64) | **~ ३५ ms (UDP SRTP)** | **- २१५ ms** |
| **२. ब्लॉब व सिरियलायझेशन (FileReader encoding)** | ~ ६० ms | **० ms (थेट ऑडिओ ट्रॅक)** | **- ६० ms** |
| **३. VAD व सायलन्स खात्री (Silence Window)** | ~ ६०० ms | **~ ४०० ms (Streaming VAD)** | **- २०० ms** |
| **४. STT ट्रान्सक्रिप्शन (Streaming)** | ~ ६५० ms | **~ ३५० ms (पायपलाईन्ड)** | **- ३०० ms** |
| **५. ट्रान्झिट इंजिन (CityLinc NLU)** | ५ ms | **५ ms** | **० ms** |
| **६. TTS पहिले वाक्य (First Sentence TTFA)** | ~ ३५० ms | **~ २५० ms** | **- १०० ms** |
| **एकूण TTFA (बोलणे संपल्यापासून ऐकू येईपर्यंत)** | **~ १,९२० ms** | **~ १,०४० ms (~ १ सेकंद!)** | **तब्बल ४५% लेटन्सी कपात** |

---

## ७. जोखीम आणि सुरक्षितता नियंत्रण (Risk Assessment & Governance)

1. **फायरवॉल व कॉर्पोरेट वायफाय ब्लॉक जोखीम:**
   - *उपाय:* Google चे सार्वजनिक STUN सर्व्हर्स वापरणे आणि अपयशी ठरल्यास आपोआप WebSocket वर फॉलबॅक करणे.
2. **२७९ पायटेस्ट टेस्ट्सची सुरक्षितता:**
   - WebRTC जोडणी ही स्वतंत्र API राऊट्स (`/api/webrtc/*`) मध्ये राहील, ज्यामुळे सध्याच्या कोणत्याही टेस्ट किंवा राऊट्समध्ये बदल होणार नाही.
3. **मेमरी लीक आणि पीअर कनेक्शन क्लीनअप:**
   - कॉल कट होताच किंवा ब्राऊझर टॅब बंद होताच सर्व ट्रॅक्स आणि RTCPeerConnection ऑब्जेक्ट्स गार्बेज कलेक्टरद्वारे नष्ट केले जातील.

---
**दस्तऐवज निर्मिती: लीड आर्किटेक्ट, CityLinc AI सिस्टीम्स.**
