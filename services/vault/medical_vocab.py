"""Starter vocabularies for medical documents in English and Hebrew.

Each row maps the spellings a document uses to one coded concept: ICD-10 for
conditions, ATC for medicines, LOINC for laboratory tests. A code is left
empty where one spelling covers several codes. The lists are a starting set,
not a clinical terminology; a term that is not here is kept as printed and
shown uncoded.

``VOCAB_VERSION`` is part of every report's input hash. Change it with any
edit to these tables.
"""

from __future__ import annotations

from typing import Dict, List, Tuple

VOCAB_VERSION = "2"

# (canonical name, ICD-10, English spellings, Hebrew spellings, is a symptom)
CONDITIONS: List[Tuple[str, str, Tuple[str, ...], Tuple[str, ...], bool]] = [
    ("Hypertension", "I10", ("hypertension", "high blood pressure", "htn"), ("יתר לחץ דם", "לחץ דם גבוה"), False),
    ("Type 2 diabetes mellitus", "E11", ("type 2 diabetes mellitus", "type 2 diabetes", "type ii diabetes", "t2dm", "niddm"),
     ("סוכרת סוג 2", "סוכרת מסוג 2", "סכרת סוג 2"), False),
    ("Type 1 diabetes mellitus", "E10", ("type 1 diabetes mellitus", "type 1 diabetes", "t1dm", "iddm"),
     ("סוכרת סוג 1", "סוכרת מסוג 1", "סוכרת נעורים"), False),
    ("Diabetes mellitus", "E14", ("diabetes mellitus", "diabetes", "diabetic"), ("סוכרת", "סכרת"), False),
    ("Diabetic nephropathy", "E11.2", ("diabetic nephropathy",), ("נפרופתיה סוכרתית",), False),
    ("Atrial fibrillation", "I48", ("atrial fibrillation", "a-fib", "afib"), ("פרפור פרוזדורים", "פרפור עליות"), False),
    ("Ischaemic heart disease", "I25", ("ischemic heart disease", "ischaemic heart disease", "coronary artery disease",
                                        "coronary heart disease", "ihd", "cad"),
     ("מחלת לב איסכמית", "מחלת לב כלילית", "מחלה כלילית"), False),
    ("Myocardial infarction", "I21", ("myocardial infarction", "heart attack", "stemi", "nstemi"),
     ("אוטם שריר הלב", "התקף לב"), False),
    ("Heart failure", "I50", ("heart failure", "congestive heart failure", "chf"), ("אי ספיקת לב",), False),
    ("Stroke", "I64", ("stroke", "cerebrovascular accident", "cva"), ("שבץ מוחי", "אירוע מוחי", "שבץ"), False),
    ("Transient ischaemic attack", "G45.9", ("transient ischemic attack", "transient ischaemic attack", "tia"),
     ("אירוע מוחי חולף",), False),
    ("Chronic kidney disease", "N18", ("chronic kidney disease", "chronic renal failure", "chronic renal disease", "ckd"),
     ("אי ספיקת כליות כרונית", "מחלת כליות כרונית", "אי ספיקת כליות"), False),
    ("Hypothyroidism", "E03.9", ("hypothyroidism", "underactive thyroid"), ("תת פעילות בלוטת התריס", "תת תריסיות", "היפותירואידיזם"), False),
    ("Hyperthyroidism", "E05", ("hyperthyroidism", "thyrotoxicosis"), ("יתר פעילות בלוטת התריס", "היפרתירואידיזם"), False),
    ("Hyperlipidaemia", "E78.5", ("hyperlipidemia", "hyperlipidaemia", "dyslipidemia", "dyslipidaemia", "hypercholesterolemia",
                                  "high cholesterol"),
     ("יתר שומנים בדם", "היפרליפידמיה", "דיסליפידמיה", "כולסטרול גבוה"), False),
    ("Obstructive sleep apnoea", "G47.3", ("obstructive sleep apnea", "obstructive sleep apnoea", "sleep apnea", "sleep apnoea", "osa"),
     ("דום נשימה בשינה", "דום נשימה חסימתי בשינה"), False),
    ("Chronic obstructive pulmonary disease", "J44", ("chronic obstructive pulmonary disease", "copd", "emphysema"),
     ("מחלת ריאות חסימתית כרונית", "אמפיזמה"), False),
    ("Asthma", "J45", ("asthma",), ("אסתמה", "אסטמה", "קצרת"), False),
    ("Obesity", "E66", ("obesity", "obese"), ("השמנת יתר", "השמנה"), False),
    ("Depression", "F32", ("depression", "major depressive disorder", "depressive episode"), ("דיכאון",), False),
    ("Anxiety disorder", "F41", ("anxiety disorder", "anxiety"), ("הפרעת חרדה", "חרדה"), False),
    ("Breast cancer", "C50", ("breast cancer", "carcinoma of breast", "breast carcinoma"), ("סרטן השד", "סרטן שד"), False),
    ("Prostate cancer", "C61", ("prostate cancer", "carcinoma of prostate"), ("סרטן הערמונית", "סרטן ערמונית"), False),
    ("Colon cancer", "C18", ("colon cancer", "colorectal cancer", "bowel cancer"), ("סרטן המעי הגס", "סרטן מעי גס"), False),
    ("Lung cancer", "C34", ("lung cancer",), ("סרטן הריאה", "סרטן ריאות", "סרטן ריאה"), False),
    ("Cancer (site not stated)", "C80", ("cancer", "malignancy", "malignant neoplasm", "carcinoma"),
     ("מחלת סרטן", "סרטן", "ממאירות", "מחלה ממארת"), False),
    ("Osteoporosis", "M81", ("osteoporosis",), ("אוסטאופורוזיס", "דלדול עצם"), False),
    ("Gout", "M10", ("gout",), ("שיגדון", "גאוט"), False),
    ("Epilepsy", "G40", ("epilepsy", "seizure disorder"), ("אפילפסיה", "מחלת הנפילה"), False),
    ("Multiple sclerosis", "G35", ("multiple sclerosis",), ("טרשת נפוצה",), False),
    ("Parkinson's disease", "G20", ("parkinson's disease", "parkinson disease", "parkinsonism"), ("פרקינסון",), False),
    ("Dementia", "F03", ("dementia",), ("דמנציה", "שיטיון"), False),
    ("Alzheimer's disease", "G30", ("alzheimer's disease", "alzheimer disease", "alzheimer's"), ("אלצהיימר",), False),
    ("Rheumatoid arthritis", "M06.9", ("rheumatoid arthritis",), ("דלקת מפרקים שגרונית",), False),
    ("Crohn's disease", "K50", ("crohn's disease", "crohn disease"), ("מחלת קרוהן", "קרוהן"), False),
    ("Ulcerative colitis", "K51", ("ulcerative colitis",), ("קוליטיס כיבית",), False),
    ("Gastro-oesophageal reflux disease", "K21", ("gastroesophageal reflux disease", "gastro-oesophageal reflux", "gerd", "reflux disease"),
     ("רפלוקס", "החזר ושטי"), False),
    ("Migraine", "G43", ("migraine",), ("מיגרנה",), False),
    ("Anaemia", "D64.9", ("anemia", "anaemia"), ("אנמיה",), False),
    ("Benign prostatic hyperplasia", "N40", ("benign prostatic hyperplasia", "bph"), ("הגדלה שפירה של הערמונית",), False),
    ("Cirrhosis of liver", "K74", ("cirrhosis", "liver cirrhosis"), ("שחמת הכבד", "שחמת"), False),
    ("Chest pain", "R07.4", ("chest pain",), ("כאבים בחזה", "כאב בחזה", "כאבי חזה"), True),
    ("Shortness of breath", "R06.0", ("shortness of breath", "dyspnea", "dyspnoea"), ("קוצר נשימה",), True),
    ("Syncope", "R55", ("syncope", "fainting"), ("עילפון", "סינקופה"), True),
]

# (generic name, ATC, English spellings and brands, Hebrew spellings and brands)
MEDICATIONS: List[Tuple[str, str, Tuple[str, ...], Tuple[str, ...]]] = [
    ("Metformin", "A10BA02", ("metformin", "glucophage", "glucomin"), ("מטפורמין", "גלוקופאז'", "גלוקופאז", "גלוקומין")),
    ("Apixaban", "B01AF02", ("apixaban", "eliquis"), ("אפיקסבן", "אליקוויס")),
    ("Rivaroxaban", "B01AF01", ("rivaroxaban", "xarelto"), ("ריברוקסבן", "קסרלטו")),
    ("Dabigatran", "B01AE07", ("dabigatran", "pradaxa"), ("דביגטרן", "פרדקסה")),
    ("Warfarin", "B01AA03", ("warfarin", "coumadin"), ("וורפרין", "קומדין")),
    ("Clopidogrel", "B01AC04", ("clopidogrel", "plavix"), ("קלופידוגרל", "פלביקס")),
    ("Aspirin", "", ("aspirin", "acetylsalicylic acid", "micropirin", "cartia"), ("אספירין", "מיקרופירין", "קרטיה")),
    ("Levothyroxine", "H03AA01", ("levothyroxine", "eltroxin", "euthyrox", "synthroid"), ("לבותירוקסין", "אלטרוקסין", "יוטירוקס")),
    ("Bisoprolol", "C07AB07", ("bisoprolol", "concor", "cardiloc"), ("ביסופרולול", "קונקור", "קרדילוק")),
    ("Metoprolol", "C07AB02", ("metoprolol", "lopresor"), ("מטופרולול", "לופרסור")),
    ("Atenolol", "C07AB03", ("atenolol", "normiten"), ("אטנולול", "נורמיטן")),
    ("Carvedilol", "C07AG02", ("carvedilol",), ("קרבדילול",)),
    ("Atorvastatin", "C10AA05", ("atorvastatin", "lipitor"), ("אטורבסטטין", "ליפיטור")),
    ("Rosuvastatin", "C10AA07", ("rosuvastatin", "crestor"), ("רוזובסטטין", "קרסטור")),
    ("Simvastatin", "C10AA01", ("simvastatin", "simvacor"), ("סימבסטטין", "סימבקור")),
    ("Amlodipine", "C08CA01", ("amlodipine", "norvasc"), ("אמלודיפין", "נורבסק")),
    ("Ramipril", "C09AA05", ("ramipril", "tritace"), ("רמיפריל", "טריטייס")),
    ("Enalapril", "C09AA02", ("enalapril", "enaladex"), ("אנלפריל", "אנלדקס")),
    ("Losartan", "C09CA01", ("losartan", "ocsaar"), ("לוסרטן", "אוקסאר")),
    ("Valsartan", "C09CA03", ("valsartan", "diovan"), ("ולסרטן", "דיובן")),
    ("Furosemide", "C03CA01", ("furosemide", "fusid", "lasix"), ("פורוסמיד", "פוסיד")),
    ("Hydrochlorothiazide", "C03AA03", ("hydrochlorothiazide", "hctz", "disothiazide"), ("הידרוכלורותיאזיד", "דיזותיאזיד")),
    ("Spironolactone", "C03DA01", ("spironolactone", "aldactone"), ("ספירונולקטון", "אלדקטון")),
    ("Digoxin", "C01AA05", ("digoxin",), ("דיגוקסין",)),
    ("Amiodarone", "C01BD01", ("amiodarone", "procor"), ("אמיודרון", "פרוקור")),
    ("Omeprazole", "A02BC01", ("omeprazole", "omepradex", "losec"), ("אומפרזול", "אומפרדקס", "לוסק")),
    ("Esomeprazole", "A02BC05", ("esomeprazole", "nexium"), ("אסומפרזול", "נקסיום")),
    ("Pantoprazole", "A02BC02", ("pantoprazole", "controloc"), ("פנטופרזול", "קונטרולוק")),
    ("Insulin glargine", "A10AE04", ("insulin glargine", "lantus", "toujeo"), ("אינסולין גלרגין", "לנטוס", "טוג'או")),
    ("Empagliflozin", "A10BK03", ("empagliflozin", "jardiance"), ("אמפגליפלוזין", "ג'ארדיאנס")),
    ("Dapagliflozin", "A10BK01", ("dapagliflozin", "forxiga"), ("דפגליפלוזין", "פורסיגה")),
    ("Sitagliptin", "A10BH01", ("sitagliptin", "januvia"), ("סיטגליפטין", "ג'נוביה")),
    ("Semaglutide", "A10BJ06", ("semaglutide", "ozempic"), ("סמגלוטייד", "אוזמפיק")),
    ("Liraglutide", "A10BJ02", ("liraglutide", "victoza"), ("לירגלוטייד", "ויקטוזה")),
    ("Gliclazide", "A10BB09", ("gliclazide", "diamicron"), ("גליקלזיד", "דיאמיקרון")),
    ("Prednisone", "H02AB07", ("prednisone",), ("פרדניזון",)),
    ("Salbutamol", "R03AC02", ("salbutamol", "albuterol", "ventolin"), ("סלבוטמול", "ונטולין")),
    ("Sertraline", "N06AB06", ("sertraline", "zoloft", "lustral"), ("סרטרלין", "זולופט", "לוסטרל")),
    ("Escitalopram", "N06AB10", ("escitalopram", "cipralex"), ("אסציטלופרם", "ציפרלקס")),
    ("Allopurinol", "M04AA01", ("allopurinol", "alloril"), ("אלופורינול", "אלוריל")),
    ("Paracetamol", "N02BE01", ("paracetamol", "acetaminophen", "acamol"), ("פרצטמול", "אקמול")),
    ("Ibuprofen", "M01AE01", ("ibuprofen", "nurofen", "advil"), ("איבופרופן", "נורופן", "אדוויל")),
    ("Amoxicillin", "J01CA04", ("amoxicillin", "moxypen"), ("אמוקסיצילין", "מוקסיפן")),
    ("Tamsulosin", "G04CA02", ("tamsulosin", "omnic"), ("טמסולוסין", "אומניק")),
    ("Alendronate", "M05BA04", ("alendronate", "alendronic acid", "fosalan"), ("אלנדרונט", "פוסלן")),
]

# (canonical name, LOINC, English spellings, Hebrew spellings,
#  {unit as normalised: (lowest, highest physically plausible value)})
# The first unit is assumed when the document prints none.
LABS: List[Tuple[str, str, Tuple[str, ...], Tuple[str, ...], Dict[str, Tuple[float, float]]]] = [
    ("HbA1c", "4548-4", ("hba1c", "hemoglobin a1c", "haemoglobin a1c", "glycated hemoglobin", "glycated haemoglobin", "a1c"),
     ("המוגלובין מסוכרר", "המוגלובין מסוכר"), {"%": (2.0, 20.0)}),
    ("Glucose", "2345-7", ("fasting glucose", "blood glucose", "glucose"), ("גלוקוז בצום", "גלוקוז", "סוכר בצום"),
     {"mg/dl": (10.0, 1500.0), "mmol/l": (0.5, 85.0)}),
    ("Creatinine", "2160-0", ("creatinine",), ("קריאטינין", "קראטינין"), {"mg/dl": (0.1, 25.0), "umol/l": (9.0, 2200.0)}),
    ("eGFR", "", ("egfr", "estimated gfr", "glomerular filtration rate"), ("קצב סינון גלומרולרי",), {"ml/min": (1.0, 200.0)}),
    ("LDL cholesterol", "2089-1", ("ldl cholesterol", "ldl-c", "ldl"), ("כולסטרול ldl", "כולסטרול רע"),
     {"mg/dl": (5.0, 600.0), "mmol/l": (0.1, 16.0)}),
    ("HDL cholesterol", "2085-9", ("hdl cholesterol", "hdl-c", "hdl"), ("כולסטרול hdl", "כולסטרול טוב"),
     {"mg/dl": (5.0, 200.0), "mmol/l": (0.1, 5.5)}),
    ("Total cholesterol", "2093-3", ("total cholesterol", "cholesterol"), ("כולסטרול כללי", "כולסטרול"),
     {"mg/dl": (30.0, 1000.0), "mmol/l": (0.8, 26.0)}),
    ("Triglycerides", "2571-8", ("triglycerides", "tg"), ("טריגליצרידים",), {"mg/dl": (10.0, 6000.0), "mmol/l": (0.1, 70.0)}),
    ("TSH", "3016-3", ("tsh", "thyroid stimulating hormone"), (), {"miu/l": (0.001, 500.0), "uiu/ml": (0.001, 500.0)}),
    ("Haemoglobin", "718-7", ("hemoglobin", "haemoglobin", "hgb", "hb"), ("המוגלובין",), {"g/dl": (2.0, 25.0)}),
    ("White blood cells", "6690-2", ("white blood cells", "wbc", "leukocytes"), ("תאי דם לבנים", "כדוריות לבנות"),
     {"k/ul": (0.1, 500.0), "10^9/l": (0.1, 500.0)}),
    ("Platelets", "777-3", ("platelets", "plt"), ("טסיות",), {"k/ul": (1.0, 2500.0), "10^9/l": (1.0, 2500.0)}),
    ("ALT", "1742-6", ("alt", "sgpt", "alanine aminotransferase"), (), {"u/l": (1.0, 20000.0)}),
    ("AST", "1920-8", ("ast", "sgot", "aspartate aminotransferase"), (), {"u/l": (1.0, 20000.0)}),
    ("Potassium", "2823-3", ("potassium",), ("אשלגן",), {"mmol/l": (1.0, 10.0), "meq/l": (1.0, 10.0)}),
    ("Sodium", "2951-2", ("sodium",), ("נתרן",), {"mmol/l": (90.0, 190.0), "meq/l": (90.0, 190.0)}),
    ("PSA", "2857-1", ("psa", "prostate specific antigen"), (), {"ng/ml": (0.0, 10000.0)}),
]

# Spellings of units, mapped to the normalised form used above and printed in the report.
UNIT_SPELLINGS: Dict[str, Tuple[str, str]] = {
    "%": ("%", "%"),
    "mg/dl": ("mg/dl", "mg/dL"),
    'מ"ג/ד"ל': ("mg/dl", "mg/dL"),
    "מ״ג/ד״ל": ("mg/dl", "mg/dL"),
    "מג/דל": ("mg/dl", "mg/dL"),
    "mmol/l": ("mmol/l", "mmol/L"),
    "umol/l": ("umol/l", "µmol/L"),
    "µmol/l": ("umol/l", "µmol/L"),
    "μmol/l": ("umol/l", "µmol/L"),
    "miu/l": ("miu/l", "mIU/L"),
    "uiu/ml": ("uiu/ml", "µIU/mL"),
    "µiu/ml": ("uiu/ml", "µIU/mL"),
    "ml/min": ("ml/min", "mL/min"),
    "ml/min/1.73m2": ("ml/min", "mL/min/1.73m²"),
    "g/dl": ("g/dl", "g/dL"),
    "u/l": ("u/l", "U/L"),
    "iu/l": ("u/l", "IU/L"),
    "k/ul": ("k/ul", "K/µL"),
    "10^9/l": ("10^9/l", "10⁹/L"),
    "meq/l": ("meq/l", "mEq/L"),
    "ng/ml": ("ng/ml", "ng/mL"),
}

# (canonical name, English spellings, Hebrew spellings)
PROCEDURES: List[Tuple[str, Tuple[str, ...], Tuple[str, ...]]] = [
    ("Coronary artery bypass graft", ("coronary artery bypass graft", "coronary artery bypass", "cabg", "bypass surgery"),
     ("ניתוח מעקפים", "מעקפים")),
    ("Percutaneous coronary intervention", ("percutaneous coronary intervention", "pci", "angioplasty", "coronary stent", "stenting"),
     ("צנתור טיפולי", "צנתור", "השתלת תומכן", "תומכן")),
    ("Pacemaker implantation", ("pacemaker",), ("קוצב לב", "השתלת קוצב")),
    ("Appendectomy", ("appendectomy", "appendicectomy"), ("כריתת תוספתן",)),
    ("Cholecystectomy", ("cholecystectomy",), ("כריתת כיס מרה", "כריתת כיס המרה")),
    ("Hysterectomy", ("hysterectomy",), ("כריתת רחם",)),
    ("Mastectomy", ("mastectomy",), ("כריתת שד",)),
    ("Knee replacement", ("knee replacement", "total knee arthroplasty"), ("החלפת ברך", "החלפת מפרק הברך")),
    ("Hip replacement", ("hip replacement", "total hip arthroplasty"), ("החלפת מפרק ירך", "החלפת מפרק הירך")),
    ("Cataract surgery", ("cataract surgery", "cataract extraction"), ("ניתוח קטרקט", "ניתוח ירוד")),
    ("Dialysis", ("dialysis", "hemodialysis", "haemodialysis"), ("דיאליזה", "המודיאליזה")),
    ("Chemotherapy", ("chemotherapy",), ("כימותרפיה", "טיפול כימי")),
    ("Radiotherapy", ("radiotherapy", "radiation therapy"), ("הקרנות", "טיפול קרינתי")),
]

# Section headings. A heading alone on a line opens a section; a heading
# followed by text on the same line covers that line only.
SECTION_HEADINGS: Dict[str, Tuple[str, ...]] = {
    "diagnoses": ("diagnoses", "diagnosis", "discharge diagnoses", "principal diagnosis", "active problems", "problem list",
                  "אבחנות", "אבחנה", "אבחנות פעילות", "אבחנות בשחרור"),
    "history": ("history", "past medical history", "medical history", "background", "past history",
                "רקע", "רקע רפואי", "מחלות רקע", "אנמנזה", "היסטוריה רפואית"),
    "family": ("family history", "רקע משפחתי", "סיפור משפחתי", "היסטוריה משפחתית", "אנמנזה משפחתית"),
    "medications": ("medications", "medications on discharge", "discharge medications", "current medications",
                    "regular medications", "medication", "טיפול תרופתי", "טיפול תרופתי קבוע", "תרופות", "תרופות קבועות",
                    "תרופות בשחרור", "טיפול קבוע"),
    "labs": ("laboratory results", "laboratory", "laboratory tests", "labs", "lab results", "blood tests",
             "בדיקות מעבדה", "מעבדה", "בדיקות דם", "תוצאות מעבדה"),
    "vitals": ("vitals", "vital signs", "physical examination", "examination", "מדדים", "סימנים חיוניים", "בדיקה גופנית"),
    "allergies": ("allergies", "allergy", "drug allergies", "רגישויות", "אלרגיות", "רגישות לתרופות", "אלרגיה"),
    "lifestyle": ("smoking", "alcohol", "habits", "social history", "עישון", "אלכוהול", "הרגלים"),
    "plan": ("plan", "recommendations", "follow-up", "follow up", "המלצות", "המשך טיפול", "תוכנית", "תכנית טיפול"),
}

# Titles and phrases that name the kind of document.
DOCUMENT_TYPES: List[Tuple[str, str, Tuple[str, ...]]] = [
    ("discharge_summary", "Discharge summary", ("discharge summary", "discharge letter", "סיכום אשפוז", "מכתב שחרור", "סיכום שחרור")),
    ("visit_summary", "Visit summary", ("visit summary", "clinic visit", "consultation summary", "סיכום ביקור", "סיכום ייעוץ")),
    ("lab_report", "Laboratory report", ("laboratory report", "lab report", "laboratory results report", "דו\"ח מעבדה",
                                         "תוצאות בדיקות מעבדה", "דוח מעבדה")),
    ("prescription", "Prescription", ("prescription", "מרשם")),
    ("imaging_report", "Imaging report", ("radiology report", "imaging report", "ct scan", "mri", "x-ray", "ultrasound",
                                          "פענוח", "דימות")),
]

# Words that put a finding on someone other than the customer.
RELATIVES_EN: Dict[str, str] = {
    "father": "father", "mother": "mother", "brother": "brother", "sister": "sister",
    "grandfather": "grandfather", "grandmother": "grandmother", "uncle": "uncle", "aunt": "aunt",
    "son": "son", "daughter": "daughter", "sibling": "sibling", "parent": "parent",
}
RELATIVES_HE: Dict[str, str] = {
    "אב": "father", "אבא": "father", "אביו": "father", "אביה": "father", "האב": "father",
    "אמא": "mother", "אמו": "mother", "אמה": "mother", "האם": "mother",
    "אח": "brother", "אחיו": "brother", "אחיה": "brother", "אחות": "sister", "אחותו": "sister", "אחותה": "sister",
    "סב": "grandfather", "סבא": "grandfather", "סבתא": "grandmother", "דוד": "uncle", "דודה": "aunt",
}
# "אם" is also "if"; it means mother only before one of these.
HE_MOTHER_FOLLOWERS: Tuple[str, ...] = ("נפטרה", "חולה", "אובחנה", "סובלת", "לקתה", "חלתה", "עם", "סבלה")
FAMILY_PHRASES: Tuple[str, ...] = ("family history", "in the family", "במשפחה", "רקע משפחתי", "סיפור משפחתי")

# Negation: the trigger comes before the finding, inside one clause.
# "rule out", "r/o", "suspected" and "possible" name a differential. They are not an affirmed condition.
NEGATION_BEFORE_EN: Tuple[str, ...] = (
    "no history of", "no known", "no evidence of", "no signs of", "no sign of", "negative for", "denies", "denied",
    "without", "ruled out", "rules out", "rule out", "r/o", "suspected", "possible", "free of", "not have", "no",
)
NEGATION_BEFORE_HE: Tuple[str, ...] = (
    "לא ידוע על", "לא ידועה", "לא ידוע", "אין עדות ל", "אין עדות", "לא נמצא", "לא נמצאה", "שולל", "שוללת", "ללא", "אין", "לא",
)
# Negation that follows the finding ("cancer was ruled out").
NEGATION_AFTER_EN: Tuple[str, ...] = ("was ruled out", "were ruled out", "ruled out", "not detected", "is unlikely")
NEGATION_AFTER_HE: Tuple[str, ...] = ("נשלל", "נשללה", "לא הודגם", "לא הודגמה")
HISTORICAL_EN: Tuple[str, ...] = ("history of", "s/p", "status post", "past", "previous", "resolved")
HISTORICAL_HE: Tuple[str, ...] = ("בעבר", "מצב לאחר", "לאחר", "עבר")
# Words that end the reach of a trigger.
CLAUSE_BREAKS: Tuple[str, ...] = (" but ", " however ", " except ", " אך ", " אבל ", " למעט ")
