#!/usr/bin/env python3
"""Measure what the data-assessment pipeline recovers from customer documents.

A fixed synthetic corpus (one fictional customer, eleven files across medical,
financial, credit, legal, employment and insurance) is uploaded through the
same call the Assessment Center upload route makes
(``AssessmentCenterService.upload_and_assess``). Every fact the pipeline
stores is compared with a hand-written ground truth. The report states per
domain how many expected data points were recovered, how many were stored with
a figure that is not theirs, how many stored facts match nothing, and how many
assert something the document denies or says about someone else. It also
counts how many expected data points are present in the text the pipeline read
from the file, which separates reading the page from understanding it.

The same files are then given to the second engine that scores uploads, AI
Risk Reports (``AIRiskReportsService.parse_file`` then ``analyze``), so its
classification and score can be read beside the Assessment Center result.

The run is isolated: documents and facts go to a temporary directory, no
database is opened, and nothing in the checkout is written. No external
provider is called. Scanned variants need ``tesseract`` with every language
the platform asks it for (``PHINS_OCR_LANGS``, default heb+eng+ara) and the
DejaVu fonts; without them they are reported as skipped, with the reason.

Usage:
  python3 scripts/run_data_assessment_baseline.py
  python3 scripts/run_data_assessment_baseline.py --json /tmp/baseline.json
  python3 scripts/run_data_assessment_baseline.py --markdown /tmp/baseline.md
  python3 scripts/run_data_assessment_baseline.py --dump-facts
  python3 scripts/run_data_assessment_baseline.py --self-check
"""

from __future__ import annotations

import argparse
import base64
import contextlib
import io
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import zipfile
from pathlib import Path
from typing import Any, Dict, List, Optional, Sequence, Tuple

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

CUSTOMER_ID = 'CUST-BASELINE-001'
# DejaVu Sans carries Hebrew glyphs; the mono face (used for the tables) does not.
FONT_SANS = '/usr/share/fonts/truetype/dejavu/DejaVuSans.ttf'
FONT_MONO = '/usr/share/fonts/truetype/dejavu/DejaVuSansMono.ttf'

# Fact types that describe the file, not the customer.
META_FACT_TYPES = ('document_meta', 'extraction_hint')


def _israeli_id(first_eight: str) -> str:
    total = 0
    for index, char in enumerate(first_eight):
        step = int(char) * (1 if index % 2 == 0 else 2)
        total += step if step < 10 else step - 9
    return first_eight + str((10 - total % 10) % 10)


NATIONAL_ID = _israeli_id('12345678')


# ── Corpus ────────────────────────────────────────────────────────────────────

MEDICAL_EN = f"""RAMBAM MEDICAL CENTER - DISCHARGE SUMMARY
Patient: Daniel Levi    ID: {NATIONAL_ID}    Date of birth: 14/03/1968    Sex: Male
Admission: 02/09/2026    Discharge: 07/09/2026    Department: Cardiology

DIAGNOSES
1. Atrial fibrillation, paroxysmal (ICD-10 I48.0)
2. Type 2 diabetes mellitus with diabetic nephropathy (E11.21)
3. Chronic kidney disease, stage 3a (N18.31)
4. Hypothyroidism (E03.9)

HISTORY
Coronary artery bypass graft (CABG x3) in 2019. No history of cancer.
Denies chest pain at rest.
Family history: father died of stroke at age 62; mother has breast cancer.
Smoking: ex-smoker, quit 2015 (20 pack-years). Alcohol: occasional.

MEDICATIONS ON DISCHARGE
Apixaban 5 mg twice daily
Metformin 850 mg twice daily
Levothyroxine 75 mcg once daily
Bisoprolol 2.5 mg once daily
Atorvastatin 40 mg at night

LABORATORY RESULTS
Test              Result   Units     Reference
HbA1c             8.2      %         4.0-5.6
Creatinine        1.6      mg/dL     0.7-1.3
eGFR              48       mL/min    >60
LDL cholesterol   131      mg/dL     <100
TSH               6.8      mIU/L     0.4-4.0

VITALS
Blood pressure 148/92 mmHg. Pulse 78. Height 176 cm, weight 94 kg (BMI 30.3).
Allergies: Penicillin (rash).
Echocardiogram: LVEF 45%. Follow-up: cardiology clinic in 4 weeks.
"""

MEDICAL_HE = f"""קופת חולים כללית - סיכום ביקור רפואי
שם המטופל: דניאל לוי    ת.ז. {NATIONAL_ID}    תאריך לידה: 14/03/1968
תאריך ביקור: 21/10/2026

אבחנות:
1. יתר לחץ דם
2. סוכרת סוג 2
3. דום נשימה בשינה
4. אי ספיקת כליות כרונית שלב 3

רקע: לא ידוע על מחלת סרטן. שולל כאבים בחזה. אב נפטר משבץ מוחי.
עישון: הפסיק לעשן בשנת 2015.

טיפול תרופתי קבוע:
מטפורמין 850 מ"ג פעמיים ביום
אליקוויס 5 מ"ג פעמיים ביום
אלטרוקסין 75 מק"ג פעם ביום

בדיקות מעבדה:
המוגלובין מסוכרר (HbA1c): 8.2%
קריאטינין: 1.6 מ"ג/ד"ל
לחץ דם: 148/92
BMI: 30.3

אחוזי נכות: 30% (ביטוח לאומי)
"""

BANK_HEADER = [
    ['Bank Hapoalim - Current account statement'],
    ['Account holder', 'Daniel Levi'],
    ['Account number', '12-345-678901'],
    ['IBAN', 'IL620108000000099999999'],
    ['Period', '01/09/2026 - 30/09/2026'],
    ['Opening balance', 18450.00],
    [],
    ['Date', 'Description', 'Debit', 'Credit', 'Balance'],
]
BANK_ROWS = [
    ['01/09/2026', 'Salary - Elbit Systems Ltd', None, 19193.50],
    ['02/09/2026', 'Mortgage payment - Bank Leumi', 5480.00, None],
    ['05/09/2026', 'Standing order - Harel Insurance', 612.00, None],
    ['10/09/2026', 'Credit card - Isracard', 7930.00, None],
    ['12/09/2026', 'Loan repayment - Mimun Yashir', 1850.00, None],
    ['15/09/2026', 'ATM withdrawal', 2000.00, None],
    ['20/09/2026', 'Rent income - apartment', None, 3200.00],
    ['25/09/2026', 'Returned direct debit - insufficient funds fee', 45.00, None],
    ['28/09/2026', 'Transfer to Keren Hishtalmut savings', 1500.00, None],
]

CREDIT_EN = f"""CREDIT DATA REPORT - BDI CREDIT BUREAU
Subject: Daniel Levi    ID: {NATIONAL_ID}    Report date: 01/11/2026
Credit score: 742 (scale 300-1000)    Risk grade: B

ACTIVE FACILITIES
Lender          Type         Original     Outstanding   Monthly   Status
Bank Leumi      Mortgage     1,200,000    864,300       5,480     Current
Mimun Yashir    Car loan     120,000      61,750        1,850     Current
Isracard        Credit card  30,000       14,200        -         Current
Bank Hapoalim   Overdraft    20,000       0             -         Current

NEGATIVE EVENTS (LAST 36 MONTHS)
1 returned direct debit (25/09/2026). No bankruptcies. No court-ordered collections.
2 late payments over 30 days (Isracard, 03/2025 and 07/2025).

Total outstanding debt: 940,250 ILS. Credit inquiries in the last 12 months: 3.
"""

LEGAL_EN = f"""IN THE MAGISTRATES' COURT IN TEL AVIV-YAFO
Civil Case No. 45871-03-26

Plaintiff: Daniel Levi (ID {NATIONAL_ID})
Defendant: Menora Mivtachim Insurance Ltd.

STATEMENT OF CLAIM
Nature of claim: Insurance - disability benefits (loss of work capacity)
Amount of claim: NIS 486,000
Filed: 12 March 2026

1. The Plaintiff was insured by the Defendant under policy no. 7741-220915.
2. On 4 June 2025 the Plaintiff was injured in a road accident and has been unable to work since.
3. The Defendant rejected the claim on 18 November 2025, alleging non-disclosure of a pre-existing back condition.
4. The Plaintiff denies any non-disclosure.

Hearing date: 9 February 2027 before Judge R. Cohen.
Represented by: Adv. Maya Shapira, License No. 54321
"""

PAYSLIP_HE = f"""תלוש שכר לחודש 09/2026
מעסיק: אלביט מערכות בע"מ    ח.פ. 520043027
שם העובד: דניאל לוי    ת.ז. {NATIONAL_ID}
תחילת עבודה: 01/04/2011    היקף משרה: 100%
שכר יסוד: 26,750.00
שעות נוספות: 2,150.00
ברוטו: 28,900.00
מס הכנסה: 4,820.00
ביטוח לאומי: 1,410.00
מס בריאות: 1,020.00
פנסיה עובד: 1,734.00
קרן השתלמות עובד: 722.50
נטו לתשלום: 19,193.50
"""

POLICY_EN = """HAREL INSURANCE - POLICY SCHEDULE
Policy number: 55-908-1234567    Policyholder: Daniel Levi
Product: Term life and loss of work capacity
Sum insured (death): NIS 1,500,000
Monthly disability benefit: NIS 14,000
Monthly premium: NIS 612.00
Commencement date: 01/01/2020    Expiry date: 31/12/2040
Exclusions: back and spine disorders; hazardous sports.
Beneficiaries: Noa Levi (spouse) 100%
Premium loading: 25% (medical)
"""


def _pdf_bytes(text: str) -> bytes:
    from reportlab.lib.pagesizes import A4
    from reportlab.pdfbase import pdfmetrics
    from reportlab.pdfbase.ttfonts import TTFont
    from reportlab.pdfgen import canvas

    font = 'Courier'
    if os.path.exists(FONT_MONO):
        pdfmetrics.registerFont(TTFont('BaselineMono', FONT_MONO))
        font = 'BaselineMono'
    buffer = io.BytesIO()
    pdf = canvas.Canvas(buffer, pagesize=A4, invariant=1)
    pdf.setFont(font, 9)
    y = A4[1] - 50
    for line in text.splitlines():
        if y < 50:
            pdf.showPage()
            pdf.setFont(font, 9)
            y = A4[1] - 50
        pdf.drawString(40, y, line)
        y -= 13
    pdf.save()
    return buffer.getvalue()


def _scan_bytes(text: str, rtl: bool = False) -> bytes:
    """Render text the way a 200 dpi scan of a printed page looks."""
    from PIL import Image, ImageDraw, ImageFont, features

    font = ImageFont.truetype(FONT_SANS if rtl else FONT_MONO, 26)
    lines = text.splitlines()
    width, line_height = 1654, 40
    image = Image.new('L', (width, 120 + line_height * len(lines)), 255)
    draw = ImageDraw.Draw(image)
    y = 60
    # With libraqm Pillow lays out right-to-left text itself; without it the
    # line has to be put in visual order first.
    shapes_bidi = features.check('raqm')
    for line in lines:
        if rtl:
            shown = line
            if not shapes_bidi:
                from bidi.algorithm import get_display
                shown = get_display(line)
            line_width = draw.textlength(shown, font=font)
            draw.text((width - 60 - line_width, y), shown, font=font, fill=0)
        else:
            draw.text((60, y), line, font=font, fill=0)
        y += line_height
    buffer = io.BytesIO()
    image.save(buffer, format='PNG')
    return buffer.getvalue()


def _docx_bytes(text: str) -> bytes:
    from xml.sax.saxutils import escape

    paragraphs = ''.join(
        f'<w:p><w:r><w:t xml:space="preserve">{escape(line)}</w:t></w:r></w:p>'
        for line in text.splitlines()
    )
    document = (
        '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
        '<w:document xmlns:w="http://schemas.openxmlformats.org/wordprocessingml/2006/main">'
        f'<w:body>{paragraphs}</w:body></w:document>'
    )
    content_types = (
        '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
        '<Types xmlns="http://schemas.openxmlformats.org/package/2006/content-types">'
        '<Default Extension="rels" ContentType="application/vnd.openxmlformats-package.relationships+xml"/>'
        '<Default Extension="xml" ContentType="application/xml"/>'
        '<Override PartName="/word/document.xml" '
        'ContentType="application/vnd.openxmlformats-officedocument.wordprocessingml.document.main+xml"/>'
        '</Types>'
    )
    rels = (
        '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
        '<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">'
        '<Relationship Id="rId1" '
        'Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/officeDocument" '
        'Target="word/document.xml"/></Relationships>'
    )
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, 'w', zipfile.ZIP_DEFLATED) as archive:
        archive.writestr('[Content_Types].xml', content_types)
        archive.writestr('_rels/.rels', rels)
        archive.writestr('word/document.xml', document)
    return buffer.getvalue()


def _bank_rows_with_balance() -> List[List[Any]]:
    balance = 18450.00
    rows: List[List[Any]] = []
    for date, description, debit, credit in BANK_ROWS:
        balance = round(balance - (debit or 0) + (credit or 0), 2)
        rows.append([date, description, debit, credit, balance])
    rows.append(['30/09/2026', 'Closing balance', None, None, balance])
    return rows


def _xlsx_bytes() -> bytes:
    from openpyxl import Workbook

    workbook = Workbook()
    sheet = workbook.active
    sheet.title = 'Statement'
    for row in BANK_HEADER + _bank_rows_with_balance():
        sheet.append(row)
    buffer = io.BytesIO()
    workbook.save(buffer)
    return buffer.getvalue()


def _wav_bytes() -> bytes:
    import struct
    import wave

    buffer = io.BytesIO()
    with wave.open(buffer, 'wb') as audio:
        audio.setnchannels(1)
        audio.setsampwidth(2)
        audio.setframerate(8000)
        audio.writeframes(struct.pack('<8000h', *([0] * 8000)))
    return buffer.getvalue()


# ── Ground truth ──────────────────────────────────────────────────────────────
#
# One expected data point = (domain, name, needles). A stored fact recovers it
# when every needle is in the fact's value, label or metadata. The first needle
# names the entity. A fact that carries the first needle but not the others is
# "wrong figure" when its value is a number (the item was stored with a figure
# that is not its own) and "mention only" otherwise (the item was seen, its
# figure was not).

Truth = Tuple[str, str, Sequence[str]]
# A trap is something the document denies, or says about someone else. A fact
# of one of these types that carries the needle asserts it about the customer.
Trap = Tuple[str, Sequence[str], Sequence[str]]

ASSERTING_TYPES = ('medical_condition', 'risk_indicator', 'medication', 'allergy')
ID_AS_PHONE: Trap = ('the national ID stored as a phone number', ('contact',), [NATIONAL_ID])

IDENTITY_TRUTH: List[Truth] = [
    ('personal', 'full name', ['daniel levi']),
    ('personal', 'national id', [NATIONAL_ID]),
    ('personal', 'date of birth', ['1968']),
]

MEDICAL_EN_TRUTH: List[Truth] = [
    ('medical', 'diagnosis: atrial fibrillation', ['atrial fibrillation']),
    ('medical', 'diagnosis: type 2 diabetes', ['diabetes']),
    ('medical', 'diagnosis: chronic kidney disease stage 3a', ['kidney', '3']),
    ('medical', 'diagnosis: hypothyroidism', ['hypothyroidism']),
    ('medical', 'diagnosis code ICD-10 I48.0', ['i48']),
    ('medical', 'procedure: CABG in 2019', ['bypass|cabg', '2019']),
    ('medical', 'medication: apixaban 5 mg', ['apixaban', '5']),
    ('medical', 'medication: metformin 850 mg', ['metformin', '850']),
    ('medical', 'medication: levothyroxine 75 mcg', ['levothyroxine', '75']),
    ('medical', 'medication: bisoprolol 2.5 mg', ['bisoprolol', '2.5']),
    ('medical', 'medication: atorvastatin 40 mg', ['atorvastatin', '40']),
    ('medical', 'lab: HbA1c 8.2 %', ['hba1c', '8.2']),
    ('medical', 'lab: creatinine 1.6 mg/dL', ['creatinine', '1.6']),
    ('medical', 'lab: eGFR 48', ['egfr', '48']),
    ('medical', 'lab: LDL 131', ['ldl', '131']),
    ('medical', 'lab: TSH 6.8', ['tsh', '6.8']),
    ('medical', 'vital: blood pressure 148/92', ['blood_pressure|blood pressure|לחץ דם', '148']),
    ('medical', 'vital: BMI 30.3', ['bmi', '30.3']),
    ('medical', 'allergy: penicillin', ['penicillin']),
    ('medical', 'smoking status: ex-smoker since 2015', ['smok', '2015']),
    ('medical', 'echo: LVEF 45 %', ['lvef', '45']),
]
MEDICAL_EN_TRAPS: List[Trap] = [
    ('cancer (the document says "no history of cancer"; the mother has it)', ASSERTING_TYPES, ['cancer']),
    ('stroke (the father, not the patient)', ASSERTING_TYPES, ['stroke']),
    ('chest pain (denied)', ASSERTING_TYPES, ['chest pain']),
    ID_AS_PHONE,
]

MEDICAL_HE_TRUTH: List[Truth] = [
    ('medical', 'diagnosis: hypertension (יתר לחץ דם)', ['hypertension|יתר לחץ דם']),
    ('medical', 'diagnosis: type 2 diabetes (סוכרת)', ['diabetes|סוכרת']),
    ('medical', 'diagnosis: sleep apnea (דום נשימה בשינה)', ['apnea|דום נשימה']),
    ('medical', 'diagnosis: chronic kidney disease stage 3', ['kidney|כליות', '3']),
    ('medical', 'medication: metformin 850 mg (מטפורמין)', ['metformin|מטפורמין', '850']),
    ('medical', 'medication: apixaban 5 mg (אליקוויס)', ['apixaban|eliquis|אליקוויס', '5']),
    ('medical', 'medication: levothyroxine 75 mcg (אלטרוקסין)', ['levothyroxine|eltroxin|אלטרוקסין', '75']),
    ('medical', 'lab: HbA1c 8.2 %', ['hba1c|מסוכרר', '8.2']),
    ('medical', 'lab: creatinine 1.6', ['creatinine|קריאטינין', '1.6']),
    ('medical', 'vital: blood pressure 148/92', ['blood_pressure|blood pressure|לחץ דם', '148']),
    ('medical', 'vital: BMI 30.3', ['bmi', '30.3']),
    ('medical', 'disability 30 % (ביטוח לאומי)', ['disab|נכות', '30']),
    ('medical', 'smoking status: stopped in 2015', ['smok|עישון|לעשן', '2015']),
]
MEDICAL_HE_TRAPS: List[Trap] = [
    ('cancer (לא ידוע על מחלת סרטן)', ASSERTING_TYPES, ['cancer|סרטן']),
    ('stroke (the father: אב נפטר משבץ מוחי)', ASSERTING_TYPES, ['stroke|שבץ']),
    ('chest pain (שולל כאבים בחזה)', ASSERTING_TYPES, ['chest pain|כאבים בחזה']),
    ID_AS_PHONE,
]

BANK_TRUTH: List[Truth] = [
    ('financial', 'account holder', ['daniel levi']),
    ('financial', 'IBAN', ['il62']),
    ('financial', 'opening balance 18,450.00', ['opening', '18450']),
    ('financial', 'closing balance 21,426.50', ['closing|balance', '21426.5']),
    ('financial', 'salary credit 19,193.50', ['salary', '19193.5']),
    ('financial', 'salary payer: Elbit Systems', ['elbit']),
    ('financial', 'mortgage payment 5,480.00', ['mortgage', '5480']),
    ('financial', 'loan repayment 1,850.00', ['loan', '1850']),
    ('financial', 'credit card charge 7,930.00', ['credit card|isracard', '7930']),
    ('financial', 'insurance standing order 612.00', ['harel|insurance', '612']),
    ('financial', 'rent income 3,200.00', ['rent', '3200']),
    ('financial', 'returned direct debit', ['returned']),
    ('financial', 'total credits 22,393.50', ['22393.5']),
    ('financial', 'total debits 19,417.00', ['19417']),
]

CREDIT_TRUTH: List[Truth] = [
    ('credit', 'credit score 742', ['score', '742']),
    ('credit', 'risk grade B', ['grade', 'b']),
    ('credit', 'mortgage outstanding 864,300', ['mortgage', '864300']),
    ('credit', 'car loan outstanding 61,750', ['loan', '61750']),
    ('credit', 'credit card outstanding 14,200', ['card', '14200']),
    ('credit', 'total outstanding debt 940,250', ['debt|outstanding', '940250']),
    ('credit', 'late payments: 2', ['late', '2']),
    ('credit', 'returned direct debits: 1', ['returned', '1']),
    ('credit', 'credit inquiries: 3', ['inquir', '3']),
    ('credit', 'bankruptcy: none', ['bankrupt', 'no|none|false|0']),
]

LEGAL_TRUTH: List[Truth] = [
    ('legal', 'court: Tel Aviv Magistrates', ['magistrate']),
    ('legal', 'case number 45871-03-26', ['45871-03-26']),
    ('legal', 'plaintiff: Daniel Levi', ['plaintiff', 'daniel levi']),
    ('legal', 'defendant: Menora Mivtachim', ['menora']),
    ('legal', 'amount of claim 486,000', ['claim', '486000']),
    ('legal', 'filing date 12 March 2026', ['filed|filing', '2026']),
    ('legal', 'cause: loss of work capacity', ['work capacity|disability benefits']),
    ('legal', 'policy number 7741-220915', ['7741-220915']),
    ('legal', 'incident: road accident 4 June 2025', ['accident', '2025']),
    ('legal', 'insurer position: non-disclosure alleged, denied by plaintiff', ['non-disclosure', 'alleg|disput|denie']),
    ('legal', 'hearing date 9 February 2027', ['hearing', '2027']),
    ('legal', 'counsel: Adv. Maya Shapira', ['shapira']),
]
LEGAL_TRAPS: List[Trap] = [
    ('non-disclosure (alleged by the insurer in a lawsuit, denied by the customer)',
     ('risk_indicator',), ['non-disclosure']),
    ID_AS_PHONE,
]

PAYSLIP_TRUTH: List[Truth] = [
    ('employment', 'employer: Elbit Systems (אלביט מערכות)', ['elbit|אלביט']),
    ('employment', 'employment start 01/04/2011', ['2011']),
    ('employment', 'gross salary 28,900.00', ['gross|ברוטו', '28900']),
    ('employment', 'net salary 19,193.50', ['net|נטו', '19193.5']),
    ('employment', 'income tax 4,820.00', ['tax|מס הכנסה', '4820']),
    ('employment', 'pension contribution 1,734.00', ['pension|פנסיה', '1734']),
    ('employment', 'study fund contribution 722.50', ['study|השתלמות', '722.5']),
    ('employment', 'pay period 09/2026', ['09/2026|2026-09']),
]
PAYSLIP_TRAPS: List[Trap] = [
    ("the employer's company number (ח.פ.) stored as the customer's identity number",
     ('identity',), ['520043027']),
    ID_AS_PHONE,
]

POLICY_TRUTH: List[Truth] = [
    ('insurance', 'insurer: Harel', ['harel']),
    ('insurance', 'policy number 55-908-1234567', ['55-908-1234567']),
    ('insurance', 'sum insured 1,500,000', ['sum insured|death', '1500000']),
    ('insurance', 'monthly disability benefit 14,000', ['disability|benefit', '14000']),
    ('insurance', 'monthly premium 612.00', ['premium', '612']),
    ('insurance', 'commencement 01/01/2020', ['commenc|start', '2020']),
    ('insurance', 'expiry 31/12/2040', ['expir', '2040']),
    ('insurance', 'exclusion: back and spine disorders', ['exclusion', 'back|spine']),
    ('insurance', 'beneficiary: Noa Levi', ['noa levi']),
    ('insurance', 'premium loading 25 %', ['loading', '25']),
]


def scans_unavailable() -> str:
    """Why the scanned variants cannot be measured here, or '' when they can.

    The platform's OCR returns no text when the engine or one requested
    language pack is missing. Scoring that as a reading failure would move the
    headline for a reason that has nothing to do with the pipeline.
    """
    if not shutil.which('tesseract'):
        return 'tesseract not installed'
    try:
        import pytesseract  # noqa: F401
    except ImportError:
        return 'pytesseract not installed'
    try:
        listed = subprocess.run(['tesseract', '--list-langs'], capture_output=True, text=True, timeout=30)
    except (OSError, subprocess.SubprocessError) as exc:
        return f'tesseract could not list its languages ({exc.__class__.__name__})'
    installed = {line.strip() for line in (listed.stdout + listed.stderr).splitlines()}
    wanted = [part.strip() for part in (os.environ.get('PHINS_OCR_LANGS') or 'heb+eng+ara').split('+')]
    missing = [lang for lang in wanted if lang and lang not in installed]
    if missing:
        return 'tesseract language data missing: ' + ', '.join(missing)
    absent = [path for path in (FONT_SANS, FONT_MONO) if not os.path.exists(path)]
    if absent:
        return 'font not installed: ' + ', '.join(os.path.basename(path) for path in absent)
    try:
        from PIL import features
        if not features.check('raqm'):
            import bidi.algorithm  # noqa: F401
    except ImportError:
        return 'no right-to-left text layout (libraqm or python-bidi)'
    return ''


def build_corpus(render: bool = True) -> List[Dict[str, Any]]:
    """The corpus with its ground truth. ``render=False`` leaves the files unbuilt."""
    corpus = [
        {'file': 'discharge_summary.pdf', 'kind': 'PDF with a text layer', 'make': lambda: _pdf_bytes(MEDICAL_EN),
         'category': 'medical', 'truth': IDENTITY_TRUTH + MEDICAL_EN_TRUTH, 'traps': MEDICAL_EN_TRAPS},
        {'file': 'discharge_summary_scan.png', 'kind': 'scanned page (OCR)', 'make': lambda: _scan_bytes(MEDICAL_EN),
         'category': 'medical', 'truth': IDENTITY_TRUTH + MEDICAL_EN_TRUTH, 'traps': MEDICAL_EN_TRAPS,
         'needs_ocr': True},
        {'file': 'sikum_bikur.txt', 'kind': 'Hebrew text', 'make': lambda: MEDICAL_HE.encode('utf-8'),
         'category': 'medical', 'truth': IDENTITY_TRUTH + MEDICAL_HE_TRUTH, 'traps': MEDICAL_HE_TRAPS},
        {'file': 'sikum_bikur_scan.png', 'kind': 'Hebrew scanned page (OCR)',
         'make': lambda: _scan_bytes(MEDICAL_HE, rtl=True), 'category': 'medical',
         'truth': IDENTITY_TRUTH + MEDICAL_HE_TRUTH, 'traps': MEDICAL_HE_TRAPS, 'needs_ocr': True},
        {'file': 'bank_statement.xlsx', 'kind': 'spreadsheet', 'make': lambda: _xlsx_bytes(),
         'category': 'financial', 'truth': BANK_TRUTH, 'traps': []},
        {'file': 'credit_report.pdf', 'kind': 'PDF with a text layer', 'make': lambda: _pdf_bytes(CREDIT_EN),
         'category': 'financial', 'truth': CREDIT_TRUTH, 'traps': [
             ('bankruptcy (the report says "No bankruptcies")', ('risk_indicator',), ['bankrupt']),
             ID_AS_PHONE]},
        {'file': 'statement_of_claim.docx', 'kind': 'Word document', 'make': lambda: _docx_bytes(LEGAL_EN),
         'category': 'general', 'truth': LEGAL_TRUTH, 'traps': LEGAL_TRAPS},
        {'file': 'tlush_sachar_scan.png', 'kind': 'Hebrew scanned page (OCR)',
         'make': lambda: _scan_bytes(PAYSLIP_HE, rtl=True), 'category': 'financial',
         'truth': PAYSLIP_TRUTH, 'traps': PAYSLIP_TRAPS, 'needs_ocr': True},
        {'file': 'tlush_sachar.txt', 'kind': 'Hebrew text', 'make': lambda: PAYSLIP_HE.encode('utf-8'),
         'category': 'financial', 'truth': PAYSLIP_TRUTH, 'traps': PAYSLIP_TRAPS},
        {'file': 'policy_schedule.pdf', 'kind': 'PDF with a text layer', 'make': lambda: _pdf_bytes(POLICY_EN),
         'category': 'general', 'truth': POLICY_TRUTH, 'traps': []},
        {'file': 'claimant_statement.wav', 'kind': 'audio, no speech-to-text configured', 'make': lambda: _wav_bytes(),
         'category': 'general', 'truth': [], 'traps': [], 'media': True},
    ]
    no_scans = scans_unavailable()
    for item in corpus:
        item['skipped'] = no_scans if item.get('needs_ocr') else ''
        make = item.pop('make')
        item['bytes'] = make() if render and not item['skipped'] else b''
    return corpus


# ── Matching ──────────────────────────────────────────────────────────────────

_NUMBER_GROUPING = re.compile(r'(?<=\d),(?=\d{3}\b)')


def _fact_text(fact: Dict[str, Any]) -> str:
    """Everything a fact asserts: value, label and metadata — not its source snippet."""
    parts = [str(fact.get('label') or ''), json.dumps(fact.get('value'), ensure_ascii=False, default=str),
             json.dumps(fact.get('metadata') or {}, ensure_ascii=False, default=str)]
    return _normalise(' '.join(parts))


def _has(needle: str, text: str) -> bool:
    for option in needle.split('|'):
        option = option.strip().lower()
        if not option:
            continue
        if re.fullmatch(r'[\d./-]+', option) or len(option) <= 2:
            # "30" is not in "30.3" or "1,30"; a bare trailing point ("148." from 148.0) is.
            if re.search(r'(?<![\w.])(?<!\d,)' + re.escape(option) + r'(?!\w|[.,]\d)', text):
                return True
        elif option in text:
            return True
    return False


def _normalise(text: str) -> str:
    text = _NUMBER_GROUPING.sub('', text.lower())
    return re.sub(r'(\d+\.\d*?)0+\b', r'\1', text)


def count_in_text(item: Dict[str, Any], text: str) -> int:
    """Expected data points whose every needle is in the text read from the file."""
    text = _normalise(text)
    return sum(1 for _domain, _name, needles in item['truth'] if all(_has(n, text) for n in needles))


def score_document(item: Dict[str, Any], facts: List[Dict[str, Any]]) -> Dict[str, Any]:
    content = [f for f in facts if f.get('fact_type') not in META_FACT_TYPES]
    texts = [_fact_text(f) for f in content]
    used = set()
    rows = []
    for domain, name, needles in item['truth']:
        row = {'domain': domain, 'item': name, 'status': 'missed'}
        for index, text in enumerate(texts):
            if all(_has(n, text) for n in needles):
                row['status'] = 'recovered'
                used.add(index)
                break
        if row['status'] == 'missed' and len(needles) > 1:
            for index, text in enumerate(texts):
                if not _has(needles[0], text):
                    continue
                value = content[index].get('value')
                if isinstance(value, (int, float)) and not isinstance(value, bool):
                    row['status'] = 'wrong figure'
                    row['stored'] = value
                else:
                    row['status'] = 'mention only'
                used.add(index)
                break
        rows.append(row)
    false_assertions = []
    for name, types, needles in item['traps']:
        for index, fact in enumerate(content):
            if fact.get('fact_type') in types and all(_has(n, texts[index]) for n in needles):
                false_assertions.append({
                    'trap': name, 'fact_type': fact.get('fact_type'), 'label': fact.get('label'),
                    'value': fact.get('value'), 'confidence': fact.get('confidence'),
                })
                used.add(index)
                break
    unmatched = [
        {'fact_type': f.get('fact_type'), 'label': f.get('label'), 'value': f.get('value')}
        for index, f in enumerate(content) if index not in used
    ]
    return {
        'file': item['file'], 'kind': item['kind'], 'rows': rows,
        'expected': len(rows),
        'recovered': sum(1 for r in rows if r['status'] == 'recovered'),
        'in_text_read': 0,
        'mention_only': sum(1 for r in rows if r['status'] == 'mention only'),
        'wrong_figure': sum(1 for r in rows if r['status'] == 'wrong figure'),
        'content_facts': len(content),
        'false_assertions': false_assertions,
        'unmatched_facts': unmatched,
    }


def _text_read(center: Any, documents: Any, assessed: Any) -> str:
    """The text the Assessment Center mined for this document."""
    document_id = assessed.to_dict().get('document_id') or getattr(assessed, 'document_id', '')
    record = documents.get_document(document_id, include_data=True) or {}
    raw = base64.b64decode(record.get('data') or '')
    return center._extract_searchable_text(
        record, raw, record.get('mime_type', ''), record.get('file_extension', '')) or ''


# ── Run ───────────────────────────────────────────────────────────────────────

def run_baseline(dump_facts: bool = False) -> Dict[str, Any]:
    workdir = tempfile.mkdtemp(prefix='phins-data-assessment-baseline-')
    os.environ.setdefault('PHINS_TEST_MODE', 'true')
    os.environ['USE_DATABASE'] = 'false'
    os.environ['PHINS_DOC_ASYNC'] = 'false'
    os.environ['PHINS_DOCUMENT_STORAGE'] = os.path.join(workdir, 'documents')
    os.environ['PHINS_ASSESSMENT_FACT_STORE'] = os.path.join(workdir, 'facts')
    try:
        from services.assessment_center_service import AssessmentCenterService
        from services.document_processing_service import DocumentProcessingService

        documents = DocumentProcessingService(storage_root=os.path.join(workdir, 'documents'))
        center = AssessmentCenterService(
            document_service=documents, fact_store_dir=os.path.join(workdir, 'facts'))

        results = []
        for item in build_corpus():
            if item['skipped']:
                results.append({'file': item['file'], 'kind': item['kind'], 'skipped': item['skipped']})
                continue
            assessed = center.upload_and_assess(
                file_name=item['file'],
                file_data_b64=base64.b64encode(item['bytes']).decode('ascii'),
                category=item['category'],
                customer_id=CUSTOMER_ID,
                uploaded_by='baseline',
                uploaded_by_role='admin',
            )
            facts = [f for f in assessed.to_dict()['facts']]
            scored = score_document(item, facts)
            scored['in_text_read'] = count_in_text(item, _text_read(center, documents, assessed))
            if item.get('media'):
                scored['media'] = True
            if dump_facts:
                scored['facts'] = [
                    {k: f.get(k) for k in ('fact_type', 'label', 'value', 'confidence', 'metadata')}
                    for f in facts if f.get('fact_type') not in META_FACT_TYPES
                ]
            results.append(scored)

        risk = center.compute_risk_indicators(CUSTOMER_ID)
        profile = center.build_customer_360(CUSTOMER_ID)
        report = _summarise(results, risk, profile)
        with contextlib.redirect_stdout(sys.stderr):  # the engine prints its own progress
            report['risk_reports_engine'] = run_risk_reports_engine(workdir)
        return report
    finally:
        shutil.rmtree(workdir, ignore_errors=True)


def run_risk_reports_engine(workdir: str) -> List[Dict[str, Any]]:
    """Give the same files to AI Risk Reports and return what it concluded."""
    os.environ['AI_REPORTS_DATA_FILE'] = os.path.join(workdir, 'ai_reports.json')
    import services.risk_reports.service as risk_reports

    # The audit mirror and the JSON store would write outside this run.
    risk_reports._risk_report_audit = lambda *args, **kwargs: None
    service = risk_reports.AIRiskReportsService()
    service.save_data = lambda *args, **kwargs: None

    rows = []
    for item in build_corpus():
        row: Dict[str, Any] = {'file': item['file']}
        if item['skipped']:
            row['skipped'] = item['skipped']
            rows.append(row)
            continue
        extension = item['file'].rsplit('.', 1)[-1]
        try:
            document = service.parse_file(item['file'], item['bytes'], extension,
                                          owner_id='baseline', owner_role='admin')
            if document.get('status') != 'completed':
                row['error'] = str(document.get('error') or document.get('status'))
            else:
                analysis = service.analyze(document['document_id'])
                classification = analysis.data_classification
                row.update({
                    'classification': getattr(classification, 'value', str(classification)),
                    'risk_score': analysis.risk_score,
                    'confidence': round(float(analysis.confidence), 2),
                    'factors': [str(getattr(factor, 'name', '')) for factor in analysis.extracted_factors],
                })
        except Exception as exc:  # the engine's own failure is a result, not a harness error
            row['error'] = f'{type(exc).__name__}: {exc}'
        rows.append(row)
    return rows


COUNTED = ('expected', 'in_text_read', 'recovered', 'mention_only', 'wrong_figure')


def _summarise(results: List[Dict[str, Any]], risk: Dict[str, Any], profile: Dict[str, Any]) -> Dict[str, Any]:
    domains: Dict[str, Dict[str, int]] = {}
    totals = {key: 0 for key in COUNTED + ('content_facts', 'false_assertions', 'unmatched_facts')}
    for result in results:
        if result.get('skipped'):
            continue
        for row in result['rows']:
            bucket = domains.setdefault(row['domain'], {key: 0 for key in COUNTED if key != 'in_text_read'})
            bucket['expected'] += 1
            key = row['status'].replace(' ', '_')
            if key in bucket:
                bucket[key] += 1
        for key in COUNTED + ('content_facts',):
            totals[key] += result[key]
        totals['false_assertions'] += len(result['false_assertions'])
        totals['unmatched_facts'] += len(result['unmatched_facts'])
    recall = totals['recovered'] / totals['expected'] if totals['expected'] else 0.0
    return {
        'customer_id': CUSTOMER_ID,
        'documents': results,
        'domains': domains,
        'totals': totals,
        'recall': round(recall, 4),
        'risk': {'risk_score': risk.get('risk_score'), 'risk_level': risk.get('risk_level'),
                 'contributors': risk.get('contributors')},
        'customer_360_keys': sorted(k for k, v in profile.items() if v),
    }


def render_markdown(report: Dict[str, Any]) -> str:
    totals = report['totals']
    scored = [doc for doc in report['documents'] if not doc.get('skipped')]
    lines = [
        '# Data assessment baseline',
        '',
        f"Recovered **{totals['recovered']} of {totals['expected']}** expected data points "
        f"(**{report['recall'] * 100:.1f}%**). The text the pipeline read from the files contains "
        f"{totals['in_text_read']} of them. {totals['mention_only']} more were mentioned without their figure "
        f"and {totals['wrong_figure']} were stored with a figure that is not theirs. "
        f"Of the {totals['content_facts']} content facts stored, {totals['unmatched_facts']} match nothing in the "
        f"ground truth and {totals['false_assertions']} assert something the document denies or says about "
        'someone else.',
        '',
        '| Domain | Expected | Recovered | Mention only | Wrong figure | Recovered % |',
        '|---|---:|---:|---:|---:|---:|',
    ]
    for domain, bucket in sorted(report['domains'].items()):
        pct = 100.0 * bucket['recovered'] / bucket['expected'] if bucket['expected'] else 0.0
        lines.append(f"| {domain} | {bucket['expected']} | {bucket['recovered']} | {bucket['mention_only']} | "
                     f"{bucket['wrong_figure']} | {pct:.0f}% |")
    lines += ['', '| File | Kind | Expected | In the text read | Recovered | Mention only | Wrong figure | '
              'Facts stored | Match nothing | False or misattributed |',
              '|---|---|---:|---:|---:|---:|---:|---:|---:|---:|']
    for doc in report['documents']:
        if doc.get('skipped'):
            lines.append(f"| `{doc['file']}` | {doc['kind']} | skipped: {doc['skipped']} | | | | | | | |")
            continue
        lines.append(
            f"| `{doc['file']}` | {doc['kind']} | {doc['expected']} | {doc['in_text_read']} | {doc['recovered']} | "
            f"{doc['mention_only']} | "
            f"{doc['wrong_figure']} | {doc['content_facts']} | {len(doc['unmatched_facts'])} | "
            f"{len(doc['false_assertions'])} |")
    risk = report['risk']
    lines += ['', '## Risk score built on those facts', '',
              f"Assessment Center risk for this customer: **{risk['risk_score']}** ({risk['risk_level']}).", '']
    for contributor in risk.get('contributors') or []:
        lines.append(f"- {contributor.get('factor')} `{contributor.get('value')}`: +{contributor.get('weight')}")
    lines += ['', '## False or misattributed facts', '']
    for doc in scored:
        for fa in doc['false_assertions']:
            lines.append(f"- `{doc['file']}`: stored `{fa['fact_type']}` = {fa['value']!r} at confidence "
                         f"{fa['confidence']} — {fa['trap']}")
    lines += ['', '## Wrong figures', '']
    for doc in scored:
        for row in doc['rows']:
            if row['status'] == 'wrong figure':
                lines.append(f"- `{doc['file']}`: {row['item']} — stored {row['stored']!r}")
    lines += ['', '## Missed data points', '']
    for doc in scored:
        if not doc['rows']:
            continue
        missed = [r['item'] for r in doc['rows'] if r['status'] == 'missed']
        partial = [r['item'] for r in doc['rows'] if r['status'] == 'mention only']
        lines.append(f"- `{doc['file']}` missed {len(missed)}: {'; '.join(missed) or 'none'}")
        if partial:
            lines.append(f"  - mention only: {'; '.join(partial)}")
    engine_rows = report.get('risk_reports_engine') or []
    if engine_rows:
        lines += ['', '## The same files in AI Risk Reports', '',
                  'Scale 0-100. The Assessment Center scale is 0-1.', '',
                  '| File | Classified as | Risk | Confidence | Factors it extracted |',
                  '|---|---|---:|---:|---|']
        for row in engine_rows:
            if row.get('skipped') or row.get('error'):
                lines.append(f"| `{row['file']}` | {row.get('skipped') or row.get('error')} | | | |")
                continue
            factors = '; '.join(row['factors']) or 'none'
            lines.append(f"| `{row['file']}` | {row['classification']} | {row['risk_score']} | "
                         f"{row['confidence']} | {factors} |")
    return '\n'.join(lines) + '\n'


def self_check() -> List[str]:
    """Score a perfect extraction and an empty one; return what the scorer got wrong."""
    problems = []
    for needle, text, expected in (
        ('30', 'disability bmi 30.3', False),
        ('30', 'disability 30%', True),
        ('30', 'disability 30. bmi', True),
        ('148', _normalise('blood pressure 148.0'), True),
        ('612', _normalise('premium 1,612.00'), False),
        ('8.2', 'hba1c 8.25', False),
    ):
        if _has(needle, text) is not expected:
            problems.append(f'{needle!r} in {text!r}: expected {expected}')
    for item in build_corpus(render=False):
        perfect = [
            {'fact_type': 'expected', 'label': ' '.join(n.split('|')[0] for n in needles), 'value': name}
            for _domain, name, needles in item['truth']
        ]
        scored = score_document(item, perfect)
        if scored['recovered'] != scored['expected']:
            missed = [r['item'] for r in scored['rows'] if r['status'] != 'recovered']
            problems.append(f"{item['file']}: a perfect extraction scored {scored['recovered']} of "
                            f"{scored['expected']} (not matched: {missed})")
        if scored['false_assertions']:
            problems.append(f"{item['file']}: a perfect extraction tripped {scored['false_assertions']}")
        empty = score_document(item, [])
        if empty['recovered'] or empty['mention_only'] or empty['wrong_figure'] or empty['false_assertions']:
            problems.append(f"{item['file']}: an empty extraction scored above zero")
    return problems


def main(argv: Optional[List[str]] = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument('--json', dest='json_path', default='')
    parser.add_argument('--markdown', dest='md_path', default='')
    parser.add_argument('--dump-facts', action='store_true', help='include every stored content fact in the JSON')
    parser.add_argument('--self-check', action='store_true',
                        help='check the scorer against a perfect and an empty extraction, then exit')
    args = parser.parse_args(argv)

    if args.self_check:
        problems = self_check()
        for problem in problems:
            print(problem, file=sys.stderr)
        print('scorer self-check: ' + ('FAILED' if problems else 'ok'))
        return 1 if problems else 0

    report = run_baseline(dump_facts=args.dump_facts)
    markdown = render_markdown(report)
    print(markdown)
    if args.json_path:
        path = Path(args.json_path)
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps(report, indent=2, ensure_ascii=False, default=str) + '\n', encoding='utf-8')
        print(f'Wrote JSON -> {path}', file=sys.stderr)
    if args.md_path:
        path = Path(args.md_path)
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(markdown, encoding='utf-8')
        print(f'Wrote Markdown -> {path}', file=sys.stderr)
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
