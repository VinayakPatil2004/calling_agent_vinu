# Intent Classification Audit & Canonical Taxonomy

**Project:** CityLinc Multilingual Calling Agent  
**Standard:** Strictly Deterministic, LLM-Free  
**Languages:** Marathi (`mr-IN`), Hindi (`hi-IN`), English (`en-IN`)  

---

## 1. 16-Intent Canonical Taxonomy

| # | Intent Name | Description | Example Utterance (MR / HI / EN) |
|---|---|---|---|
| 1 | `GREETING` | Salutations & hellos | "नमस्कार" / "नमस्ते" / "Hello" |
| 2 | `GENERAL_CONVERSATION` | Friendly chitchat & small talk | "काय चाललंय?" / "क्या हाल है?" / "How are you?" |
| 3 | `GOODBYE` | Call termination & closing | "धन्यवाद, बाय" / "अलविदा" / "Goodbye" |
| 4 | `JOURNEY_PLANNING` | End-to-end trip planning (Origin + Dest) | "निमाणी ते सीबीएस" / "सीबीएस से नासिक रोड" / "From CBS to Nashik Road" |
| 5 | `ROUTE_ENQUIRY` | Route queries for a destination | "पंचवटीला कोणती बस जाते?" / "सीबीएस कौन सी बस जाएगी?" / "Which bus goes to Panchavati?" |
| 6 | `BUS_TIMING_ENQUIRY` | Timing, departures & schedule queries | "आधी मला बसची वेळ सांगा" / "अगली बस कब है?" / "When is the next bus?" |
| 7 | `FARE_ENQUIRY` | Ticket pricing & tariff inquiries | "CBS ते पंचवटी भाडं किती आहे?" / "किराया कितना है?" / "What is the fare?" |
| 8 | `STOP_LOCATION_ENQUIRY` | Stop location & landmark confirmation | "CBS कुठे आहे?" / "नासिक रोड स्टेशन कहाँ है?" / "Where is CBS bus stop?" |
| 9 | `BUS_AVAILABILITY_ENQUIRY`| Active service check | "आज बस चालू आहेत का?" / "क्या आज बसें चल रही हैं?" / "Are buses running today?" |
| 10| `SERVICE_INFORMATION` | CityLinc profile, operating hours | "तुमची बस सेवा काय आहे?" / "सिटीलिंक क्या है?" / "What is CityLinc?" |
| 11| `COMPLAINT` | Grievance, delays, conduct | "मला एक तक्रार करायची आहे" / "शिकायत दर्ज करनी है" / "I want to file a complaint" |
| 12| `LOST_AND_FOUND` | Left property on bus | "माझी बॅग बसमध्ये विसरली" / "मेरा बैग बस में छूट गया" / "I lost my bag on the bus" |
| 13| `ACCESSIBILITY_ENQUIRY` | Disabled, wheelchair, concessions | "अपंगांसाठी काही सुविधा आहे का?" / "दिव्यांगों के लिए क्या सुविधा है?" / "Wheelchair facilities?" |
| 14| `LANGUAGE_CHANGE` | Explicit language override | "मराठीत बोला" / "हिंदी में बात करो" / "Speak in English" |
| 15| `CLARIFICATION` | Low confidence / inaudible speech | "क्षज्ञश्र त्रज्ञ" / "अ आ इ ई" |
| 16| `UNKNOWN` | Unrecognized query requiring fallback | Out-of-domain requests |

---

## 2. Intent Disambiguation Matrix

To prevent intent collision:
1. **Full Origin + Destination (`parsed_od`):** Checked before single-entity patterns.
   - If fare token present $\rightarrow$ `FARE_QUERY`
   - If timing token present $\rightarrow$ `TIMETABLE_QUERY`
   - Else $\rightarrow$ `ROUTE_QUERY`
2. **Proximity vs Bus Pass:** `मेरे पास / जवळ` disambiguated from `बस पास / bus pass`.
3. **Small Talk vs Greeting:** Multi-word conversational greetings (`काय चाललंय?`, `कसे आहात?`) route to `GENERAL_CONVERSATION`, not bare `GREETING`.
4. **Standalone Stop Names:** In `INITIAL` state, an isolated stop name routes to `STOP_LOCATION_ENQUIRY` rather than automatically initiating a trip.

