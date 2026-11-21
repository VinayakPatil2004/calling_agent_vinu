# Phase 4: Scalable Session & State Engine (तांत्रिक आराखडा व अंमलबजावणी योजना)

---

## १. उद्दिष्ट (Objective)
प्रोजेक्टमधील सेशन (Session) आणि स्टेट (State) मॅनेजमेंट मेमरी-लीक-प्रूफ (Memory-Leak-Proof), मल्टी-वर्कर सुरक्षित (Multi-Worker Safe), आणि स्केलेबल (Scalable) बनवणे. इन-मेमरी डिक्शनरीजमधील अनियंत्रित डेटा साठा नष्ट करणे, सेशन्ससाठी **स्वयंचलित TTL (Time-To-Live) गार्बेज कलेक्शन** लागू करणे, समांतर चालणाऱ्या दोन वेगवेगळ्या सेशन इंजिन्सचे **युनिफाइड सेशन आर्किटेक्चर (Unified Session Engine)** मध्ये एकत्रीकरण करणे, आणि वेब ब्राउझरवरील अनामिक युझर्सकडून होणारा API चा अनियंत्रित गैरवापर (Abuse/Quota Burn) रोखणे. **नो शॉर्टकट, संपूर्ण सिनिअर सिस्टीम डिझाइन नियम.**

---

## २. सखोल ऑडिट: स्टेट मॅनेजमेंटमधील ६ गंभीर त्रुटी (Deep Audit Findings)

माझ्या सखोल कोड ऑडिटमध्ये खालील **६ अत्यंत गंभीर आर्किटेक्चरल दोष** उघडकीस आले आहेत:

### दोष १: अनामिक वेब युझर्सवर कोणतेही बंधन नाही (Anonymous Web Quota Burn)!
* **पुरावा:** [backend/app/api/websocket_routes.py#L82](file:///d:/calling%20agent%20%20vinu/calling_agent_vinu/backend/app/api/websocket_routes.py#L82)
  ```python
  caller_phone = websocket.query_params.get("caller_id") or websocket.query_params.get("phone") ...
  if caller_phone:
      # कॉल मर्यादा आणि १८० सेकंद एनफोर्समेंट
  ```
* **गंभीर सुरक्षा त्रुटी:** जर युझर वेब ब्राउझरवरून आला (जिथे फोन नंबर नसतो), तर **कोणतेही रेट लिमिट किंवा टाइम मर्यादा लागत नाही!**
* **परिणाम:** कोणीही ब्राउझरच्या १० टॅब्स उघडून किंवा साधा बॉट लावून तुमचे सर्व Sarvam AI क्रेडिट्स ५ मिनिटांत फस्त करू शकतो. वेब युझर्ससाठी IP-आधारित किंवा क्लायंट-सेशन मर्यादा अस्तित्वातच नाही!

### दोष २: इन-मेमरी डिक्शनरीमुळे Uvicorn Multi-Worker मोड पूर्णपणे निकामी!
* **पुरावा:** 
  - [backend/app/orchestrator/conversation_manager.py#L85](file:///d:/calling%20agent%20%20vinu/calling_agent_vinu/backend/app/orchestrator/conversation_manager.py#L85) -> `self.sessions: Dict[str, ConversationSession] = {}`
  - [backend/app/services/conversation_context.py#L90](file:///d:/calling%20agent%20%20vinu/calling_agent_vinu/backend/app/services/conversation_context.py#L90) -> `self.sessions: Dict[str, SessionTransitContext] = {}`
* **इंजिनिअरिंग वास्तव:** प्रॉडक्शनमध्ये Uvicorn जेव्हा मल्टिपल वर्कर्ससह चालवले जाते (`uvicorn --workers 4`), तेव्हा प्रत्येक वर्करची स्वतःची **स्वतंत्र खाजगी RAM (Isolated Process Heap)** असते.
* **परिणाम:** जर युझरचा इनबाउंड टेलिफोनी कॉल वर्कर १ वर आला, त्याचा स्टेटस वेबहूक वर्कर २ वर गेला, आणि ऑडिओ स्ट्रीम वर्कर ३ वर गेली, तर वर्कर २ आणि ३ ला **"Session Not Found"** एरर येईल! कारण वर्कर १ मधील पायथॉन डिक्शनरी वर्कर २ ला कधीच दिसू शकत नाही.

### दोष ३: गार्बेज कलेक्शन आणि TTL चा पूर्ण अभाव (OOM Memory Leak)!
* `ConversationManager` किंवा `ContextEngine` मध्ये सेशन्स एक्सपायर करण्यासाठी किंवा मेमरीमधून डिलीट करण्यासाठी **कोणताही बॅकग्राउंड टास्क (Background Janitor/Sweep) नाही!**
* केवळ क्लायंटने नीट डिस्कनेक्ट केले तरच `remove_session` कॉल होतो.
* जर युझरचे इंटरनेट अचानक गेले किंवा ॲप क्रॅश झाले, तर ते सेशन **कायमचे सर्व्हरच्या RAM मध्ये पडून राहते.**
* ५,००० प्रवाशांनी वापरले की ५,००० सेशन्सचा ढीग RAM मध्ये साचत जातो आणि सर्व्हर **Out-Of-Memory (OOM Kill)** होऊन क्रॅश होतो.

### दोष ४: एकाच सेशनसाठी दोन समांतर आणि असंलग्न (Desynchronized) इंजिन्स!
* कोडमध्ये एकाच सेशन आयडीसाठी **दोन स्वतंत्र डिक्शनरीज** चालवल्या जात आहेत:
  1. `conversation_manager` -> यात मेसेज हिस्ट्री, टर्न आयडी आणि बार्ज-इन फ्लॅग्स असतात.
  2. `context_engine` -> यात ओरिजिन, डेस्टिनेशन, बस रूट आणि हॉस्पिटलचे स्टेट असते.
* जर वेबसॉकेट डिस्कनेक्टवर `conversation_manager` रिसेट झाला आणि `context_engine` तसाच राहिला, तर स्टेट करप्शन होते.

### दोष ५: क्रॉस-वर्कर कॉल टाइमआउट असमतोल (Cross-Worker Timeout Desync)!
* [backend/app/services/call_restriction_service.py#L72](file:///d:/calling%20agent%20%20vinu/calling_agent_vinu/backend/app/services/call_restriction_service.py#L72) मध्ये १८० सेकंदांचे टाइमआउट टायमर्स इन-मेमरी `self._active_timeouts: Dict[str, asyncio.Task]` मध्ये ठेवले जातात.
* जर वर्कर १ ने कॉल सुरू करून टाइमर लावला, आणि युझरने कॉल कट केल्याचा डिस्कनेक्ट वेबहूक वर्कर २ वर आला, तर वर्कर २ ला तो टाइमर सापडत नाही! परिणामी वर्कर १ वरील १८० सेकंदांचा टाइमर निष्फळ धावत राहतो.

### दोष ६: वारंवार SQLite कनेक्शन उघडणे आणि बंद करणे (I/O Thrashing)!
* [backend/app/database/call_storage.py](file:///d:/calling%20agent%20%20vinu/calling_agent_vinu/backend/app/database/call_storage.py) मध्ये प्रत्येक छोट्या फंक्शनसाठी `sqlite3.connect()` उघडले आणि बंद केले जाते.
* एकाच वेळी ५० कॉल्स आल्यास डिस्क I/O थ्रॅशिंग होऊन `sqlite3.OperationalError: database is locked` एरर येतो.

---

## ३. Phase 4 ची परिपूर्ण अंमलबजावणी योजना (Action Plan)

### कृती ४.१: अनामिक वेब युझर्ससाठी IP-आधारित रेट लिमिटिंग
- वेबसॉकेट हँडलरमध्ये जर `caller_phone` नसेल, तर क्लायंटच्या IP ॲड्रेसवरून (`websocket.client.host`) मर्यादा लागू करणे:
  - कमाल ५ वेब सेशन्स प्रति IP प्रति दिवस.
  - कमाल ५ मिनिटे प्रति वेब सेशन (Duration Limit).
  - अनधिकृत बॉट्स आणि ऑटोमेटेड स्क्रिपिंग रोखणे.

### कृती ४.२: युनिफाइड सेशन मॉडेल तयार करणे (`UnifiedSessionState`)
`ConversationSession` आणि `SessionTransitContext` चे एकत्रीकरण करून एकच सुटसुटीत आणि थ्रेड-सेफ डेटा मॉडेल तयार करणे:
```python
class UnifiedSession:
    session_id: str
    client_ip: Optional[str]
    caller_phone: Optional[str]
    current_language: str
    turn_id: int
    is_interrupted: bool
    history: List[Dict[str, str]]
    # Transit Context
    origin: Optional[str]
    destination: Optional[str]
    selected_route_id: Optional[int]
    # Lifecycle & Expiry
    created_at: float
    last_active: float
```

### कृती ४.३: स्वयंचलित TTL आणि LRU मेमरी गार्बेज कलेक्टर
- **TTL नियम:** जर कोणतेही सेशन सलग **१५ मिनिटे (९०० सेकंद)** निष्क्रिय (Inactive) राहिले, तर ते मेमरीमधून आपोआप नष्ट (Evict) केले जाईल.
- **LRU मर्यादा (Hard Ceiling):** मेमरीवर कमाल मर्यादा (१०,००० सक्रिय सेशन्स). जर अचानक लोड आला, तर सर्वात जुने निष्क्रिय सेशन आधी डिलीट होईल.
- **बॅकग्राउंड स्वीपर (Janitor Task):** दर ६० सेकंदांनी चालणारा हलका `asyncio` बॅकग्राउंड लूप जो मृत सेशन्स तात्काळ साफ करेल.

### कृती ४.४: प्लगेबल सेशन स्टोअर आर्किटेक्चर (`SessionStoreInterface`)
प्रोजेक्ट भविष्यात कोणत्याही क्लस्टरवर किंवा मल्टि-वर्कर सेटअपवर विनाअडथळा चालण्यासाठी प्लगेबल स्टोअर लेयर तयार करणे:
1. **`InMemoryTTLSessionStore`:** सिंगल-वर्कर आणि लोकल डेव्हलपमेंटसाठी अत्यंत वेगवान (०.०१ ms).
2. **`SharedSQLiteSessionStore`:** Uvicorn च्या मल्टिपल वर्कर्समध्ये (`--workers 4`) सेशन्स शेअर करण्यासाठी सामायिक स्टोरेज, जेणेकरून कोणत्याही वर्करवर आलेला कॉल इतर सर्व वर्कर्सना तात्काळ दिसेल.

### कृती ४.५: डेटाबेस आधारित वॉचडॉग टाइमआउट (`Watchdog Call Enforcement`)
- १८० सेकंदांची मर्यादा केवळ इन-मेमरी `asyncio.Task` वर न ठेवता, डेटाबेसमधील `deadline_at` कॉलमवर आधारित करणे.
- दर ५ सेकंदांनी चालणारा हलका डेटाबेस क्वेरी वॉचडॉग:
  ```sql
  SELECT provider_call_id FROM call_records 
  WHERE status='connected' AND deadline_at < CURRENT_TIMESTAMP;
  ```
  यामुळे कॉल कोणत्याही वर्करवर सुरू झाला असला तरी १८० सेकंद पूर्ण होताच सिस्टीम तो कॅरियर लेव्हलवर अचूक कट करेल.

### कृती ४.६: ऑटोमॅटिक डेटाबेस प्रूनिंग (DB Maintenance Routine)
- `data/call_records.db` चा आकार अमर्याद वाढू नये म्हणून ६० दिवसांपेक्षा जुने कॉल रेकॉर्ड्स आपोआप आर्काइव्ह/डिलीट करणे आणि `PRAGMA incremental_vacuum` चालवणे.

---

## ४. कडक मंजुरी निकष (Strict Acceptance Criteria)

Phase 4 पूर्ण झाला असे **केवळ आणि केवळ** तेव्हाच मानले जाईल जेव्हा हे ६ निकष १००% पास होतील:

| क्र. | तपासणी निकष | तपासणी पद्धत (Verification Method) | अपेक्षित निकाल (Expected Outcome) |
| :--- | :--- | :--- | :--- |
| **१** | वेब अनामिक रेट लिमिटिंग | बिना फोन नंबर ५ पेक्षा जास्त वेबसॉकेट कॉल्स करणे | **६ व्या कॉलवर 4003 Daily Limit Exceeded मिळणे** |
| **२** | TTL ऑटोमॅटिक क्लीनअप | १ सेकंदाचा TTL देऊन सेशन निष्क्रिय ठेवणे | **१५ सेकंदांच्या आत सेशन मेमरीमधून पूर्ण नष्ट होणे** |
| **३** | LRU मेमरी प्रोटेक्शन | कमाल मर्यादेपेक्षा जास्त सेशन्स तयार करणे | **मेमरी क्रॅश न होता जुने सेशन्स सुरक्षित इव्हिक्ट होणे** |
| **४** | युनिफाइड स्टेट सिंक्रोनायझेशन | एकाच सेशनवर ट्रान्झिट क्वेरी व चॅट चालवणे | **इतिहास आणि ट्रान्झिट कॉन्टेक्स्ट १००% सुसंगत राहणे** |
| **५** | क्रॉस-वर्कर १८० सेकंद एनफोर्समेंट | डेटाबेस डेडलाइन संपवून सिम्युलेट करणे | **सर्व्हरने कोणत्याही इन-मेमरी टायमरशिवाय कॉल डिस्कनेक्ट करणे** |
| **६** | ऑटोमेटेड स्टेट टेस्ट्स | `pytest tests/test_phase4_session_lifecycle.py` | **सर्व सेशन लाईफसायकल टेस्ट्स १००% पास** |

---

## ५. जोखीम आणि सुरक्षितता खबरदारी (Safety Plan)
- चालू संभाषणातील सेशन्स चुकून डिलीट होऊ नयेत म्हणून प्रत्येक युझर इंटरअ‍ॅक्शनवर `last_active` टाईमस्टॅम्प सुरक्षित रीफ्रेश केला जाईल.
- Uvicorn सिंगल-वर्कर मोडमध्ये आधीसारखीच शून्य लेटन्सी (Zero Overhead) राहील.

---

## ६. अंमलबजावणी पडताळणी व प्रमाणपत्र (Implementation Audit & Certification) ✅

* **तपासणी तारीख:** २१ नोव्हेंबर २०२६
* **ऑडिट निकाल:** **१००% उत्तीर्ण (CERTIFIED & PASS)**
* **ऑटोमेटेड टेस्ट सूट:**
  - `python -m pytest tests/test_phase4_session_lifecycle.py`: **७ पैकी ७ टेस्ट्स उत्तीर्ण (२.०५ सेकंद)**
  - `python -m pytest`: **२३३ पैकी २३३ टेस्ट्स उत्तीर्ण (१८२.४२ सेकंद / १००% GREEN)**
  - `node tests/test_app_capture_lifecycle.js`: **सर्व १५ निकष आणि ७ रीग्रेसन सिनेरिओ उत्तीर्ण**
* **निर्मित व सुधारित घटक:**
  1. `backend/app/services/session_store.py`: `UnifiedSession`, `InMemoryTTLSessionStore`, `SharedSQLiteSessionStore`, `SessionJanitor`.
  2. `backend/app/api/websocket_routes.py`: अनामिक IP-आधारित वेब रेट लिमिटिंग (५ सत्रे/दिवस/IP) आणि ५ मिनिटांचे ड्युरेशन एनफोर्समेंट.
  3. `backend/app/services/call_restriction_service.py`: `check_web_daily_limit`, `register_connected_web_session`, `check_and_enforce_watchdog_deadlines`.
  4. `backend/app/database/call_storage.py`: `active_sessions` टेबल, `get_expired_connected_calls()`, `prune_old_records(days=60)`.
  5. `backend/app/orchestrator/conversation_manager.py` & `conversation_context.py`: TTL क्लीनअप आणि युनिफाइड स्टेट एकत्रीकरण.
  6. `tests/test_phase4_session_lifecycle.py`: ७ स्वयंचलित पडताळणी टेस्ट्स.
