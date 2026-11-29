"""
Build Bilingual Stops Master Registry for CityLinc Nashik.
Translates, normalizes, and indexes all 1,187 physical stops into an official
bilingual (English <-> Marathi) master data store with phonetic tokens and aliases.
"""
import json
import os
import re
from typing import Dict, List, Any, Set, Tuple

# Pre-compiled high-frequency Nashik transit terms dictionary
TRANSIT_TERMS_DICT = {
    # Types of Infrastructure & Transit Stop Types
    "terminus": "टर्मिनस",
    "depot": "डेपो",
    "bus": "बस",
    "stand": "स्थानक",
    "station": "स्टेशन",
    "railway": "रेल्वे",
    "airport": "विमानतळ",
    "stop": "थांबा",
    "corner": "कॉर्नर",
    "signal": "सिग्नल",
    "circle": "सर्कल",
    "chowk": "चौक",
    "chouk": "चौक",
    "choufuli": "चौफुली",
    "chaufali": "चौफुली",
    "naka": "नाका",
    "phata": "फाटा",
    "fata": "फाटा",
    "gate": "गेट",
    "point": "पॉइंट",
    "road": "रोड",
    "rd": "रोड",
    "bridge": "पूल",
    "flyover": "उड्डाणपूल",
    "ghat": "घाट",
    "nagar": "नगर",
    "colony": "कॉलनी",
    "society": "सोसायटी",
    "enclave": "एंक्लेव्ह",
    "complex": "कॉम्प्लेक्स",
    "tower": "टॉवर",
    "heights": "हाईट्स",
    "apartment": "अपार्टमेंट",
    "apartments": "अपार्टमेंट्स",
    "park": "पार्क",
    "garden": "उद्यान",
    "mala": "मळा",
    "farm": "फार्म",
    "vasti": "वस्ती",
    "wasti": "वस्ती",
    "pada": "पाडा",
    "wada": "वाडा",
    "wadi": "वाडी",
    "gaon": "गाव",
    "village": "गाव",
    "market": "मार्केट",
    "bazaar": "बाजार",
    "bazar": "बाजार",
    "mandir": "मंदिर",
    "temple": "मंदिर",
    "masjid": "मशीद",
    "church": "चर्च",
    "ashram": "आश्रम",
    "aasharam": "आश्रम",
    "hospital": "रुग्णालय",
    "clinic": "क्लिनिक",
    "school": "शाळा",
    "college": "कॉलेज",
    "vidyalaya": "विद्यालय",
    "vidyapith": "विद्यापीठ",
    "vidyapeeth": "विद्यापीठ",
    "university": "विद्यापीठ",
    "academy": "अकॅडमी",
    "institute": "इन्स्टिट्यूट",
    "polytechnic": "पॉलिटेक्निक",
    "office": "कार्यालय",
    "headquarters": "मुख्यालय",
    "bhavan": "भवन",
    "karyalaya": "कार्यालय",
    "pump": "पंप",
    "petrol": "पेट्रोल",
    "cng": "सीएनजी",
    "hotel": "हॉटेल",
    "lawns": "लॉन्स",
    "hall": "हॉल",
    "factory": "कारखाना",
    "crusher": "क्रशर",
    "midc": "एमआयडीसी",
    "industrial": "औद्योगिक",
    "area": "परिसर",
    "police": "पोलीस",
    "post": "पोस्ट",
    "court": "कोर्ट",
    "house": "हाऊस",
    "power": "पॉवर",
    "water": "जल",
    "tank": "टाकी",
    "chari": "चारी",
    "canal": "कॅनल",
    "canol": "कॅनल",
    "mall": "मॉल",
    "centre": "सेंटर",
    "center": "सेंटर",
    "central": "मध्यवर्ती",
    "corporation": "महानगरपालिका",
    "municipal": "नगरपालिका",
    "board": "मंडळ",
    "trust": "विश्वस्त",
    "line": "लाइन",
    "cross": "क्रॉस",
    "galli": "गल्ली",
    "lane": "लेन",
    "mile": "मैल",
    "mail": "मैल",
    "no": "नं",
    "near": "जवळ",
    "opposite": "समोर",
    "behind": "मागे",
    "old": "जुने",
    "new": "नवीन",
    "modern": "मॉडर्न",
    "military": "मिलिटरी",
    "and": "अँड",
    "l": "एल",
    "t": "टी",
}

# Curated locality and proper noun translations in Nashik
PROPER_LOCALITIES_DICT = {
    "cbs": "सीबीएस",
    "nimani": "निमाणी",
    "panchavati": "पंचवटी",
    "karanja": "कारंजा",
    "tapovan": "तपोवन",
    "nashik": "नाशिक",
    "nasik": "नाशिक",
    "shalimar": "शालिमार",
    "dwarka": "द्वारका",
    "satpur": "सातपूर",
    "ambad": "अंबड",
    "cidco": "सिडको",
    "citilinc": "सिटीलिंक",
    "citylinc": "सिटीलिंक",
    "datta": "दत्त",
    "muktidham": "मुक्तीधाम",
    "mhasrul": "म्हसरूळ",
    "pathardi": "पाथर्डी",
    "gangapur": "गंगापूर",
    "indira": "इंदिरा",
    "ashok": "अशोक",
    "trimbak": "त्र्यंबक",
    "trimbakeshwar": "त्र्यंबकेश्वर",
    "someshwar": "सोमेश्वर",
    "ramkund": "रामकुंड",
    "kalaram": "काळाराम",
    "wagh": "वाघ",
    "rajiv": "राजीव",
    "gandhi": "गांधी",
    "sula": "सुला",
    "vineyards": "वाइनयार्ड्स",
    "thakkar": "ठक्कर",
    "ozar": "ओझर",
    "dindori": "दिंडोरी",
    "chandori": "चांदोरी",
    "deolali": "देवळाली",
    "camp": "कॅम्प",
    "bhagur": "भगूर",
    "makhmalabad": "मखमलाबाद",
    "girnare": "गिरणारे",
    "adgaon": "आडगाव",
    "aadgaon": "आडगाव",
    "mohadi": "मोहाडी",
    "bardan": "बरदान",
    "anandavalli": "आनंदवल्ली",
    "anandwali": "आनंदवल्ली",
    "aanandavalli": "आनंदवल्ली",
    "parijat": "पारिजात",
    "thatte": "थत्ते",
    "vidya": "विद्या",
    "vikas": "विकास",
    "mahatma": "महात्मा",
    "jehan": "जहान",
    "upnagar": "उपनगर",
    "canada": "कॅनडा",
    "shinde": "शिंदे",
    "pimpalgaon": "पिंपळगाव",
    "sinnar": "सिन्नर",
    "igatpuri": "इगतपुरी",
    "eklahare": "एकलहरे",
    "eklahara": "एकलहरे",
    "janori": "जानोरी",
    "saykheda": "सायखेडा",
    "vilholi": "विल्होळी",
    "govardhan": "गोवर्धन",
    "borgad": "बोरगड",
    "bhosala": "भोसला",
    "bhosla": "भोसला",
    "byk": "बीवायके",
    "hpt": "एचपीटी",
    "bytco": "बायको",
    "apollo": "अपोलो",
    "wockhardt": "वोक्हार्ट",
    "civil": "सिव्हिल",
    "namco": "नामको",
    "kbt": "केबीटी",
    "ccm": "सीसीएम",
    "abt": "एबीटी",
    "abb": "एबीबी",
    "xlo": "एक्सएलओ",
    "mico": "मायको",
    "bosch": "बॉश",
    "garware": "गरवारे",
    "mahamarg": "महामार्ग",
    "mumbai": "मुंबई",
    "pune": "पुणे",
    "sambhaji": "संभाजी",
    "chhatrapati": "छत्रपती",
    "shivaji": "शिवाजी",
    "baba": "बाबा",
    "babasaheb": "बाबासाहेब",
    "ambedkar": "आंबेडकर",
    "jyotiba": "ज्योतिबा",
    "phule": "फुले",
    "tilak": "टिळक",
    "subhash": "सुभाष",
    "chandra": "चंद्र",
    "bose": "बोस",
    "bhagat": "भगत",
    "singh": "सिंग",
    "savarkar": "सावरकर",
    "swami": "स्वामी",
    "samarth": "समर्थ",
    "gajanan": "गजानन",
    "sai": "साई",
    "saibaba": "साईबाबा",
    "ganpati": "गणपती",
    "ganesh": "गणेश",
    "maruti": "मारुती",
    "hanuman": "हनुमान",
    "shri": "श्री",
    "shree": "श्री",
    "krishna": "कृष्ण",
    "radha": "राधा",
    "ram": "राम",
    "sita": "सीता",
    "lakshman": "लक्ष्मण",
    "godavari": "गोदावरी",
    "kapila": "कपिला",
    "nasardi": "नसारडी",
    "darna": "दारणा",
    "untwadi": "उंटवाडी",
    "cidco": "सिडको",
    "chetana": "चेतना",
    "kamod": "कामोद",
    "lekha": "लेखा",
    "pawan": "पवन",
    "govind": "गोविंद",
    "ranenagar": "राणे नगर",
    "rane": "राणे",
    "deepali": "दीपाली",
    "dipali": "दीपाली",
    "tidke": "तिडके",
    "sharanpur": "शरणपूर",
    "gangapur": "गंगापूर",
    "college": "कॉलेज",
    "trimurti": "त्रिमूर्ती",
    "uttamnagar": "उत्तम नगर",
    "uttam": "उत्तम",
    "morwadi": "मोरवाडी",
    "chunabhatti": "चुनाभट्टी",
    "jail": "जेल",
    "hirawadi": "हिरावाडी",
    "panchavati": "पंचवटी",
    "kamatwade": "कामतवाडे",
    "ambad": "अंबड",
    "sukena": "सुकेणे",
    "ojhar": "ओझर",
    "raviwar": "रविवार",
    "karanje": "कारंजे",
    "karanji": "कारंजी",
    "dari": "दारी",
    "dindori": "दिंडोरी",
    "girnare": "गिरणारे",
    "alandi": "आळंदी",
    "matori": "मातोरी",
    "makhmalabad": "मखमलाबाद",
    "dhas": "धस",
    "jadhav": "जाधव",
    "waje": "वाजे",
    "kokane": "कोकाटे",
    "kokate": "कोकाटे",
    "gholap": "घोलप",
    "bhor": "भोर",
    "kulkarni": "कुलकर्णी",
    "deshmukh": "देशमुख",
    "patil": "पाटील",
    "shinde": "शिंदे",
    "pawar": "पवार",
    "gaikwad": "गायकवाड",
    "sonawane": "सोनवणे",
    "bhamre": "भामरे",
    "deore": "देवरे",
    "ahire": "अहिरे",
    "stadium": "स्टेडियम",
    "statdium": "स्टेडियम",
    "housing": "हाउसिंग",
    "ground": "ग्राउंड",
    "commissioner": "कमिशनर",
    "siemens": "सीमेन्स",
    "symbiosis": "सिम्बायोसिस",
    "dsouza": "डीसोजा",
    "foundation": "फाउंडेशन",
    "poultry": "पोल्ट्री",
    "fruit": "फ्रूट",
    "indian": "इंडियन",
    "tibetan": "तिबेटियन",
    "reliance": "रिलायन्स",
    "m.p.a": "एमपीए",
    "mpa": "एमपीए",
    "rto": "आरटीओ",
    "mseb": "एमएसईबी",
    "guest": "गेस्ट",
    "hal": "एचएएल",
    "iti": "आयटीआय",
    "cca": "सीसीए",
    "espalier": "एस्पालियर",
    "oak": "ओक",
    "tilholi": "तिलहोळी",
    "bhatia": "भाटिया",
    "tigrania": "तिग्रानिया",
    "davakhana": "दवाखाना",
    "khanderao": "खांडेराव",
    "bhagwanrao": "भगवानराव",
    "vasantrao": "वसंतराव",
    "mahadeo": "महादेव",
    "premium": "प्रीमियम",
    "poultray": "पोल्ट्री",
    "poultery": "पोल्ट्री",
    "soni": "सोनी",
    "wear": "वेअर",
    "phoebon": "फोबॉन",
    "jui": "जुई",
    "hari": "हरी",
    "haranand": "हरिनंद",
    "harinand": "हरिनंद",
    "z.p": "झेडपी",
    "zp": "झेडपी",
    "zpoffice": "झेडपी कार्यालय",
    "adi": "आदी",
    "aringale": "अरिंगळे",
    "dound": "दौंड",
    "thergaon": "थेरगाव",
    "malegaon": "मालेगाव",
    "lakhalgaon": "लाखलगाव",
    "belgaon": "बेलगाव",
    "chitegaon": "चितेगाव",
    "jategaon": "जातेगाव",
    "shindegaon": "शिंदेगाव",
    "talegaon": "तळेगाव",
    "mohgaon": "मोहगाव",
    "rashegaon": "राशेगाव",
    "dugaon": "दुगाव",
    "sonegaon": "सोनेगाव",
    "jakhorigaon": "जाखोरीगाव",
    "chandgirigaon": "चांदगिरीगाव",
    "kokangaon": "कोकणगाव",
    "kotamgaon": "कोतंमगाव",
    "gaonthan": "गावठाण",
    # Exhaustive Nashik transit localities and institutions
    "company": "कंपनी",
    "medical": "मेडिकल",
    "arogya": "आरोग्य",
    "vidnyan": "विज्ञान",
    "maharaj": "महाराज",
    "maharaja": "महाराज",
    "dgp": "डीजीपी",
    "jindal": "जिंदाल",
    "bhosala": "भोसला",
    "vetal": "वेताळ",
    "vetalbaba": "वेताळबाबा",
    "krushi": "कृषी",
    "krishi": "कृषी",
    "shramik": "श्रमिक",
    "karanja": "कारंजा",
    "samiti": "समिती",
    "panchayat": "पंचायत",
    "rachana": "रचना",
    "shikshan": "शिक्षण",
    "mandal": "मंडळ",
    "pramod": "प्रमोद",
    "prakash": "प्रकाश",
    "prabhat": "प्रभात",
    "pratap": "प्रताप",
    "prashant": "प्रशांत",
    "prasad": "प्रसाद",
    "chhatrapati": "छत्रपती",
    "chhatrpati": "छत्रपती",
    "ch": "छत्रपती",
    "glaxo": "ग्लॅक्सो",
    "government": "शासकीय",
    "gramin": "ग्रामीण",
    "gruha": "गृह",
    "guru": "गुरू",
    "gurukul": "गुरुकुल",
    "gymkhana": "जिमखाना",
    "highschool": "हायस्कूल",
    "hindustan": "हिंदुस्थान",
    "ichhamani": "इच्छामणी",
    "indrayani": "इंद्रायणी",
    "jagdamb": "जगदंब",
    "jain": "जैन",
    "jakat": "जकात",
    "jalkumbh": "जलकुंभ",
    "jalsampada": "जलसंपदा",
    "janta": "जनता",
    "jatra": "जत्रा",
    "jawahar": "जवाहर",
    "jogging": "जॉगिंग",
    "kalika": "कालिका",
    "kalptaru": "कल्पतरू",
    "kaman": "कमान",
    "kamatwada": "कामतवाडा",
    "kamathwade": "कामतवाडा",
    "kapaleswar": "कपालेश्वर",
    "karmachari": "कर्मचारी",
    "karyalay": "कार्यालय",
    "kathe": "काठे",
    "kendra": "केंद्र",
    "kendriya": "केंद्रीय",
    "kirloskar": "किर्लोस्कर",
    "kranti": "क्रांती",
    "krantiveer": "क्रांतिवीर",
    "laxman": "लक्ष्मण",
    "laxmi": "लक्ष्मी",
    "link": "लिंक",
    "lokmanya": "लोकमान्य",
    "lokmat": "लोकमत",
    "maharana": "महाराणा",
    "maharashtra": "महाराष्ट्र",
    "mahavidyalaya": "महाविद्यालय",
    "mahindra": "महिंद्रा",
    "manpa": "मनपा",
    "matoshree": "मातोश्री",
    "matoshri": "मातोश्री",
    "meenatai": "मीनाताई",
    "meri": "मेरी",
    "metro": "मेट्रो",
    "mhada": "म्हाडा",
    "model": "मॉडेल",
    "nagji": "नागजी",
    "nandanvan": "नंदनवन",
    "narayan": "नारायण",
    "nehru": "नेहरू",
    "niketan": "निकेतन",
    "nilgiri": "निलगिरी",
    "omkar": "ओंकार",
    "panchakarma": "पंचकर्म",
    "pandav": "पांडव",
    "pandurang": "पांडुरंग",
    "pavan": "पवन",
    "peth": "पेठ",
    "pharmacy": "फार्मसी",
    "phamacy": "फार्मसी",
    "polytechnic": "पॉलिटेक्निक",
    "polytechanic": "पॉलिटेक्निक",
    "pool": "पूल",
    "pul": "पूल",
    "press": "प्रेस",
    "public": "पब्लिक",
    "pumping": "पंपिंग",
    "pushpak": "पुष्पक",
    "raigad": "रायगड",
    "rajput": "राजपूत",
    "rajwada": "राजवाडा",
    "ramdas": "रामदास",
    "renuka": "रेणुका",
    "saptashrungi": "सप्तशृंगी",
    "saptshrungi": "सप्तशृंगी",
    "saraswati": "सरस्वती",
    "savitribai": "सावित्रीबाई",
    "sinner": "सिन्नर",
    "smarak": "स्मारक",
    "swpnapurti": "स्वप्नपूर्ती",
    "toll": "टोलनाका",
    "tolnaka": "टोलनाका",
    "township": "टाऊनशिप",
    "traders": "ट्रेडर्स",
    "tripuli": "त्रिपुली",
    "trifuli": "त्रिपुली",
    "tulja": "तुळजा",
    "tupadevi": "तुपादेवी",
    "udyan": "उद्यान",
    "udyog": "उद्योग",
    "vadner": "वडनेर",
    "vedner": "वडनेर",
    "valdevi": "वालदेवी",
    "waldevi": "वालदेवी",
    "valley": "व्हॅली",
    "vanarwadi": "वानरवाडी",
    "vasahat": "वसाहत",
    "vastigrah": "वसतिगृह",
    "vatika": "वाटिका",
    "vibhagiya": "विभागीय",
    "vidhyut": "विद्युत",
    "vihit": "विहित",
    "vijay": "विजय",
    "vikrikar": "विक्रीकर",
    "viman": "विमान",
    "vinayak": "विनायक",
    "vitthal": "विठ्ठल",
    "vitbhatti": "वीटभट्टी",
    "vrundavan": "वृंदावन",
    "wani": "वणी",
    "wavare": "वावरे",
    "workshop": "वर्कशॉप",
    "yamuna": "यमुना",
    "yashwant": "यशवंत",
    "aakash": "आकाश",
    "aazad": "आझाद",
    "abhiyanta": "अभियंता",
    "adivasi": "आदिवासी",
    "agency": "एजन्सी",
    "airforce": "एअरफोर्स",
    "akshay": "अक्षय",
    "amrapali": "आम्रपाली",
    "amrutdham": "अमृतधाम",
    "andhshala": "अंधशाळा",
    "anjaneri": "अंजनेरी",
    "anuradha": "अनुराधा",
    "army": "आर्मी",
    "ashirwad": "आशीर्वाद",
    "ashoka": "अशोका",
    "ashokstambh": "अशोकस्तंभ",
    "ayodhya": "अयोध्या",
    "ayukt": "आयुक्त",
    "bafna": "बाफना",
    "bajrang": "बजरंग",
    "balaji": "बालाजी",
    "balwant": "बळवंत",
    "bank": "बँक",
    "bapu": "बापू",
    "bhairavnath": "भैरवनाथ",
    "bhakti": "भक्ती",
    "bharat": "भारत",
    "bhavani": "भवानी",
    "bhujbal": "भुजबळ",
    "bodke": "बोडके",
    "bogda": "बोगदा",
    "borade": "बोराडे",
    "bramha": "ब्रह्मा",
    "brigade": "ब्रिगेड",
    "bungalow": "बंगला",
    "bungla": "बंगला",
    "bypass": "बायपास",
    "cancer": "कॅन्सर",
    "carbon": "कार्बन",
    "cement": "सिमेंट",
    "chakradhar": "चक्रधर",
    "chincholi": "चिंचोली",
    "chopda": "चोपडा",
    "chowki": "चौकी",
    "chunchale": "चुंचाळे",
    "city": "सिटी",
    "club": "क्लब",
    "dairy": "डेअरी",
    "dam": "धरण",
    "darana": "दारणा",
    "dargah": "दर्गा",
    "dasak": "दसक",
    "dhruv": "ध्रुव",
    "dhatrak": "धात्रक",
    "dongre": "डोंगर",
    "dr": "डॉक्टर",
    "dudh": "दूध",
    "durga": "दुर्गा",
    "durgamata": "दुर्गामाता",
    "dyaneshwar": "ज्ञानेश्वर",
    "ekalhara": "एकलहरे",
    "electric": "इलेक्ट्रिक",
    "empire": "एम्पायर",
    "engg": "अभियांत्रिकी",
    "express": "एक्सप्रेस",
    "falke": "फाळके",
    "fire": "अग्निशामक",
    "force": "फोर्स",
    "fravashi": "फ्रावाशी",
    "fule": "फुले",
    "gadge": "गाडगे",
    "gajpanth": "गजपंथ",
    "ganjmal": "गंजमाळ",
}

# Rule-based phonetic Roman-to-Devanagari transliteration engine
CONSONANT_MAP = [
    ("kh", "ख"), ("gh", "घ"), ("chh", "छ"), ("ch", "च"),
    ("jh", "झ"), ("th", "थ"), ("dh", "ध"), ("ph", "फ"),
    ("bh", "भ"), ("sh", "श"), ("shh", "ष"), ("gn", "ज्ञ"),
    ("k", "क"), ("g", "ग"), ("c", "क"), ("j", "ज"),
    ("t", "त"), ("d", "द"), ("n", "न"), ("p", "प"),
    ("f", "फ"), ("b", "ब"), ("m", "म"), ("y", "य"),
    ("r", "र"), ("l", "ल"), ("v", "व"), ("w", "व"),
    ("s", "स"), ("h", "ह"), ("x", "क्स"), ("z", "झ")
]

VOWEL_MAP = [
    ("aa", "ा"), ("ee", "ी"), ("oo", "ू"), ("ai", "ै"),
    ("au", "ौ"), ("a", "ा"), ("i", "ि"), ("u", "ु"),
    ("e", "े"), ("o", "ो")
]

def transliterate_word_to_marathi(word: str) -> str:
    """Translates or transliterates a single clean English token into Marathi Devanagari."""
    w_low = word.lower().strip()
    if not w_low:
        return ""
    
    # Strip dots from abbreviations (e.g. 'c.c.a.' -> 'cca', 'r.t.o.' -> 'rto', 'm.s.e.b' -> 'mseb')
    w_clean = re.sub(r'[\.]', '', w_low)

    # 1. Exact match in transit dictionary
    if w_clean in TRANSIT_TERMS_DICT:
        return TRANSIT_TERMS_DICT[w_clean]
    
    # 2. Exact match in proper localities dictionary
    if w_clean in PROPER_LOCALITIES_DICT:
        return PROPER_LOCALITIES_DICT[w_clean]

    # Known abbreviations
    abbr_map = {
        "cbs": "सीबीएस",
        "kbt": "केबीटी",
        "ccm": "सीसीएम",
        "abb": "एबीबी",
        "abt": "एबीटी",
        "midc": "एमआयडीसी",
        "rto": "आरटीओ",
        "nmc": "एनएमसी",
        "msrtc": "एसटी",
        "st": "एसटी",
        "byk": "बीवायके",
        "hpt": "एचपीटी",
        "ycm": "वायसीएम",
        "ycmou": "वायसीएमओयू",
        "iti": "आयटीआय",
        "zp": "झेडपी",
        "xlo": "एक्सएलओ",
        "cca": "सीसीए",
        "mseb": "एमएसईबी",
        "hal": "एचएएल",
        "adi": "एडीआय",
        "mpa": "एमपीए"
    }
    if w_clean in abbr_map:
        return abbr_map[w_clean]

    # Digits
    if w_low.isdigit():
        return w_low

    # Locality suffixes (-gaon, -rao)
    if w_clean.endswith("gaon") and len(w_clean) > 4:
        stem = w_clean[:-4]
        return transliterate_word_to_marathi(stem) + "गाव"
    if w_clean.endswith("rao") and len(w_clean) > 3:
        stem = w_clean[:-3]
        return transliterate_word_to_marathi(stem) + "राव"

    # Fallback: Simple transliteration rule for local Marathi surnames/places
    result = []
    i = 0
    w_len = len(w_low)
    
    # Initial vowel check
    init_vowels = {
        "aa": "आ", "a": "अ", "ee": "ई", "i": "इ",
        "oo": "ऊ", "u": "उ", "e": "ए", "ai": "ऐ",
        "o": "ओ", "au": "औ"
    }
    for iv, dv in sorted(init_vowels.items(), key=lambda x: -len(x[0])):
        if w_low.startswith(iv):
            result.append(dv)
            i += len(iv)
            break

    while i < w_len:
        # Match consonant
        matched_c = None
        c_len = 0
        for eng_c, dev_c in CONSONANT_MAP:
            if w_low[i:].startswith(eng_c):
                matched_c = dev_c
                c_len = len(eng_c)
                break
        
        if matched_c:
            result.append(matched_c)
            i += c_len
            
            # Match succeeding vowel
            matched_v = None
            v_len = 0
            for eng_v, dev_v in VOWEL_MAP:
                if w_low[i:].startswith(eng_v):
                    matched_v = dev_v
                    v_len = len(eng_v)
                    break
            if matched_v:
                # Do not append 'ा' for short 'a' at end of word in Marathi
                if matched_v == "ा" and i + v_len == w_len:
                    pass
                else:
                    result.append(matched_v)
                i += v_len
        else:
            # Skip unmapped character or copy
            if w_low[i].isalnum():
                result.append(w_low[i])
            i += 1

    dev_word = "".join(result)
    return dev_word if dev_word else word


def clean_station_name(raw_name: str) -> str:
    """Strips direction markers (U)/(D), numbers, and cleans whitespace."""
    s = raw_name
    for pattern in [r'\(U\)', r'\(D\)', r'\( U \)', r'\( D \)', r'\(Up\)', r'\(Down\)']:
        s = re.sub(pattern, '', s, flags=re.IGNORECASE)
    s = s.replace('/', ' / ')
    # Clean glued digits (e.g. 'Adgaon Naka1' -> 'Adgaon Naka 1', 'Phata1' -> 'Phata 1')
    s = re.sub(r'([a-zA-Z])([0-9])', r'\1 \2', s)
    # Clean L&T and corporate brandings
    s = re.sub(r'\bl\s*&\s*t\b', 'L and T', s, flags=re.IGNORECASE)
    # Clean dataset typos and joined abbreviations
    s = re.sub(r'\bz\.p\.?\s*office\b', 'ZP Office', s, flags=re.IGNORECASE)
    s = re.sub(r'\bgoan\b', 'gaon', s, flags=re.IGNORECASE)
    s = re.sub(r'\bsoangaon\b', 'sonegaon', s, flags=re.IGNORECASE)
    s = re.sub(r'\btilhoali\b', 'tilholi', s, flags=re.IGNORECASE)
    s = re.sub(r'\baringlae\b', 'aringale', s, flags=re.IGNORECASE)
    s = re.sub(r'\bfheboan\b', 'phoebon', s, flags=re.IGNORECASE)
    s = re.sub(r'\bharianand\b', 'harinand', s, flags=re.IGNORECASE)
    s = re.sub(r'\btibetian\b', 'tibetan', s, flags=re.IGNORECASE)
    s = re.sub(r'\s+', ' ', s)
    return s.strip()


def generate_marathi_station_name(clean_name: str) -> str:
    """Generates natural Marathi station name from clean English station name."""
    # Special overrides for famous hubs
    overrides = {
        "CBS": "सीबीएस",
        "CBS 1": "सीबीएस १",
        "CBS 2": "सीबीएस २",
        "CBS 3": "सीबीएस ३",
        "CBS/Mela Stand": "सीबीएस (मेळा स्टँड)",
        "Nimani": "निमाणी",
        "Nimani Bus Stand": "निमाणी बस स्थानक",
        "Tapovan": "तपोवन",
        "Tapovan Terminus": "तपोवन टर्मिनस",
        "Panchavati Karanja": "पंचवटी कारंजा",
        "Panchavati Depot Corner": "पंचवटी डेपो कॉर्नर",
        "Nashik Road": "नाशिक रोड",
        "Nashik Road Railway Station": "नाशिक रोड रेल्वे स्थानक",
        "Datta Mandir (Nashik Road)": "दत्त मंदिर (नाशिक रोड)",
        "Datta Mandir": "दत्त मंदिर",
        "Shalimar": "शालिमार",
        "Shalimar Chowk": "शालिमार चौक",
        "Dwarka": "द्वारका",
        "Dwarka Circle": "द्वारका सर्कल",
        "Kathe Galli Signal": "काठे गल्ली सिग्नल",
        "Mahamarg": "महामार्ग",
        "Mumbai Naka": "मुंबई नाका",
        "Civil Hospital": "जिल्हा सामान्य रुग्णालय (सिव्हिल)",
        "Bytco": "बायको रुग्णालय",
        "City Centre Mall": "सिटी सेंटर मॉल (सीसीएम)",
        "K.K.Wagh College": "के.के. वाघ कॉलेज",
        "KBT Circle": "केबीटी सर्कल",
        "A.B.B Circle": "एबीबी सर्कल",
        "Thatte Nagar": "थत्ते नगर",
        "Vidya Vikas Circle": "विद्या विकास सर्कल",
        "Mahatmanagar": "महात्मा नगर",
        "Parijat Nagar": "पारिजात नगर",
        "College Road": "कॉलेज रोड",
        "Gangapur Gaon": "गंगापूर गाव",
        "Satpur Colony": "सातपूर कॉलनी",
        "Ambad Gaon": "अंबड गाव",
        "Mhasrul": "म्हसरूळ",
        "Pathardi Gaon": "पाथर्डी गाव",
        "Pathardi Phata": "पाथर्डी फाटा",
        "Indira Nagar": "इंदिरा नगर",
        "Ashok Nagar": "अशोक नगर",
        "Muktidham": "मुक्तीधाम",
        "Someshwar": "सोमेश्वर",
        "Ramkund": "रामकुंड",
        "Sula Vineyards": "सुला वाइनयार्ड्स",
        "Thakkar Bazaar": "ठक्कर बाजार (नवीन सीबीएस)",
        "Ozar": "ओझर",
        "Dindori": "दिंडोरी",
        "Chandori": "चांदोरी",
        "Deolali": "देवळाली कॅम्प",
        "Bhagur": "भगूर",
        "Makhmalabad": "मखमलाबाद",
        "Girnare": "गिरणारे",
        "Adgaon": "आडगाव",
        "Aadgaon": "आडगाव",
        "Bardan Phata": "बरदान फाटा",
        "Anandavalli": "आनंदवल्ली",
        "Aanandavalli": "आनंदवल्ली",
        "Canada Corner": "कॅनडा कॉर्नर",
        "Upnagar": "उपनगर",
    }
    
    clean_stripped = clean_name.strip()
    if clean_stripped in overrides:
        return overrides[clean_stripped]
    
    tokens = re.split(r'(\s+|/|\(|\)|-)', clean_stripped)
    out_tokens = []
    for t in tokens:
        if not t or t.isspace() or t in ('/', '(', ')', '-'):
            out_tokens.append(t)
        else:
            mr_token = transliterate_word_to_marathi(t)
            out_tokens.append(mr_token)
    
    result = "".join(out_tokens).strip()
    # Normalize extra spaces around punctuation
    result = re.sub(r'\s+', ' ', result)
    result = result.replace(' ( ', ' (').replace(' ) ', ') ')
    return result


def build_stops_master():
    """Generates data/stops_master.json by indexing all unique CityLinc stops."""
    from backend.app.services.location_service import location_service
    from backend.app.services.citylinc_knowledge import LOCATION_ALIASES

    # Verified Landmark Hubs with their Marathi & English metadata and station IDs
    LANDMARK_HUBS = {
        "cbs": {
            "display_name_en": "CBS (Central Bus Stand)",
            "display_name_mr": "सीबीएस (मध्यवर्ती बस स्थानक)",
            "station_ids": [82, 313, 315, 317, 955, 975, 1017, 1184, 1590],
            "sample_stops": ["New CBS/Civil Hospital(D)", "CBS 3 (U)", "CBS 2 (D)", "CBS 1 (U)"],
            "aliases_mr": ["सीबीएस", "सी बी एस", "सी.बी.एस.", "सी. बी. एस.", "सीव्हीएस", "सीव्हीएसएस", "मेळा स्टँड", "मध्यवर्ती बस स्थानक", "मेला", "मेळा", "मेळा बस स्थानक", "जुने सीबीएस", "जुना सीबीएस"],
            "aliases_en": ["cbs", "c.b.s.", "c b s", "central bus stand", "mela stand", "mela bus stand", "old cbs"]
        },
        "nimani": {
            "display_name_en": "Nimani Bus Stand (Panchavati Depot / Karanja)",
            "display_name_mr": "निमाणी बस स्थानक (पंचवटी डेपो / कारंजा)",
            "station_ids": [691, 694, 704, 707, 956, 1194],
            "sample_stops": ["Panchavati Depot Corner (U)", "Panchavati Depot Corner (D)", "Panchavati Karanja 1 (U)", "Panchavati Karanja (D)"],
            "aliases_mr": ["निमाणी", "निमानी", "निमाणी बस स्थानक", "निम्मणी", "निम्मानी", "पंचवटी डेपो"],
            "aliases_en": ["nimani", "nimani bus stand", "panchavati depot"]
        },
        "panchavati": {
            "display_name_en": "Panchavati Karanja",
            "display_name_mr": "पंचवटी कारंजा",
            "station_ids": [704, 707, 956],
            "sample_stops": ["Panchavati Karanja (D)", "Panchavati Karanja 1 (U)", "Panchavati Karanja 2 (U)"],
            "aliases_mr": ["पंचवटी", "पंचवटी कारंजा", "पंचवटी चौक", "रामकुंड"],
            "aliases_en": ["panchavati", "panchavati karanja", "panchawati"]
        },
        "kbt circle": {
            "display_name_en": "KBT Circle (Thatte Nagar / Vidya Vikas Circle)",
            "display_name_mr": "केबीटी सर्कल (थत्ते नगर / विद्या विकास सर्कल)",
            "station_ids": [122, 1108, 582, 1109],
            "sample_stops": ["Thatte Nagar (D)", "Thatte Nagar (U)", "Vidya Vikas Circle (D)", "Vidya Vikas Circle (U)"],
            "aliases_mr": ["केबीटी सर्कल", "केबीटी", "के बी टी", "के बी टी सर्कल", "केबीटी चौक"],
            "aliases_en": ["kbt circle", "kbt", "k b t circle", "k.b.t. circle", "kbt chowk"]
        },
        "ccm": {
            "display_name_en": "City Centre Mall (CCM / Sambhaji Chowk)",
            "display_name_mr": "सिटी सेंटर मॉल (सीसीएम / संभाजी चौक)",
            "station_ids": [392, 448, 449],
            "sample_stops": ["City Centre Mall", "Chhatrapati Sambhaji Maharaj Chowk (U)", "Chhatrapati Sambhaji Maharaj Chowk (D)"],
            "aliases_mr": ["सीसीएम", "सी सी एम", "सिटी सेंटर मॉल", "सिटी सेन्टर मॉल", "संभाजी चौक"],
            "aliases_en": ["ccm", "city centre mall", "city center mall", "sambhaji chowk"]
        },
        "abt circle": {
            "display_name_en": "ABB / ABT Circle (Mahatmanagar / Parijat Nagar)",
            "display_name_mr": "एबीबी / एबीटी सर्कल (महात्मा नगर / पारिजात नगर)",
            "station_ids": [195, 192, 676, 1008],
            "sample_stops": ["Mahatmanagar (U)", "Mahatmanagar (D)", "Parijat Nagar (U)", "Parijat Nagar (D)"],
            "aliases_mr": ["एबीबी सर्कल", "एबीबी", "एबीटी सर्कल", "एबीटी", "महात्मा नगर", "पारिजात नगर"],
            "aliases_en": ["abb circle", "abb", "abt circle", "abt", "mahatmanagar", "parijat nagar"]
        },
        "dwarka": {
            "display_name_en": "Dwarka Circle (Kathe Galli / Nagji Hospital)",
            "display_name_mr": "द्वारका सर्कल (काठे गल्ली / नागजी हॉस्पिटल)",
            "station_ids": [497, 1078, 1049, 1050, 1287],
            "sample_stops": ["Kathe Galli Signal", "Nagji Hospital (U)", "Nagji Hospital (D)"],
            "aliases_mr": ["द्वारका", "द्वारका सर्कल", "द्वारका चौक"],
            "aliases_en": ["dwarka", "dwarka circle", "dwarka chowk"]
        },
        "nashik road": {
            "display_name_en": "Nashik Road Railway Station",
            "display_name_mr": "नाशिक रोड रेल्वे स्टेशन",
            "station_ids": [787, 1440, 529, 530, 1683],
            "sample_stops": ["Nashik Road Railway Station", "Nashik Road Depot", "Datta Mandir (Nashik Road) (U)", "Datta Mandir (Nashik Road) (D)"],
            "aliases_mr": ["नाशिक रोड", "नासिक रोड", "रेल्वे स्टेशन", "नाशिकरोड", "नाशिक रोड स्टेशन"],
            "aliases_en": ["nashik road", "railway station", "nashikroad", "nasik road"]
        },
        "datta mandir": {
            "display_name_en": "Datta Mandir (Nashik Road)",
            "display_name_mr": "दत्त मंदिर (नाशिक रोड)",
            "station_ids": [529, 530],
            "sample_stops": ["Datta Mandir (Nashik Road) (D)", "Datta Mandir (Nashik Road) (U)"],
            "aliases_mr": ["दत्त मंदिर", "दत्त मंदीर", "दत्तमंदिर", "दत्ता मंदिर", "दत्ता मंदीर", "दत्तामंदिर", "दत्त मंदिर नाशिक रोड"],
            "aliases_en": ["datta mandir", "datta mandir nashik road"]
        },
        "mumbai naka": {
            "display_name_en": "Mumbai Naka (Mahamarg Bus Stand)",
            "display_name_mr": "मुंबई नाका (महामार्ग बस स्थानक)",
            "station_ids": [202, 887, 950, 951],
            "sample_stops": ["Mahamarg (D)", "Mahamarg (U)", "Mahamarg 1 (U)", "Mahamarg 2 (D)"],
            "aliases_mr": ["मुंबई नाका", "मुंबई नाक्याला", "मुंबई नाक्या", "महामार्ग", "महामार्ग बस स्थानक", "महामार्ग बस स्टँड"],
            "aliases_en": ["mumbai naka", "mumbainaka", "mahamarg", "mahamarg bus stand"]
        },
        "shalimar": {
            "display_name_en": "Shalimar Chowk",
            "display_name_mr": "शालिमार चौक",
            "station_ids": [384, 532, 706, 898, 1051, 1099, 1406, 1407],
            "sample_stops": ["Shalimar (D)", "Shalimar (U)", "Shalimar 1 (U)"],
            "aliases_mr": ["शालिमार", "शालीमार", "शालिमार चौक", "शालीमार चौक"],
            "aliases_en": ["shalimar", "shalimar chowk"]
        },
        "muktidham": {
            "display_name_en": "Muktidham Mandir (Nashik Road)",
            "display_name_mr": "मुक्तीधाम मंदिर (नाशिक रोड)",
            "station_ids": [529, 530],
            "sample_stops": ["Datta Mandir (Nashik Road) (D)", "Datta Mandir (Nashik Road) (U)"],
            "aliases_mr": ["मुक्तीधाम", "मुक्तिधाम", "मुक्तीधाम मंदिर", "मुक्तिधाम मंदिर"],
            "aliases_en": ["muktidham", "muktidham mandir", "muktidham temple"]
        },
        "byk college": {
            "display_name_en": "BYK College (HPT College / College Road)",
            "display_name_mr": "बीवायके कॉलेज (एचपीटी कॉलेज / कॉलेज रोड)",
            "station_ids": [721, 1011],
            "sample_stops": ["HPT College (U)", "HPT College (D)"],
            "aliases_mr": ["बीवायके", "बीवायके कॉलेज", "बी.वाय.के.", "एचपीटी", "एचपीटी कॉलेज"],
            "aliases_en": ["byk college", "byk", "hpt college", "hpt", "b.y.k. college"]
        },
        "college road": {
            "display_name_en": "College Road (HPT College / Model Colony)",
            "display_name_mr": "कॉलेज रोड (एचपीटी कॉलेज / मॉडेल कॉलनी)",
            "station_ids": [721, 1011, 28, 1010],
            "sample_stops": ["HPT College (U)", "HPT College (D)", "Bhosla College/Model Colony (U)", "Bhosla College/Model Colony (D)"],
            "aliases_mr": ["कॉलेज रोड"],
            "aliases_en": ["college road"]
        },
        "ramkund": {
            "display_name_en": "Ramkund / Godavari Ghat (Panchavati Karanja)",
            "display_name_mr": "रामकुंड / गोदावरी घाट (पंचवटी कारंजा)",
            "station_ids": [704, 707, 956],
            "sample_stops": ["Panchavati Karanja (D)", "Panchavati Karanja 1 (U)", "Panchavati Karanja 2 (U)"],
            "aliases_mr": ["रामकुंड", "गोदावरी घाट", "काळाराम मंदिर", "काळाराम"],
            "aliases_en": ["ramkund", "godavari ghat", "kalaram mandir"]
        },
        "someshwar": {
            "display_name_en": "Someshwar Mandir",
            "display_name_mr": "सोमेश्वर मंदिर",
            "station_ids": [290],
            "sample_stops": ["Someshwar (D)"],
            "aliases_mr": ["सोमेश्वर", "सोमेश्वर मंदिर", "सोमेश्वर धबधबा"],
            "aliases_en": ["someshwar", "someshwar mandir", "someshwar waterfall"]
        },
        "kk wagh": {
            "display_name_en": "K.K. Wagh College",
            "display_name_mr": "के.के. वाघ कॉलेज",
            "station_ids": [101, 103, 1787, 1788],
            "sample_stops": ["K.K.Wagh College (U)", "K.K.Wagh College (D)"],
            "aliases_mr": ["केके वाघ", "के.के. वाघ", "के के वाघ", "केके वाघ कॉलेज"],
            "aliases_en": ["kk wagh", "k.k. wagh", "kk wagh college", "k.k. wagh college"]
        },
        "rajiv gandhi bhavan": {
            "display_name_en": "Rajiv Gandhi Bhavan (NMC Headquarters)",
            "display_name_mr": "राजीव गांधी भवन (मनपा मुख्यालय)",
            "station_ids": [561, 1016],
            "sample_stops": ["Rajiv Gandhi Bhavan (U)", "Rajiv Gandhi Bhavan (D)"],
            "aliases_mr": ["राजीव गांधी भवन", "महानगरपालिका मुख्यालय", "मनपा मुख्यालय", "राजीव गांधी भवन नाशिक"],
            "aliases_en": ["rajiv gandhi bhavan", "nmc headquarters"]
        },
        "sula": {
            "display_name_en": "Sula Vineyards (Govardhan)",
            "display_name_mr": "सुला वाइनयार्ड्स (गोवर्धन)",
            "station_ids": [658],
            "sample_stops": ["Govardhan (D)"],
            "aliases_mr": ["सुला", "सुला वाइनयार्ड", "सुला वाइनयार्ड्स", "गोवर्धन"],
            "aliases_en": ["sula", "sula vineyards", "govardhan"]
        }
    }

    stations = location_service.stations_by_id
    master_records = []
    
    for sid, st in sorted(stations.items()):
        raw_name = st.get("name", "")
        clean_name = clean_station_name(st.get("clean_name", raw_name))
        name_mr = generate_marathi_station_name(clean_name)
        
        # Determine direction
        direction = st.get("direction", "CIRCULAR")
        if "(U)" in raw_name or " (U)" in raw_name:
            direction = "UP"
        elif "(D)" in raw_name or " (D)" in raw_name:
            direction = "DOWN"
            
        clean_key = re.sub(r'[^a-zA-Z0-9\u0900-\u097F]', '', clean_name).lower()
        
        # Compile aliases
        aliases_mr: Set[str] = {name_mr}
        aliases_en: Set[str] = {clean_name, clean_name.lower()}
        
        # Attach landmark aliases if station is part of a landmark hub
        for hub_key, hub_data in LANDMARK_HUBS.items():
            if sid in hub_data["station_ids"]:
                aliases_mr.update(hub_data["aliases_mr"])
                aliases_en.update(hub_data["aliases_en"])
        
        # Check LOCATION_ALIASES
        for canonical, alias_list in LOCATION_ALIASES.items():
            if canonical in clean_name.lower() or any(a.lower() in clean_name.lower() for a in alias_list if len(a) >= 4):
                for a in alias_list:
                    if re.search(r'[\u0900-\u097F]', a):
                        aliases_mr.add(a)
                    else:
                        aliases_en.add(a.lower())

        record = {
            "station_id": sid,
            "raw_name": raw_name,
            "name_en": clean_name,
            "name_mr": name_mr,
            "name_hi": name_mr,
            "direction": direction,
            "lat": st.get("lat"),
            "lon": st.get("lon"),
            "clean_key": clean_key,
            "passing_routes": st.get("passing_routes", []),
            "aliases_mr": sorted(list(aliases_mr)),
            "aliases_en": sorted(list(aliases_en))
        }
        master_records.append(record)

    master_payload = {
        "version": "2.0",
        "description": "CityLinc Nashik Verified Bilingual Transit Stops & Landmarks Master Registry",
        "total_stops": len(master_records),
        "landmarks": LANDMARK_HUBS,
        "stops": master_records
    }

    out_path = os.path.join("data", "stops_master.json")
    with open(out_path, "w", encoding="utf-8") as f:
        json.dump(master_payload, f, ensure_ascii=False, indent=2)
        
    print(f"✅ Generated {out_path} with {len(master_records)} bilingual stops and {len(LANDMARK_HUBS)} verified landmarks.")


if __name__ == "__main__":
    build_stops_master()
