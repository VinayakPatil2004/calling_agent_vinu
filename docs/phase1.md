# Phase 1: Security & Repo Cleanliness (तांत्रिक आराखडा व अंमलबजावणी योजना)

---

## १. उद्दिष्ट (Objective)
प्रोजेक्टचा पाया स्वच्छ, सुरक्षित आणि १००% इंडस्ट्री-ग्रेड बनवणे. कमिट झालेले सिक्रेट्स (API Keys, DB Credentials) Git ट्रॅकिंगमधून बाहेर काढणे, `.gitignore` सक्तीने लागू करणे, बायनरी डेटाबेस व कॅशे फाइल्स Git इंडेक्समधून काढणे, आणि ३९ कचरा फाइल्स नष्ट करणे. **नो शॉर्टकट, शून्य दयामाया, संपूर्ण सीनियर इंजिनिअरिंग नियम.**

---

## २. सखोल ऑडिट: प्रोजेक्टमधील ६ अत्यंत गंभीर छुपे धोके (Deep Audit Findings)

मी Git हिस्ट्री (`git show c1646bc`) आणि पूर्ण डिरेक्टरी ट्री तपासून काढल्यानंतर खालील **६ गंभीर त्रुटी** समोर आल्या आहेत:

### धोका १: `backend/.env` आधीच Git Commit मध्ये कायमचा नोंदवला गेला आहे!
* **सत्य:** `commit c1646bc` मध्ये `backend/.env` आधीच कमिट झाला आहे.
* **इंजिनिअरिंग वास्तव:** जर फाइल आधीच Git मध्ये कमिट असेल, तर फक्त `.gitignore` मध्ये नाव टाकून **काहीही उपयोग होत नाही!** Git ती फाइल ट्रॅक करतच राहते. 
* जोपर्यंत आपण `git rm --cached backend/.env` चालवत नाही, तोपर्यंत ती Git मधून बाहेर पडत नाही.
* **सिक्रेट लीक:** Git हिस्ट्रीमध्ये खरी `SARVAM_API_KEY="sk_s2yua6cx_uazkh7akReJEx1xwnWO0nBvj"` आणि Supabase URL कायमची नोंद झाली आहे. ही की रिव्होक (Revoke/Rotate) करणे बंधनकारक आहे.

### धोका २: बायनरी SQLite डेटाबेस (`data/call_records.db`) Git मध्ये कमिट झाला आहे!
* `data/call_records.db` (१८० KB ची बायनरी फाइल ज्यामध्ये प्रत्यक्ष कॉलरचे हॅश आणि कॉल डेटा आहे) थेट Git कमिट `c1646bc` मध्ये ढकलली गेली आहे.
* डेटाबेस फाइल्स Git मध्ये असणे म्हणजे व्हर्जन कंट्रोलचा घोर गैरवापर आहे. यामुळे भविष्यात Git Conflicts आणि Repo Bloat होईल.

### धोका ३: `.gitignore` पूर्णपणे रिकामा (0 Bytes) आणि ४८+ `.pyc` फाइल्स कमिटेड!
* `.gitignore` अस्तित्वात असूनही ० बाइट्सचा आहे.
* त्यामुळे `backend/app/__pycache__/` आणि `tests/__pycache__/` मधील ४८ हून अधिक `.pyc` बायनरी फाइल्स थेट Git मध्ये कमिट झाल्या आहेत.

### धोका ४: `.env.example` अपूर्ण आणि दिशाभूल करणारा आहे!
* सध्याच्या `.env.example` मध्ये फक्त २५ ओळी आहेत (केवळ बेसिक Sarvam).
* `backend/app/core/config.py` मध्ये वापरलेले खालील **१०+ महत्त्वाचे व्हेरिएबल्स `.env.example` मध्ये अस्तित्वातच नाहीत**:
  - `MAX_CONNECTED_CALLS_PER_DAY`
  - `MAX_CALL_DURATION_SECONDS`
  - `CALL_LIMIT_RESET_TIMEZONE`
  - `TELEPHONY_AUTH_TOKEN`
  - `VOICELINK_AUTH_TOKEN`
  - `VOICELINK_INBOUND_DID`
  - `EXOTEL_ACCOUNT_SID`
  - `EXOTEL_API_KEY`
  - `EXOTEL_API_TOKEN`
  - `EXOTEL_SUBDOMAIN`
  - `DATABASE_URL`
* नवीन डेव्हलपरने हा प्रोजेक्ट क्लोन केल्यास टेलिफोनी आणि रेट लिमिटिंग का चालत नाही हे त्याला कधीच समजणार नाही.

### धोका ५: `requirements.txt` मध्ये टेस्टिंग लायब्ररींचा अभाव!
* `requirements.txt` मध्ये फक्त रनटाईम पॅकेजेस आहेत (`fastapi`, `uvicorn`, इत्यादी).
* संपूर्ण टेस्ट सूट चालवण्यासाठी लागणारे `pytest`, `pytest-asyncio`, `anyio` हे **`requirements.txt` मध्ये दिलेलेच नाहीत!** 

### धोका ६: कोडबेसमध्ये ३९ `.bak*` बॅकअप फाइल्स आणि स्क्रॅच फाइल्सचा ढीग!
* ३९ जुन्या `.bak*` फाइल्स (काही फाइल्स ५५ KB च्या आहेत) कोडबेसमध्ये पडून आहेत.
* `tests/scratch_test_auto_stt.py` ही मॅन्युअल टेस्ट फाइल ऑटोमेटेड टेस्ट डिरेक्टरीमध्ये पडून आहे, जी चुकून लाईव्ह Sarvam ला कॉल लावते.
* रूट डिरेक्टरीमध्ये ४ मोठ्या व्हेरिफिकेशन रिपोर्ट फाइल्स (`PHASE_4_1_FINAL_VERIFICATION_REPORT.md`, इत्यादी) अस्ताव्यस्त पडल्या आहेत.

---

## ३. Phase 1 ची परिपूर्ण अंमलबजावणी योजना (Action Plan)

### कृती १: Production-Grade `.gitignore` तयार करणे
रूटवर खालील सर्व बाबी ब्लॉक करणारा कडक `.gitignore` तयार करणे:
```gitignore
# Environment variables & secrets
.env
.env.*
backend/.env
!*.example

# Python bytecode & cache
__pycache__/
*.py[cod]
*$py.class
*.so

# Databases & local persistent storage
*.db
*.sqlite3
*.db-wal
*.db-shm
data/call_records.db*

# Testing & Pytest artifacts
.pytest_cache/
.coverage
htmlcov/
junit.xml

# Backup & temporary junk
*.bak
*.bak*
*.tmp
*.swp
*.swo

# IDE & OS files
.vscode/
.idea/
Thumbs.db
Desktop.ini
.DS_Store

# Temporary audio scratch recordings
scratch/
tests/scratch_*.wav
```

### कृती २: Git Index मधून `.env`, `.db` आणि `__pycache__` अनट्रॅक करणे
लोकल डिस्कवरील डेटा न उडवता Git ला या फाइल्स ट्रॅक करण्यापासून थांबवणे:
```bash
git rm --cached "backend/.env"
git rm --cached "data/call_records.db"
git rm -r --cached "backend/app/__pycache__"
git rm -r --cached "backend/app/*/__pycache__"
git rm -r --cached "tests/__pycache__"
```

### कृती ३: सर्व ३९ `.bak*` फाइल्स कायमस्वरूपी डिलीट करणे
प्रोजेक्टमधील खालील ३९ फाइल्स डिस्कवरून डिलीट करणे:
* `backend/app/main.py.bak*` (२ फाइल्स)
* `backend/app/api/*.bak*` (४ फाइल्स)
* `backend/app/integrations/sarvam/stt.py.bak*` (१ फाइल)
* `backend/app/orchestrator/*.bak*` (१ फाइल)
* `backend/app/services/*.bak*` (१४ फाइल्स)
* `backend/app/static/*.bak*` (७ फाइल्स)
* `data/reports/*.bak*` (६ फाइल्स)
* `docs/architecture/*.bak*` (२ फाइल्स)
* `docs/database/*.bak*` (२ फाइल्स)

### कृती ४: `.env.example` परिपूर्ण अद्ययावत करणे
सर्व टेलिफोनी (Exotel/VoiceLink), डेटाबेस (Supabase), रेट लिमिट्स (3 calls/day, 180s) आणि Sarvam मॉडेल्सचे डमी व्हेरिएबल्स डॉक्युमेंट करणे.

### कृती ५: `requirements.txt` अद्ययावत करणे
डेव्हलपमेंट आणि टेस्टिंगसाठी लागणारे `pytest>=8.0.0`, `pytest-asyncio>=0.23.0` ॲड करणे.

### कृती ६: स्क्रॅच टेस्ट आयसोलेशन
`tests/scratch_test_auto_stt.py` ला `scripts/scratch_test_auto_stt.py` मध्ये हलवणे जेणेकरून ऑटोमेटेड `pytest` मध्ये ती अडथळा ठरणार नाही.

---

## ४. कडक मंजुरी निकष (Strict Acceptance Criteria)

Phase 1 पूर्ण झाला असे **केवळ आणि केवळ** तेव्हाच मानले जाईल जेव्हा हे ७ निकष १००% पास होतील:

| क्र. | तपासणी निकष | तपासणी कमांड (Verification Command) | अपेक्षित निकाल (Expected Outcome) |
| :--- | :--- | :--- | :--- |
| **१** | `.gitignore` अस्तित्वात व वैध | `Test-Path .gitignore` | `True` आणि सर्व सिक्रेट्स/कॅशे पॅटर्न समाविष्ट |
| **२** | शून्य `.bak` फाइल्स | `(Get-ChildItem -Recurse -Filter "*.bak*").Count` | **नेमके ० (Zero)** |
| **३** | `.env` Git मधून अनट्रॅक | `git status --porcelain backend/.env` | `D backend/.env` (इंडेक्समधून हटवले) |
| **४** | `data/call_records.db` अनट्रॅक | `git status --porcelain data/call_records.db` | `D data/call_records.db` |
| **५** | शून्य ट्रॅक केलेल्या `__pycache__` | `git ls-files | Select-String "__pycache__"` | **रिकामे (No files)** |
| **६** | `.env.example` मध्ये सर्व व्हेरिएबल्स | `Select-String "EXOTEL" .env.example` | व्हॅलिड संदर्भ सापडणे |
| **७** | सर्व्हर बूट तपासणी (Sanity) | `python -c "import backend.app.main; print('OK')"` | **OK (कोणताही सिंटॅक्स/इम्पोर्ट एरर नाही)** |

---

## ५. सुरक्षा इशारा (Security Advisory)
`SARVAM_API_KEY` ही कमिट `c1646bc` मध्ये पब्लिकली Git लॉगमध्ये गेली असल्यामुळे, Phase 1 पूर्ण होताच ही की **Sarvam AI डॅशबोर्डवरून तातडीने Revoke करून नवीन की जनरेट करावी लागेल.**
