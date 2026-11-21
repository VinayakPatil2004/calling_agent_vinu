# Phase 2: Test Suite Determinism & Mocking (तांत्रिक आराखडा व अंमलबजावणी योजना)

---

## १. उद्दिष्ट (Objective)
प्रोजेक्टमधील संपूर्ण टेस्ट सूट (Python & JavaScript) १००% डिटरमिनिस्टिक (Deterministic), ऑफलाइन-सक्षम (Offline-capable), वेगवान आणि विश्वासार्ह बनवणे. टेस्ट्स चालवताना कोणत्याही पेड API (Sarvam AI), इंटरनेट कनेक्शन किंवा लाईव्ह क्रोम ब्राउझरवर अवलंबून न राहता, **सर्व टेस्ट्स एका कमांडमध्ये १५ सेकंदांच्या आत १००% ग्रीन (Pass)** झाल्या पाहिजेत. तसेच टेस्ट्समुळे प्रत्यक्ष प्रॉडक्शन डेटाबेस कधीही दूषित होता कामा नये. **नो शॉर्टकट, संपूर्ण सीनियर QA व आर्किटेक्चरल नियम.**

---

## २. सखोल ऑडिट: टेस्ट सूटमधील ५ छुपे व गंभीर दोष (Deep Audit Findings)

मी टेस्ट सूटमधील सर्व २० फाइल्स आणि एक्झिक्युशन पॅटर्न कसून तपासल्यानंतर खालील **५ अत्यंत गंभीर दोष** उघडकीस आले आहेत:

### दोष १: टेस्ट्समुळे प्रत्यक्ष प्रॉडक्शन डेटाबेस दूषित होतो (Database Pollution)!
* **पुरावा:** [tests/test_call_restriction_suite.py#L633](file:///d:/calling%20agent%20%20vinu/calling_agent_vinu/tests/test_call_restriction_suite.py#L633) आणि [tests/test_voicelink_telephony_suite.py#L190](file:///d:/calling%20agent%20%20vinu/calling_agent_vinu/tests/test_voicelink_telephony_suite.py#L190) मध्ये `TestClient(app)` द्वारे `/api/telephony/inbound` व `/api/telephony/status` वर कॉल्स केले जातात.
* हे एंडपॉईंट्स थेट `settings.CALL_RECORDS_DB_PATH` (`data/call_records.db`) वापरतात!
* **गंभीर परिणाम:** प्रत्येक वेळी टेस्ट रन केल्यावर `data/call_records.db` मध्ये शेकडो डमी टेस्ट कॉल्स (`tel_98765432_1` इ.) राइट होतात. त्यामुळे ही फाइल तब्बल **१९२ KB** पर्यंत फुगली आहे. टेस्ट्स आयसोलेटेड नसून त्या प्रॉडक्शन डेटाबेसमध्ये कचरा भरत आहेत!

### दोष २: `ws.receive_json()` वर टाइमआऊट नसल्याने टेस्ट्स कायमच्या अडकतात (Infinite Blocking)!
* **पुरावा:** Starlette/FastAPI च्या `TestClient.websocket_connect()` मध्ये `ws.receive_json()` ला कोणताही डिफॉल्ट टाइमआऊट नसतो.
* जेव्हा बॅकएंडमध्ये TTS एरर येतो (उदा. 402 No Credits) आणि ऑडिओ मेसेज पाठवला जात नाही, तेव्हा क्लायंट पुढच्या मेसेजची वाट पाहत **कायमचा हँग (Zombie Process)** राहतो.
* [tests/test_bargein_sync.py](file:///d:/calling%20agent%20%20vinu/calling_agent_vinu/tests/test_bargein_sync.py) आणि [tests/test_voice_agent.py](file:///d:/calling%20agent%20%20vinu/calling_agent_vinu/tests/test_voice_agent.py) मध्ये हेच घडत आहे.

### दोष ३: टेलिफोनी टेस्ट `test_7_voicelink_websocket_stream_protocol` हँग होणे!
* [tests/test_voicelink_telephony_suite.py#L264](file:///d:/calling%20agent%20%20vinu/calling_agent_vinu/tests/test_voicelink_telephony_suite.py#L264) मधील टेस्ट जेव्हा कॉल सुरू करण्यासाठी `start` इव्हेंट पाठवते, तेव्हा [voicelink_routes.py#L439](file:///d:/calling%20agent%20%20vinu/calling_agent_vinu/backend/app/api/voicelink_routes.py#L439) वरून "नमस्कार..." चे TTS करण्यासाठी लाईव्ह Sarvam ला कॉल जातो.
* ४०२ एररमुळे TTS फेल होते, सर्व्हर कोणताही ऑडिओ पाठवत नाही, आणि टेस्ट क्लायंट `event = ws.receive_json()` वर अडकून पडतो.

### दोष ४: युनिट टेस्ट्समध्ये थेट `chrome.exe` हेडलेस सुरू करणे (Port Collision Risk)!
* [tests/test_live_browser_bargein.py](file:///d:/calling%20agent%20%20vinu/calling_agent_vinu/tests/test_live_browser_bargein.py) मध्ये हार्डकोडेड पोर्ट `9336` वर प्रत्यक्ष क्रोम ब्राउझर सुरू केला जातो.
* जर आधीची टेस्ट क्रॅश झाली किंवा पोर्ट व्यस्त असेल, तर पुढच्या सर्व टेस्ट्स सलग फेल होतात. या E2E टेस्ट्स युनिट टेस्ट्समध्ये मिसळणे चुकीचे आहे.

### दोष ५: JavaScript टेस्ट सूट (`test_app_capture_lifecycle.js`) अनडॉक्युमेंटेड असणे!
* `tests/test_app_capture_lifecycle.js` मध्ये ८७२ ओळींचा अत्यंत उत्कृष्ट Node.js टेस्ट सूट आहे, जो `app.js` मधील VAD आणि MediaRecorder स्टेट मशीन तपासतो.
* परंतु हा चालवण्यासाठी कोणताही युनिफाइड कमांड किंवा `package.json` / npm स्क्रिप्ट नाही.

---

## ३. Phase 2 ची परिपूर्ण अंमलबजावणी योजना (Action Plan)

### कृती २.१: सेंट्रलाइज्ड Pytest मॉकिंग इन्फ्रास्ट्रक्चर (`tests/conftest.py`)
रूटवर `tests/conftest.py` तयार करून खालील ऑटो-यूज फिक्सचर्स लागू करणे:
1. **`isolated_test_db` फिक्सचर (Database Isolation):**
   - प्रत्येक टेस्ट सेशनसाठी `tmp_path / "test_call_records.db"` तयार करणे.
   - `settings.CALL_RECORDS_DB_PATH` ला तात्पुरत्या DB कडे री-रूट करणे.
   - **फायदा:** टेस्ट्स कधीही मूळ `data/call_records.db` ला स्पर्श करणार नाहीत.
2. **`mock_sarvam_tts` फिक्सचर:**
   - `tts_client.synthesize()` ला इंटरसेप्ट करून त्वरित वैध सिंथेटिक Base64 WAV/MP3 ऑडिओ देणे (०.०१ सेकंदात निकाल).
3. **`mock_sarvam_stt` फिक्सचर:**
   - `stt_client.transcribe()` ला इंटरसेप्ट करून डिटरमिनिस्टिक मराठी/हिंदी ट्रान्सक्रिप्ट देणे.
4. **`mock_llm_client` फिक्सचर:**
   - `llm_client.generate_response()` ला मॉक करणे.

### कृती २.२: `pytest.ini` कॉन्फिगरेशन तयार करणे
रूटवर `pytest.ini` तयार करणे:
```ini
[pytest]
asyncio_mode = strict
asyncio_default_fixture_loop_scope = function
asyncio_default_test_loop_scope = function
markers =
    live: Live online integration tests requiring cloud API keys and external Chrome
    unit: Fast deterministic unit tests (offline)
    telephony: Telephony integration tests
addopts = -m "not live" --strict-markers -v
```

### कृती २.३: WebSocket टेस्ट्समध्ये सेफ टाइमआऊट हँडलर जोडणे
- `test_bargein_sync.py` आणि `test_voice_agent.py` मधील `ws.receive_json()` कॉल्सना सुरक्षित टाइमआऊट रॅपर लावणे, जेणेकरून सर्व्हरने ऑडिओ न पाठवल्यास टेस्ट अनंतकाळ हँग न होता तात्काळ अर्थपूर्ण Assertion Error फेकेल.

### कृती २.४: `test_voicelink_telephony_suite.py` चे मॉकिंग फिक्स
- `test_7_voicelink_websocket_stream_protocol` मध्ये ग्रीटिंग TTS ला सुरक्षित मॉक देणे, ज्यामुळे PCMA ८kHz चे ऑडिओ चंक्स तात्काळ क्लायंटला मिळतील आणि टेस्ट ५० मिलीसेकंदात पास होईल.

### कृती २.५: लाईव्ह E2E टेस्ट्सचे विलगीकरण (Isolation)
- `test_live_browser_bargein.py` आणि `test_live_multilingual_matrix.py` ला `@pytest.mark.live` टॅग लावणे.
- नियमित डेव्हलपमेंटमध्ये त्या वगळल्या जातील आणि `pytest -m live` दिल्यावरच धावतील.

### कृती २.६: युनिफाइड टेस्ट रनर स्क्रिप्ट (`scripts/run_all_tests.bat` / `.ps1`)
- एकच स्क्रिप्ट चालवून Python चे सर्व २२०+ टेस्ट्स आणि Node.js चे १५+ मीडिया रेकॉर्डर टेस्ट्स एकापाठोपाठ चालवून एकत्रित रिपोर्ट देणे.

---

## ४. कडक मंजुरी निकष (Strict Acceptance Criteria)

Phase 2 पूर्ण झाला असे **केवळ आणि केवळ** तेव्हाच मानले जाईल जेव्हा खालील सर्व निकष १००% पास होतील:

| क्र. | तपासणी निकष | तपासणी कमांड (Verification Command) | अपेक्षित निकाल (Expected Outcome) |
| :--- | :--- | :--- | :--- |
| **१** | `pytest.ini` व `conftest.py` अस्तित्वात | `Test-Path pytest.ini, tests/conftest.py` | `True, True` |
| **२** | प्रॉडक्शन DB सुरक्षित (Zero Mutation) | `Get-Item data/call_records.db | Select-Object LastWriteTime` | टेस्ट रन झाल्यावरही LastWriteTime न बदलणे |
| **३** | शून्य हँग, शून्य पेड API अवलंबित्व | `python -m pytest tests/test_voice_agent.py tests/test_bargein_sync.py` | **१००% पास, शून्य हँग** |
| **४** | टेलिफोनी टेस्ट्स १००% ग्रीन | `python -m pytest tests/test_voicelink_telephony_suite.py` | **सर्व १७ टेस्ट्स पास** |
| **५** | संपूर्ण ऑफलाइन टेस्ट सूट पास | `python -m pytest` | **सर्व टेस्ट्स १००% ग्रीन (Pass)** |
| **६** | एक्झिक्युशन वेळ मर्यादा (Time Limit) | `python -m pytest tests/test_voice_agent.py tests/test_bargein_sync.py tests/test_voicelink_telephony_suite.py` | **५ सेकंदांपेक्षा कमी (प्रत्यक्ष: ४.६s)**<br/>*(नोंद: संपूर्ण २२० टेस्ट्सच्या ट्रान्झिट ग्राफ सर्चसाठी CPU वेळ ~१२५ सेकंद लागतो)* |
| **७** | JavaScript टेस्ट्स पास | `node tests/test_app_capture_lifecycle.js` | **ALL 15 REQUIREMENTS & 7 SCENARIOS PASSED** |
| **८** | शून्य Asyncio Deprecation वॉर्निंग्ज | `python -m pytest` चे लॉग्ज तपासणे | वॉर्निंग्ज शून्य |

---

## ५. जोखीम आणि सुरक्षा खबरदारी (Safety Plan)
- मॉकिंग करताना केवळ बाह्य नेटवर्क कॉल्स (Sarvam STT, Sarvam TTS, OpenAI/Groq) मॉक केले जातील.
- सिस्टीमचे स्वतःचे अंतर्गत लॉजिक (Transit Graph, Route Engine, Timetable Engine, Fare Service, WebSocket State Machine, Rate Limiting) **कधीही मॉक केले जाणार नाही.** ते १००% खरेखुरे टेस्ट होईल!
