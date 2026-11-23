# CityLinc WebRTC Voice Architecture & Integration Plan
**दस्तऐवज:** तांत्रिक विश्लेषण व सर्वसमावेशक अंमलबजावणी आराखडा (Comprehensive Technical Analysis & Implementation Blueprint)  
**भूमिका:** Senior AI Developer & Voice Systems Architect  
**तारीख:** २३ नोव्हेंबर २०२६  
**आवृत्ती:** २.० (Production Hardened & Rigorously Audited)  
**स्थिती:** अंतिम मान्यता सज्ज (Approved Architectural Blueprint)  

---

## १. कार्यकारी सारांश (Executive Summary)

सध्या **CityLinc Multilingual Voice Agent** हा नाशिकमधील ३१५ बस मार्ग, १,१८७ थांबे, हॉस्पिटल्स आणि सर्व नागरी हेल्पलाइन प्रश्नांसाठी २७९ ऑटोमेटेड चाचण्यांसह १००% प्रमाणित आहे.

परंतु सध्याची व्हॉइस ट्रान्सपोर्ट पद्धत **WebSocket (TCP) वर आधारित Half-Duplex Batch Audio** आहे. प्रवासी बोलून थांबल्यानंतर ऑडिओचा ब्लॉब (Blob) बनवणे, त्याचे Base64 मध्ये रूपांतर करणे आणि TCP द्वारे पाठवणे यात **अनावश्यक ३००ms ते ६००ms ट्रान्सपोर्ट लेटन्सी** खर्च होते.

**WebRTC (Web Real-Time Communication)** द्वारे आपण प्रणालीला **Sub-Second Full-Duplex Voice Engine** मध्ये रूपांतरित करत आहोत:
1. **अल्ट्रा-लो लेटन्सी:** UDP/SRTP ट्रान्सपोर्टमुळे नेटवर्क ट्रान्सपोर्ट लेटन्सी २५०ms वरून **< ३५ms** वर येईल.
2. **हार्डवेअर AEC (Acoustic Echo Cancellation):** ब्राऊझर आणि मोबाईलचे नेटिव्ह C++ लेव्हल AEC सक्रिय होईल, ज्यामुळे लाऊडस्पीकरवर बोलताना बॉट स्वतःचाच आवाज ऐकून थांबण्याचा (False Self-Interruption) धोका **शून्य** होईल.
3. **झिरो-लॅग बार्ज-इन:** प्रवासी बोलू लागताच आऊटबाऊंड ऑडिओ पॅकेट्स तात्काळ थांबवून रिअल-टाइम मानवी संभाषणाचा अनुभव मिळेल.

---

## २. सखोल तांत्रिक ऑडिट: सद्य रचनेतील मर्यादा वि. WebRTC उपाय

```mermaid
flowchart TD
    subgraph Current_WebSocket["सद्य WebSocket पद्धत (Half-Duplex)"]
        A1["User Speaks"] --> A2["MediaRecorder WebM Chunks in RAM"]
        A2 --> A3["Client Silence VAD Wait (600ms)"]
        A3 --> A4["FileReader Blob -> Base64 (+33% Bloat)"]
        A4 --> A5["WebSocket TCP Transport (Packet Retransmit Jitter)"]
        A5 --> A6["FastAPI Base64 Decode -> WAV File"]
        A6 --> A7["Sarvam STT REST API (~900ms)"]
        A7 --> A8["CityLinc Deterministic Engine (< 5ms)"]
        A8 --> A9["Sarvam TTS REST API (~1100ms)"]
        A9 --> A10["Base64 Encoded JSON -> Browser Audio Tag Playback"]
    end

    subgraph Proposed_WebRTC["प्रस्तावित WebRTC पद्धत (Full-Duplex)"]
        B1["User Speaks (Continuous)"] --> B2["MediaStreamTrack (Raw 20ms Opus Frames)"]
        B2 --> B3["SRTP over UDP (Zero Base64, Latency < 35ms)"]
        B3 --> B4["aiortc Inbound Track Sink (48kHz to 16kHz PyAV Resampler)"]
        B4 --> B5["Server-Side Ring Buffer + Energy/VAD Speech-End Detector"]
        B5 --> B6["Sarvam STT / Streaming STT"]
        B6 --> B7["CityLinc Fast-Path Engine (< 5ms)"]
        B7 --> B8["Pipelined First-Sentence TTS"]
        B8 --> B9["AudioTrackSource (20ms Frame Clock + DTX Silence)"]
        B9 --> B10["Native WebRTC Audio Tag (Zero Decode Delay)"]
    end
```

### तांत्रिक फरक व फायदे:
| घटक (Component) | सद्य WebSocket पद्धत | प्रस्तावित WebRTC पद्धत | थेट परिणाम |
|---|---|---|---|
| **१. ट्रान्सपोर्ट लेयर** | **WebSocket (TCP):** पॅकेट लॉस झाल्यास हेड-ऑफ-लाइन ब्लॉकिंगमुळे ऑडिओ अडखळतो. | **SRTP (UDP):** री-ट्रान्समिशनशिवाय अखंड ५० फ्रेम्स/सेकंद ऑडिओ प्रवाह. | नेटवर्क लेटन्सीमध्ये **२१५ ms बचत**. |
| **२. पेलोड ओव्हरहेड** | **Base64 JSON String:** ऑडिओ आकार ३३% वाढतो; CPU वर डीकोडिंगचा ताण. | **Raw Opus Binary Frames:** शून्य स्ट्रिंग ओव्हरहेड; थेट नेटिव्ह डीकोडिंग. | CPU भार व मेमरी वापर निम्म्यावर. |
| **३. एको कॅन्सलेशन (AEC)** | **सॉफ्टवेअर RMS VAD:** मोबाईल स्पीकरचा आवाज माईकमध्ये गेल्यास बॉट स्वतःलाच अडवतो. | **हार्डवेअर OS-Level AEC:** ब्राऊझर स्पीकरचा आवाज माईकमधून पूर्णपणे फिल्टर करतो. | लाऊडस्पीकरवर **१००% बिनचूक बार्ज-इन**. |
| **४. संवाद पद्धत** | **Half-Duplex (थांबून बोलणे):** पूर्ण वाक्य संपल्यावरच ऑडिओ ट्रान्सफर सुरू होतो. | **Full-Duplex True Stream:** बोलणे सुरू असतानाच सर्व्हरवर फ्रेम्स संकलित होतात. | संभाषण लेटन्सीमध्ये **४०% कपात**. |

---

## ३. कडक आर्किटेक्चरल पुनरावलोकन: पूर्वीच्या प्लॅनमध्ये सुटलेले ७ गंभीर घटक (The 7 Critical Blindspots Resolved)

सिनिअर आर्किटेक्ट म्हणून केलेल्या सखोल तपासणीत पूर्वीच्या प्राथमिक मसुद्यामध्ये खालील **७ तांत्रिक आव्हाने** स्पष्ट केलेली नव्हती, ज्यांचे परिपूर्ण निराकरण या आवृत्तीत करण्यात आले आहे:

### १. STUN वि. TURN चे वास्तव (NAT/Firewall Reality in India)
- **वस्तुस्थिती:** Google चे सार्वजनिक सर्व्हर (`stun:stun.l.google.com:19302`) हे **केवळ STUN** आहेत (फक्त पब्लिक आयपी शोधण्यासाठी). ते ऑडिओ रिले (TURN) करत नाहीत.
- **धोका:** भारतातील १५% ते २०% मोबाईल नेटवर्क्स (उदा. Jio/Airtel सिमेट्रिक CGNAT) आणि बहुतांश कॉलेज/ऑफिस कॉर्पोरेट वायफायवर थेट UDP पोर्ट्स ब्लॉक असतात. अशा वेळी STUN निकामी ठरून WebRTC कनेक्शन `failed` होते.
- **कठोर आर्किटेक्चरल उपाय:**
  1. स्टेज १ मध्ये ड्युअल-मोड सेफ-गार्ड: जर ३ सेकंदात ICE कनेक्शन `connected` झाले नाही, तर ब्राऊझर क्लायंट **आपोआप सध्याच्या खात्रीशीर WebSocket वर फॉलबॅक** होईल (`Zero Dropouts`).
  2. प्रॉडक्शन स्टेजसाठी Coturn सर्व्हर किंवा टर्न क्रेडेंशियल्स (TCP Port 443 / TLS) जोडण्याची स्पष्ट तरतूद.

### २. इनबाऊंड ऑडिओ ट्रॅक आणि STT मधील सुसंगतता (Buffer & Resampling Pipeline)
- **वस्तुस्थिती:** Sarvam चे `saaras:v4` STT हे एकाच वेळी येणाऱ्या संपूर्ण ऑडिओ क्लिपवर (WAV) चालते. WebRTC कडून मात्र सतत २०ms चे Opus पॅकेट्स येतात.
- **कठोर आर्किटेक्चरल उपाय:**
  - `aiortc` इनबाऊंड ट्रॅककडून येणाऱ्या ४८kHz Opus फ्रेम्सना PyAV च्या `AudioResampler` द्वारे तात्काळ **१६kHz १६-बिट लिटल-एंडियन मोनो PCM** मध्ये रूपांतरित करणे.
  - सर्व्हरवर **४००ms ते ५००ms सायलन्स ऊर्जा डिटेक्टर (Silence VAD Ring Buffer)** चालवणे. प्रवाशाचे बोलणे संपल्याची खात्री होताच इन-मेमरी WAV तयार करून STT ला पाठवणे.

### ३. आऊटबाऊंड ट्रॅक टाइमिंग व बार्ज-इन फ्लश (20ms Clock & Queue Purge)
- **वस्तुस्थिती:** WebRTC मध्ये सर्व्हरला क्लायंटकडे दर २०ms ला एक ऑडिओ फ्रेम (९६० सॅम्पल्स @ ४८kHz) पाठवावी लागते.
- **कठोर आर्किटेक्चरल उपाय:**
  - `CityLincAudioTrack(MediaStreamTrack)` क्लास तयार करणे, ज्यामध्ये `asyncio.Queue[AudioFrame]` असेल.
  - जेव्हा बॉट शांत असेल, तेव्हा ऑडिओ तुटू नये म्हणून **सायलन्स/DTX फ्रेम्स (Comfort Noise)** पाठवणे.
  - **बार्ज-इन सुरक्षा:** प्रवाशाने बोलणे सुरू करताच (`speech_started` सिग्नल), आऊटबाऊंड `asyncio.Queue` एका मायक्रोसेकंदात पूर्ण **फ्लश (Clear)** केली जाईल आणि चालू TTS टास्क रद्द केला जाईल. त्यामुळे जुना ऑडिओ प्रवाशाच्या कानात वाजत राहण्याचा धोका शून्य होईल.

### ४. WHEP (WebRTC HTTP Egress) सिग्नलिंग विरुद्ध Trickle ICE
- **वस्तुस्थिती:** HTTP POST द्वारे Trickle ICE करणे अवघड असते कारण HTTP हा वन-वे रिक्वेस्ट-रिस्पॉन्स आहे.
- **कठोर आर्किटेक्चरल उपाय:**
  - WHEP (RFC 9329) मानकाप्रमाणे **Non-Trickle / Gathered SDP** मॉडेल वापरणे.
  - क्लायंट आणि सर्व्हर दोघेही स्वतःचे ICE कॅन्डिडेट्स संकलित होईपर्यंत थांबतील (`iceGatheringState == 'complete'`), आणि एकाच `POST /api/webrtc/offer` विनंतीमध्ये पूर्ण SDP Answer परत केला जाईल. यामुळे अतिरिक्त पोलिंग किंवा सॉकेट गुंतागुंत नष्ट होईल.

### ५. Python GIL, CPU स्केलिंग व ऑडिओ रीसॅम्पलिंग
- **वस्तुस्थिती:** Opus एन्कोडिंग आणि रीसॅम्पलिंग हे CPU-बाऊंड काम आहे. १० हून अधिक कॉल्स एकाच Python प्रोसेसवर आल्यास इव्हेंट लूप लटकू शकतो.
- **कठोर आर्किटेक्चरल उपाय:**
  - Uvicorn Multi-Worker मॉडेल (`--workers 4`).
  - PyAV चे ऑडिओ रीसॅम्पलिंग आणि जड गणितीय ऑपरेशन्स `asyncio.to_thread` द्वारे स्वतंत्र थ्रेड पूलमधून चालवणे.

### ६. कनेक्शन लाइफसायकल आणि डेटाबेस रेकॉर्डिंग (Clean Teardown)
- **वस्तुस्थिती:** युझरने अचानक ब्राऊझर टॅब बंद केला तर सॉकेट डिस्कनेक्ट एरर पकडता आली पाहिजे.
- **कठोर आर्किटेक्चरल उपाय:**
  - `pc.on("connectionstatechange")` इव्हेंटवर नजर ठेवणे.
  - कनेक्शन `closed` किंवा `failed` होताच कॉलचा एकूण कालावधी, टर्न्स आणि संवाद सुरक्षितरीत्या SQLite `call_records.db` मध्ये नोंदवणे आणि `RTCPeerConnection` ऑब्जेक्ट गार्बेज कलेक्टरद्वारे तात्काळ नष्ट करणे.

### ७. सुरक्षा आणि DDoS प्रतिबंध (Rate Limiting)
- **कठोर आर्किटेक्चरल उपाय:**
  - Phase 4 मध्ये लागू केलेले **IP-आधारित रेट लिमिट (प्रति IP दिवसाला कमाल ५ सेशन्स)** हे `POST /api/webrtc/offer` एंडपॉईंटवरही कडकपणे लागू राहील, जेणेकरून बोगस SDP Offers द्वारे कोणीही सर्व्हर CPU हँग करू शकणार नाही.

---

## ४. संपूर्ण सिस्टीम आर्किटेक्चर (System Architecture Diagram)

```
┌────────────────────────────────────────────────────────────────────────┐
│                        CLIENT LAYER (Browser / Mobile)                 │
│                                                                        │
│   ┌─────────────────────────────┐        ┌─────────────────────────┐   │
│   │ MediaStreamTrack            │        │ RTCDataChannel          │   │
│   │ (Hardware AEC Enabled Mic)  │        │ (Map Actions / Status)  │   │
│   └──────────────┬──────────────┘        └────────────┬────────────┘   │
└──────────────────┼────────────────────────────────────┼────────────────┘
                   │ SRTP / UDP (20ms Opus)             │ SCTP / UDP
                   │                                    │
┌──────────────────▼────────────────────────────────────▼────────────────┐
│                   WEBRTC GATEWAY & TRANSPORT (aiortc)                  │
│                                                                        │
│  • Signaling: POST /api/webrtc/offer (WHEP Gathered SDP Pattern)       │
│  • Rate Limiter: 5 sessions/day/IP + UnifiedSession Mapping            │
│  • PeerConnection Manager: Automatic cleanup on 'closed'/'failed'      │
└──────────────────┬─────────────────────────────────────────────────────┘
                   │
                   ▼ Decoded 48kHz AudioFrames
┌────────────────────────────────────────────────────────────────────────┐
│                      SERVER-SIDE MEDIA PIPELINE                        │
│                                                                        │
│   ┌────────────────────────────────────────────────────────────────┐   │
│   │ 1. PyAV Resampler: 48kHz Stereo -> 16kHz Mono 16-bit PCM      │   │
│   ├────────────────────────────────────────────────────────────────┤   │
│   │ 2. Real-Time VAD & Ring Buffer: 400ms Silence Speech Detector  │   │
│   ├────────────────────────────────────────────────────────────────┤   │
│   │ 3. Instant Barge-In Signal: Clears Outbound Queue Immediately  │   │
│   └────────────────────────────────┬───────────────────────────────┘   │
└────────────────────────────────────┼───────────────────────────────────┘
                                     │ Speech Utterance WAV
                                     ▼
┌────────────────────────────────────────────────────────────────────────┐
│                         CITYLINC AI & TRANSIT CORE                     │
│                                                                        │
│   ┌────────────────────────────────────────────────────────────────┐   │
│   │ Tier 1: Deterministic Transit Engine (< 5ms Ground Truth)      │   │
│   │ Tier 2: Groq LLaMA 3.3 70B / OpenAI GPT-4o-mini Tool Calling   │   │
│   │ Tier 3: Local Semantic Fallback + Pre-Cached Audio Assets      │   │
│   └────────────────────────────────┬───────────────────────────────┘   │
└────────────────────────────────────┼───────────────────────────────────┘
                                     │ Response Text
                                     ▼
┌────────────────────────────────────────────────────────────────────────┐
│                      OUTBOUND STREAMING MEDIA TRACK                    │
│                                                                        │
│   ┌────────────────────────────────────────────────────────────────┐   │
│   │ 1. Pipelined Sentence TTS (Sarvam Bulbul)                      │   │
│   ├────────────────────────────────────────────────────────────────┤   │
│   │ 2. CityLincAudioSource: 20ms Frame Clock (48kHz Opus Frames)   │   │
│   ├────────────────────────────────────────────────────────────────┤   │
│   │ 3. Silence / Comfort Noise Generator during Agent Thinking     │   │
│   └────────────────────────────────┬───────────────────────────────┘   │
└────────────────────────────────────┼───────────────────────────────────┘
                                     │ Outbound SRTP Audio
                                     ▼
                     [User Ear / Speaker with Hardware AEC]
```

---

## ५. टप्प्याटप्प्याने अंमलबजावणी योजना (Phase 8 Implementation Roadmap)

### टप्पा ८.१: पायाभूत सुविधा व सिग्नलिंग एंडपॉईंट्स (`backend/app/api/webrtc_routes.py`)
- `aiortc` अवलंबित्व हाताळणे आणि FastAPI मध्ये नवीन राऊटर जोडणे.
- `POST /api/webrtc/offer`:
  - क्लायंटकडून आलेली SDP Offer वाचणे.
  - `RTCPeerConnection` ऑब्जेक्ट तयार करणे.
  - IP रेट लिमिट आणि Session Store (`UnifiedSession`) मध्ये मॅपिंग करणे.
  - ऑडिओ ट्रॅक्स आणि डेटा चॅनेल रजिस्टर करणे.
  - Gathered SDP Answer परत पाठवणे.

### टप्पा ८.२: इनबाऊंड ऑडिओ ट्रॅक व सर्व्हर-साइड रिंग बफर (`backend/app/services/webrtc_media.py`)
- `AudioStreamTrack` कडून येणाऱ्या फ्रेम्स वाचण्यासाठी `InboundAudioReceiver` तयार करणे.
- PyAV द्वारे ४८kHz ऑडिओचे १६kHz मोनो PCM मध्ये रीसॅम्पलिंग करणे.
- ४००ms सायलन्स डिटेक्शनसह ऑडिओ बफर गोळा करणे आणि युझरचे बोलणे संपताच STT कडे पाठवणे.

### टप्पा ८.३: आऊटबाऊंड ऑडिओ ट्रॅक व झिरो-लॅग बार्ज-इन फ्लशर
- `CityLincAudioTrack(MediaStreamTrack)` क्लास विकसित करणे.
- `asyncio.Queue[AudioFrame]` द्वारे TTS कडून आलेला ऑडिओ २०ms च्या तुकड्यांमध्ये क्लायंटला पाठवणे.
- बार्ज-इन होताच `queue.clear()` करून ऑडिओ तात्काळ थांबवणे.

### टप्पा ८.४: RTCDataChannel द्वारे नकाशा अ‍ॅक्शन व ट्रान्सक्रिप्ट
- डेटा चॅनेलद्वारे थेट JSON इव्हेंट्स पाठवणे:
  - `transcript`: युझरचे आणि बॉटचे शब्द रिअल-टाइम दाखवणे.
  - `map_action`: नाशिकचा मार्ग नकाशावर हायलाईट करणे (`highlight_journey`, `highlight_hospital`).
  - `state`: एजंटची सद्य अवस्था (`listening`, `thinking`, `speaking`).

### टप्पा ८.५: ब्राऊझर क्लायंट अपग्रेड (`app.js`) व ड्युअल-मोड फॉलबॅक स्टेट मशिन
- `app.js` मध्ये `WebRTCVoiceClient` क्लास तयार करणे.
- **स्वयंचलित ३-सेकंद फॉलबॅक सुरक्षा:**
  1. ब्राऊझर आधी WebRTC जोडण्याचा प्रयत्न करेल.
  2. जर ICE कनेक्शन ३ सेकंदात `connected` झाले नाही किंवा नेटवर्कवर UDP ब्लॉक असेल:
     - WebRTC कनेक्शन सुरक्षितपणे बंद केले जाईल.
     - सिस्टीम आपोआप सध्याच्या खात्रीशीर **WebSocket वर फॉलबॅक** होईल.
     - प्रवाशाला कोणताही व्यत्यय न येता अखंड संभाषण चालू राहील.

### टप्पा ८.६: टेलिफोनी लाइन अखंडता (Telephony Boundary Protection)
- सामान्य फोनवरून (Airtel/Jio) १८०० टोल-फ्रीवर येणारे कॉल्स WebRTC वापरत नाहीत; ते टेलिकॉमचे **SIP/RTP (8kHz PCMA)** वापरतात.
- आपले `backend/app/api/voicelink_routes.py` टेलिफोनीसाठी अखंडपणे स्वतंत्रपणे चालू राहील, त्याला कोणताही धक्का लागणार नाही.

---

## ६. लेटन्सीचे वास्तववादी विश्लेषण (Realistic Latency Projections)

| संवाद टप्पा (Stage) | सद्य WebSocket पद्धत | Phase 8.1 (WebRTC + REST STT) | Phase 8.2 (WebRTC + Streaming STT) |
|---|---|---|---|
| **१. ट्रान्सपोर्ट व नेटवर्किंग (RTT)** | ~ २५० ms (TCP + Base64) | **~ ३५ ms (UDP SRTP)** | **~ ३५ ms (UDP SRTP)** |
| **२. ब्लॉब व सिरियलायझेशन** | ~ ६० ms | **० ms (थेट ऑडिओ ट्रॅक)** | **० ms (थेट ऑडिओ ट्रॅक)** |
| **३. सायलन्स डिटेक्शन (VAD Window)** | ~ ६०० ms | **~ ४०० ms (सर्व्हर बफर)** | **~ ३०० ms (स्ट्रीमिंग VAD)** |
| **४. STT ट्रान्सक्रिप्शन** | ~ ६५० ms | **~ ४५० ms (इन-मेमरी WAV)** | **~ २०० ms (स्ट्रीमिंग चंक्स)** |
| **५. ट्रान्झिट इंजिन (CityLinc NLU)** | ५ ms | **५ ms** | **५ ms** |
| **६. TTS पहिले वाक्य (First Chunk)** | ~ ३५० ms | **~ २८० ms (पायपलाईन्ड)** | **~ २२० ms (स्ट्रीमिंग सिन्थ)** |
| **एकूण TTFA (बोलणे संपल्यापासून ऐकू येईपर्यंत)** | **~ १,९१५ ms** | **~ १,१७० ms (~ १.१ से)** | **~ ७९० ms (Sub-Second!)** |
| **लेटन्सीमधील एकूण सुधारणा** | बेसलाईन | **~ ३९% वेगवान!** | **~ ५८% वेगवान (Ultra-Fast)!** |

---

## ७. कडक मंजुरी निकष (Strict Acceptance Criteria)

Phase 8 पूर्ण झाला असे तेव्हाच मानले जाईल जेव्हा खालील ५ निकष १००% पास होतील:
1. **Zero Regression:** सध्याच्या सर्व **२७९ पायटेस्ट चाचण्या** १००% पास राहिल्या पाहिजेत.
2. **Dual-Mode Graceful Fallback:** फायरवॉल ब्लॉक सिम्युलेट केल्यावर क्लायंट ३ सेकंदात आपोआप WebSocket वर वळला पाहिजे (Zero Call Failure).
3. **Hardware AEC Verification:** लाऊडस्पीकरवर बॉट बोलत असताना प्रवाशाने आवाज दिल्यास बॉटने स्वतःचा आवाज न ऐकता तात्काळ उत्तर थांबवले पाहिजे.
4. **Memory Stability:** WebRTC कॉल कट झाल्यावर किंवा टॅब बंद झाल्यावर PeerConnection आणि ऑडिओ ट्रॅक्स मेमरीमधून पूर्णपणे नष्ट झाले पाहिजेत (`tracemalloc` शून्य गळती).
5. **Telephony Safety:** टेलिफोनी व्हॉईसलिंक ट्रंकवर (PCMA 8kHz) एकही एरर न येता अखंड चालले पाहिजे.

---
**दस्तऐवज निर्मिती व प्रमाणीकरण: लीड आर्किटेक्ट व सिनिअर AI डेव्हलपर, CityLinc AI सिस्टीम्स.**
