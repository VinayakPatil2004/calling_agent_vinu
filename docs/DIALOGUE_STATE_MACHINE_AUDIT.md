# Dialogue State Machine Audit & State Transitions

**Project:** CityLinc Multilingual Calling Agent  
**Module:** `backend/app/services/conversation_context.py`  

---

## 1. Dialogue State Definitions

- `INITIAL`: Session start state. Ready for any intent.
- `AWAITING_ORIGIN`: Destination is known; waiting for caller's boarding point.
- `AWAITING_DESTINATION`: Origin or physical location is known; waiting for caller's destination.
- `ROUTING_COMPLETE`: Journey search succeeded. Waiting for follow-ups (timing, fare, confirmation).
- `TIMETABLE_AWAITING_STOP`: User requested timetable; waiting for route or stop disambiguation.
- `TERMINATED`: Call finalized with goodbye.

---

## 2. State Transition Diagram

```mermaid
stateDiagram-v2
    [*] --> INITIAL
    INITIAL --> GREETING: Greeting
    INITIAL --> GENERAL_CONVERSATION: Small talk
    INITIAL --> SERVICE_INFORMATION: Service inquiry
    INITIAL --> BUS_AVAILABILITY_ENQUIRY: Availability inquiry
    INITIAL --> ROUTING_COMPLETE: Full OD provided
    INITIAL --> AWAITING_ORIGIN: Single destination provided
    INITIAL --> AWAITING_DESTINATION: Location declared / single origin
    AWAITING_ORIGIN --> ROUTING_COMPLETE: Origin provided
    AWAITING_ORIGIN --> TIMETABLE_AWAITING_STOP: Timing requested (topic switch)
    AWAITING_ORIGIN --> INITIAL: Topic reset / 2x clarification
    AWAITING_DESTINATION --> ROUTING_COMPLETE: Destination provided
    AWAITING_DESTINATION --> INITIAL: Topic reset / 2x clarification
    ROUTING_COMPLETE --> ROUTING_COMPLETE: Timetable / Fare follow-up
    ROUTING_COMPLETE --> TERMINATED: Goodbye
    INITIAL --> TERMINATED: Goodbye
```

---

## 3. Topic Switching and Context Preservation

When transitioning between topics:
1. **Journey $\rightarrow$ Timing:** If `destination` is set and caller asks for bus timing (*"आधी मला बसची वेळ सांगा"*), the destination is preserved:
   *"नक्की. {destination} साठी बसच्या वेळा तपासतो. तुम्ही कोणत्या थांब्यावरून बस पकडणार आहात?"*
2. **Journey $\rightarrow$ Fare:** If `origin` and `destination` are set and caller asks for fare (*"भाडं किती आहे?"*), the system computes and responds with the fare directly:
   *"{origin} ते {destination} प्रवासासाठी अंदाजे तिकीट भाडे ₹{fare} आहे."*
3. **Negation & Entity Correction:**
   - If caller says *"नाही, मला पंचवटी नाही CBS जायचं आहे"*, `destination` updates to CBS while preserving `origin`.

