"""Dr. Udi Frishman meeting deck — 13 December 2026.

Built the way the investor deck and the Swiss Re Israel deck are built:
one slide list, figures filled from ``compute_plan()`` at render time, one
15-second scene per paragraph, and a seal that refuses a paragraph the plan
cannot fill. The plan, its factors and the media library are never written.

The meeting can hold three conversations — an operational pilot, a business
co-founder discussion and an investment discussion. This deck names all
three and binds none of them. No equity, fee or appointment is created by
rendering it.

Hebrew scenes are keyed ``uf-he-sNNpNN`` and stored separately. An English
seal is never replaced by a Hebrew one. A missing Hebrew sentence refuses
the Hebrew catalog.
"""

from __future__ import annotations

from typing import Any, Dict, List, Mapping, Optional, Sequence

from services.business_plan_charts import chart_by_id, render_svg
from services.business_plan_document import _PLACEHOLDER, _fill
from services.business_plan_i18n import Translator, current as _current_translator, language_context

SCENE_KEY_PREFIX = "uf-"
HEBREW_SCENE_KEY_PREFIX = "uf-he-"
DECK_ID = "frishman"
SCENE_SECONDS = 15
STORE_NAME = "frishman_deck_scenes"
STORE_NAME_HE = "frishman_deck_scenes_he"
PAGE_PATH = "/frishman-deck.html"
PAGE_PATH_HE = "/frishman-deck.he.html"
PRESENTATION_API = "/api/admin/media/frishman-deck/presentation"
LAB_API = "/api/admin/media/frishman-deck"

MEETING: Dict[str, str] = {
    "date": "2026-12-13",
    "date_text": "Sunday 13 December 2026",
    "time_text": "12:00 Israel time",
    "place": "Dr. Frishman’s office, Ramat Gan",
    "counterpart": "Dr. Udi Frishman",
    "counterpart_role": "Medical underwriting, claims review and group-insurance advice",
    "subject": "An operational pilot, a possible business co-founder role, and a separate investment conversation",
    "phins_side": "Asaf Ashury, Adv. — Founder & CEO, PHINS Technologies",
    "pack": PAGE_PATH,
    "status": "Scheduled",
}

SLIDE_CHARTS: Dict[str, str] = {
    "The Israel book the plan already states": "in_force",
    "Capital and the path already in the plan": "roadmap",
}


def normalize_lang(value: Any) -> str:
    text = str(value or "").strip().lower()
    return "he" if text in ("he", "heb", "hebrew", "iw") else "en"


_TRANSLATORS: Dict[str, Translator] = {}


def translator_for(lang: str = "en") -> Translator:
    language = normalize_lang(lang)
    if language == "en":
        return Translator("en", table={})
    cached = _TRANSLATORS.get(language)
    if cached is None:
        from services.business_plan_i18n_he import HE as PLAN_HE

        table = dict(PLAN_HE)
        table.update(HE)
        cached = Translator(language, table=table)
        _TRANSLATORS[language] = cached
    return cached


def hebrew_misses() -> List[str]:
    return sorted(translator_for("he").misses)


def _T(text: str) -> str:
    return _current_translator()(text)


def meeting_facts(lang: str = "en") -> Dict[str, str]:
    speak = translator_for(lang)
    facts = dict(MEETING)
    for field in (
        "date_text", "time_text", "place", "counterpart", "counterpart_role",
        "subject", "phins_side", "status",
    ):
        facts[field] = speak(MEETING[field])
    facts["pack"] = PAGE_PATH_HE if normalize_lang(lang) == "he" else PAGE_PATH
    facts["lang"] = normalize_lang(lang)
    return facts


def deck_slides() -> List[Dict[str, Any]]:
    """Templates only. A figure is a plan placeholder, never a typed number."""
    return [
        {"title": "PHINS × Dr. Udi Frishman",
         "kicker": "Sunday 13 December 2026 · 12:00 Israel time · Dr. Frishman’s office, Ramat Gan",
         "bullets": [
            "Dr. Frishman, your group advises agents on underwriting, reviews denied claims, assesses function and advises employers on group cover. This meeting asks where that judgment belongs beside a licensed carrier and a technology administrator.",
            "Every figure in this deck is a default of {plan_version} · hash {hash}…; nothing is typed by hand, and this meeting does not write the plan.",
         ]},
        {"title": "The work PHINS is built to connect", "bullets": [
            "The first planned product is life cover of {il_face} with a lifelong ADL-3 disability mechanism, priced by one kernel. The published specimen is {premium} a year. A licensed carrier takes the insurance risk; PHINS connects intake, underwriting, claims and service orders.",
            "Agents recommend and humans decide. A contradiction between a health declaration and a medical report is recorded and sent to the underwriter. No bot approves, declines or pays a claim.",
         ]},
        {"title": "The Israel book the plan already states", "bullets": [
            "Sales are planned to begin on 1 June 2027 on the licensed carrier’s paper. Gate 7 is {il_eoy_0} policies in force at the end of plan year 2027.",
            "Pilot-year risk gross written premium is {il_gwp_0}; the 2031 anchor-book risk gross written premium is {il_gwp_4}. These are plan defaults, not a forecast this meeting adopts.",
         ]},
        {"title": "Three roles, one conversation", "bullets": [
            "An operational role is a named clinical lead on a fictional pilot: an exclusion review or a functional opinion, with a written deliverable. The pilot measures turnaround and requests for evidence, not the approval rate.",
            "A business co-founder conversation is separate from that pilot and from any medical licence. An investment conversation is also separate: the plan’s seed is {seed} on {pre} pre-money ({post} post). No commitment, allocation or price is set today.",
         ]},
        {"title": "Underwriting and claims, as the desks already work", "bullets": [
            "The underwriting desk shows the handoff queue and prints the recorded risk. A blank score uses the stored assessment; a recorded zero stays zero; a missing value is shown as not recorded.",
            "The claims desk keeps the policy definition, the documented function and the missing evidence apart. A functional opinion explains the findings. The carrier decides the claim.",
         ]},
        {"title": "Marketplace and cash, without mixing the books", "bullets": [
            "A consulting order has a customer price, a platform commission and a supplier entitlement. Delivery, customer confirmation and settlement are counted separately. Premiums and claim payments stay off that book.",
            "A supplier may draft only its own storyboard. Opening the supplier desk in Hebrew translates the shell. It does not open another supplier’s scenes or the media library.",
         ]},
        {"title": "Capital and the path already in the plan", "bullets": [
            "Seed {seed} on {pre} pre-money; Series A {series_a} is indicative; group EBITDA is positive in {first_positive}. The carrier’s capital and a reinsurer’s capacity are not this seed.",
            "The plan reaches {markets_2031} markets by 2031. Israel is the anchor. A clinical partner who proves the pilot can be the person later markets learn from. That is a possibility this deck names, not a role already granted.",
         ]},
        {"title": "The decision to leave with", "bullets": [
            "Choose one fictional case, one clinical lead on each side and one written deliverable. The next meeting can design the pilot, open the co-founder terms or hold the investment discussion. Each stays on its own page.",
            "Nothing is bound today. No equity, fee or appointment is created by opening this deck. The figures regenerate from {plan_version}, and the books are not written by this meeting.",
         ]},
    ]


HE: Dict[str, str] = {
    "Sunday 13 December 2026": "יום ראשון, 13 בדצמבר 2026",
    "12:00 Israel time": "12:00 שעון ישראל",
    "Dr. Frishman’s office, Ramat Gan": "משרדו של ד״ר פרישמן, רמת גן",
    "Dr. Udi Frishman": "ד״ר אודי פרישמן",
    "Medical underwriting, claims review and group-insurance advice":
        "חיתום רפואי, בדיקת תביעות שנדחו וייעוץ לביטוח קבוצתי",
    "An operational pilot, a possible business co-founder role, and a separate investment conversation":
        "פיילוט תפעולי, אפשרות לתפקיד מייסד עסקי שותף, ושיחת השקעה נפרדת",
    "Asaf Ashury, Adv. — Founder & CEO, PHINS Technologies":
        "אסף אשורי, עו״ד — מייסד ומנכ״ל, PHINS Technologies",
    "Scheduled": "נקבעה",
    "PHINS × Dr. Udi Frishman": "PHINS × ד״ר אודי פרישמן",
    "Sunday 13 December 2026 · 12:00 Israel time · Dr. Frishman’s office, Ramat Gan":
        "יום ראשון, 13 בדצמבר 2026 · 12:00 שעון ישראל · משרדו של ד״ר פרישמן, רמת גן",
    "Dr. Frishman, your group advises agents on underwriting, reviews denied claims, assesses function and advises employers on group cover. This meeting asks where that judgment belongs beside a licensed carrier and a technology administrator.":
        "ד״ר פרישמן, הקבוצה שלך מייעצת לסוכנים בחיתום, בוחנת תביעות שנדחו, מעריכה תפקוד ומייעצת למעסיקים בביטוח קבוצתי. הפגישה שואלת היכן השיפוט הזה יושב לצד מבטח מורשה ולצד מנהל טכנולוגי.",
    "Every figure in this deck is a default of {plan_version} · hash {hash}…; nothing is typed by hand, and this meeting does not write the plan.":
        "כל נתון במצגת זו הוא ברירת מחדל של {plan_version} · גיבוב {hash}…; דבר אינו מוקלד ביד, ופגישה זו אינה כותבת את התוכנית.",
    "The work PHINS is built to connect": "העבודה ש־PHINS נבנתה לחבר",
    "The first planned product is life cover of {il_face} with a lifelong ADL-3 disability mechanism, priced by one kernel. The published specimen is {premium} a year. A licensed carrier takes the insurance risk; PHINS connects intake, underwriting, claims and service orders.":
        "המוצר המתוכנן הראשון הוא כיסוי חיים של {il_face} עם מנגנון נכות ADL-3 לכל החיים, ומחירו נקבע בליבה אחת. הדוגמה המפורסמת היא {premium} לשנה. מבטח מורשה נושא בסיכון הביטוחי; PHINS מחברת קליטה, חיתום, תביעות והזמנות שירות.",
    "Agents recommend and humans decide. A contradiction between a health declaration and a medical report is recorded and sent to the underwriter. No bot approves, declines or pays a claim.":
        "סוכנים ממליצים ובני אדם מחליטים. סתירה בין הצהרת בריאות לבין מסמך רפואי נרשמת ומועברת לחתם. שום בוט אינו מאשר, דוחה או משלם תביעה.",
    "The Israel book the plan already states": "ספר ישראל כפי שהתוכנית כבר מציגה אותו",
    "Sales are planned to begin on 1 June 2027 on the licensed carrier’s paper. Gate 7 is {il_eoy_0} policies in force at the end of plan year 2027.":
        "המכירות מתוכננות להתחיל ב־1 ביוני 2027 על הנייר של המבטח המורשה. שער 7 הוא {il_eoy_0} פוליסות בתוקף בסוף שנת התוכנית 2027.",
    "Pilot-year risk gross written premium is {il_gwp_0}; the 2031 anchor-book risk gross written premium is {il_gwp_4}. These are plan defaults, not a forecast this meeting adopts.":
        "פרמיית סיכון ברוטו בשנת הפיילוט היא {il_gwp_0}; פרמיית הסיכון הברוטו של ספר העוגן ב־2031 היא {il_gwp_4}. אלה ברירות המחדל של התוכנית, לא תחזית שהפגישה מאמצת.",
    "Three roles, one conversation": "שלושה תפקידים, שיחה אחת",
    "An operational role is a named clinical lead on a fictional pilot: an exclusion review or a functional opinion, with a written deliverable. The pilot measures turnaround and requests for evidence, not the approval rate.":
        "תפקיד תפעולי הוא אחריות קלינית נקובה על פיילוט מדומה: בדיקה חוזרת של החרגה או חוות דעת תפקודית, עם תוצר כתוב. הפיילוט מודד זמן למענה ובקשות לראיות, לא את שיעור האישורים.",
    "A business co-founder conversation is separate from that pilot and from any medical licence. An investment conversation is also separate: the plan’s seed is {seed} on {pre} pre-money ({post} post). No commitment, allocation or price is set today.":
        "שיחה על מייסד עסקי שותף נפרדת מן הפיילוט ומכל רישיון רפואי. גם שיחת ההשקעה נפרדת: הסיד של התוכנית הוא {seed} על שווי של {pre} לפני הכסף ({post} אחריו). היום לא נקבעים התחייבות, הקצאה או מחיר.",
    "Underwriting and claims, as the desks already work": "חיתום ותביעות, כפי שהשולחנות כבר עובדים",
    "The underwriting desk shows the handoff queue and prints the recorded risk. A blank score uses the stored assessment; a recorded zero stays zero; a missing value is shown as not recorded.":
        "שולחן החיתום מציג את תור ההעברות ומדפיס את הסיכון שנרשם. ציון ריק משתמש בהערכה השמורה; אפס שנרשם נשאר אפס; ערך חסר מוצג כלא תועד.",
    "The claims desk keeps the policy definition, the documented function and the missing evidence apart. A functional opinion explains the findings. The carrier decides the claim.":
        "שולחן התביעות מפריד בין הגדרת הפוליסה, התפקוד שתועד והראיה שעדיין חסרה. חוות דעת תפקודית מסבירה את הממצאים. המבטח מכריע בתביעה.",
    "Marketplace and cash, without mixing the books": "הזירה והמזומן, בלי לערבב את הספרים",
    "A consulting order has a customer price, a platform commission and a supplier entitlement. Delivery, customer confirmation and settlement are counted separately. Premiums and claim payments stay off that book.":
        "להזמנת ייעוץ יש מחיר ללקוח, עמלת פלטפורמה וזכאות ספק. המסירה, אישור הלקוח והסליקה נספרים בנפרד. פרמיות ותשלומי תביעות נשארים מחוץ לספר הזה.",
    "A supplier may draft only its own storyboard. Opening the supplier desk in Hebrew translates the shell. It does not open another supplier’s scenes or the media library.":
        "ספק רשאי לנסח רק את לוח הסיפור שלו. פתיחת שולחן הספק בעברית מתרגמת את המעטפת. היא אינה פותחת סצנות של ספק אחר ואינה פותחת את ספריית המדיה.",
    "Capital and the path already in the plan": "ההון והמסלול שכבר כתובים בתוכנית",
    "Seed {seed} on {pre} pre-money; Series A {series_a} is indicative; group EBITDA is positive in {first_positive}. The carrier’s capital and a reinsurer’s capacity are not this seed.":
        "סיד {seed} על שווי של {pre} לפני הכסף; סבב A‏ {series_a} הוא אינדיקטיבי; ה־EBITDA הקבוצתי חיובי ב־{first_positive}. ההון של המבטח והקיבולת של מבטח המשנה אינם הסיד הזה.",
    "The plan reaches {markets_2031} markets by 2031. Israel is the anchor. A clinical partner who proves the pilot can be the person later markets learn from. That is a possibility this deck names, not a role already granted.":
        "התוכנית מגיעה ל־{markets_2031} שווקים עד 2031. ישראל היא העוגן. שותף קליני שמוכיח את הפיילוט יכול להיות האדם שממנו שווקים מאוחרים לומדים. זו אפשרות שהמצגת מציינת, לא תפקיד שכבר הוענק.",
    "The decision to leave with": "ההחלטה לצאת איתה",
    "Choose one fictional case, one clinical lead on each side and one written deliverable. The next meeting can design the pilot, open the co-founder terms or hold the investment discussion. Each stays on its own page.":
        "בוחרים מקרה מדומה אחד, אחראי קליני אחד מכל צד ותוצר כתוב אחד. הפגישה הבאה יכולה לתכנן את הפיילוט, לפתוח את תנאי המייסד השותף או לקיים את שיחת ההשקעה. כל אחת נשארת בעמוד שלה.",
    "Nothing is bound today. No equity, fee or appointment is created by opening this deck. The figures regenerate from {plan_version}, and the books are not written by this meeting.":
        "היום דבר אינו מחייב. פתיחת המצגת אינה יוצרת אקוויטי, שכר טרחה או מינוי. הנתונים מתחדשים מ־{plan_version}, והספרים אינם נכתבים על ידי הפגישה הזו.",
    "Dr. Udi Frishman · 13 December 2026": "ד״ר אודי פרישמן · 13 בדצמבר 2026",
    "Slide {n} — {title}": "שקף {n} — {title}",
    "Spoken line": "השורה המדוברת",
    "Meeting facts": "פרטי הפגישה",
    "Item": "פריט",
    "Detail": "פירוט",
    "Date": "תאריך",
    "Time": "שעה",
    "Place": "מקום",
    "Counterpart": "בן השיח",
    "PHINS": "PHINS",
    "Subject": "נושא",
    "Status": "מצב",
    "Internal · Confidential.": "פנימי · חסוי.",
}


def fill(text: str, plan: Mapping[str, Any]) -> str:
    """Translate once, then fill from the document's own figure registry."""
    speak = _current_translator()
    translated = speak(str(text or ""))
    with language_context(Translator(speak.lang, table=speak.table)):
        return _fill(translated, plan, False).strip()


def placeholder_keys() -> List[str]:
    keys: set = set()
    for slide in deck_slides():
        keys.update(_PLACEHOLDER.findall(str(slide.get("kicker") or "")))
        for bullet in slide["bullets"]:
            keys.update(_PLACEHOLDER.findall(bullet))
    keys.discard("il_face")
    return sorted(keys)


def scene_storage_key(slide_no: int, paragraph_no: int, lang: str = "en") -> str:
    prefix = HEBREW_SCENE_KEY_PREFIX if normalize_lang(lang) == "he" else SCENE_KEY_PREFIX
    return f"{prefix}s{int(slide_no):02d}p{int(paragraph_no):02d}"


def is_frishman_scene_key(key: Any) -> bool:
    return str(key or "").startswith(SCENE_KEY_PREFIX)


def lang_of_scene_key(key: Any) -> str:
    return "he" if str(key or "").startswith(HEBREW_SCENE_KEY_PREFIX) else "en"


def store_name_for_lang(lang: str = "en") -> str:
    return STORE_NAME_HE if normalize_lang(lang) == "he" else STORE_NAME


def store_name_for_key(key: Any) -> str:
    return store_name_for_lang(lang_of_scene_key(key))


def page_path_for_lang(lang: str = "en") -> str:
    return PAGE_PATH_HE if normalize_lang(lang) == "he" else PAGE_PATH


def catalog(lang: str = "en") -> List[Dict[str, Any]]:
    from services.investor_deck_video import InvestorDeckError, campaign_id_for

    language = normalize_lang(lang)
    speak = translator_for(language)
    before = set(speak.misses)
    rows: List[Dict[str, Any]] = []
    for slide_no, slide in enumerate(deck_slides(), 1):
        title_en = str(slide.get("title") or "")
        bullets = list(slide.get("bullets") or [])
        chart_id = str(SLIDE_CHARTS.get(title_en) or "")
        raw_kicker = str(slide.get("kicker") or "")
        for paragraph_no, template in enumerate(bullets, 1):
            key = scene_storage_key(slide_no, paragraph_no, language)
            rows.append({
                "scene_key": key,
                "deck": DECK_ID,
                "lang": language,
                "slide_no": slide_no,
                "paragraph_no": paragraph_no,
                "paragraph_count": len(bullets),
                "slide_title": speak(title_en),
                "kicker": speak(raw_kicker) if raw_kicker else "",
                "template": speak(str(template)),
                "chart_id": chart_id,
                "photo": "",
                "campaign_id": campaign_id_for(key),
                "duration_seconds": SCENE_SECONDS,
            })
    missing = set(speak.misses) - before
    if language == "he" and missing:
        raise InvestorDeckError(
            "Hebrew deck text is incomplete. Nothing was prepared. "
            f"Missing {len(missing)} sentence(s)."
        )
    return rows


def spec_for(key: str) -> Optional[Dict[str, Any]]:
    wanted = str(key or "").strip()
    if not is_frishman_scene_key(wanted):
        return None
    for row in catalog(lang_of_scene_key(wanted)):
        if row["scene_key"] == wanted:
            return dict(row)
    return None


def chart_ids() -> List[str]:
    seen: List[str] = []
    for spec in catalog():
        chart_id = spec.get("chart_id") or ""
        if chart_id and chart_id not in seen:
            seen.append(chart_id)
    return seen


def slide_specs(lang: str = "en") -> List[Dict[str, Any]]:
    language = normalize_lang(lang)
    rows: List[Dict[str, Any]] = []
    seen: Dict[int, Dict[str, Any]] = {}
    for scene in catalog(language):
        number = int(scene["slide_no"])
        row = seen.get(number)
        if row is None:
            row = {
                "slide_no": number,
                "title": str(scene.get("slide_title") or ""),
                "kicker": str(scene.get("kicker") or ""),
                "bullets": [],
                "chart_id": str(scene.get("chart_id") or ""),
                "photo": "",
                "lang": language,
            }
            seen[number] = row
            rows.append(row)
        row["bullets"].append(str(scene.get("template") or ""))
    return rows


def charts(plan: Mapping[str, Any], lang: str = "en") -> Dict[str, Any]:
    out: Dict[str, Any] = {}
    with language_context(translator_for(lang)):
        for chart_id in chart_ids():
            spec = chart_by_id(plan, chart_id)
            out[chart_id] = {"id": chart_id, "title": str(spec.get("title") or ""), "svg": render_svg(spec)}
    return out


def _scripts_for_slide(slide_no: int, scenes: Optional[Sequence[Mapping[str, Any]]]) -> List[Dict[str, Any]]:
    rows: List[Dict[str, Any]] = []
    for item in scenes or []:
        if not isinstance(item, Mapping):
            continue
        try:
            number = int(item.get("slide_no") or 0)
        except (TypeError, ValueError):
            continue
        if number != slide_no:
            continue
        rows.append({
            "scene_key": str(item.get("scene_key") or ""),
            "paragraph_no": int(item.get("paragraph_no") or 0),
            "spoken": str(item.get("script") or ""),
            "on_slide": str(item.get("narration") or ""),
            "presenter_label": str(item.get("presenter_label") or ""),
            "duration_seconds": SCENE_SECONDS,
            "in_stream": bool(item.get("in_stream")),
            "playback_url": str(item.get("playback_url") or "") if item.get("in_stream") else "",
            "figures_current": bool(item.get("figures_current")),
            "stored": bool(item.get("stored")),
            "integrity_ok": item.get("integrity_ok") is not False,
        })
    rows.sort(key=lambda row: row["paragraph_no"])
    return rows


def presentation_of(
    plan: Mapping[str, Any],
    scenes: Optional[Sequence[Mapping[str, Any]]] = None,
    *,
    chart_svgs: Optional[Mapping[str, Any]] = None,
    lang: str = "en",
) -> Dict[str, Any]:
    """Slides and the spoken script. Nothing here is written back."""
    from services.investor_deck_video import _chart_svg, _filmed_for_slide

    language = normalize_lang(lang)
    speak = translator_for(language)
    slides: List[Dict[str, Any]] = []
    with language_context(speak):
        for spec in slide_specs(language):
            number = int(spec["slide_no"])
            chart_id = str(spec.get("chart_id") or "")
            slides.append({
                "slide_no": number,
                "title": str(spec.get("title") or ""),
                "kicker": fill(str(spec.get("kicker") or ""), plan),
                "bullets": [fill(bullet, plan) for bullet in spec.get("bullets") or []],
                "chart_id": chart_id,
                "chart_svg": _chart_svg(chart_svgs, chart_id),
                "photo": "",
                "photo_url": "",
                "media": {"asset_id": "", "playback_url": "", "name": "", "intact": False, "withheld": False},
                "filmed": _filmed_for_slide(number, scenes),
                "script": _scripts_for_slide(number, scenes),
            })
    scene_total = len(catalog(language))
    return {
        "deck": DECK_ID,
        "part": speak("Dr. Udi Frishman · 13 December 2026"),
        "lang": language,
        "page_path": page_path_for_lang(language),
        "meeting": meeting_facts(language),
        "slide_count": len(slides),
        "scene_count": scene_total,
        "film_seconds_max": SCENE_SECONDS * scene_total,
        "filmed_count": sum(1 for slide in slides for row in slide["script"] if row["in_stream"]),
        "slides": slides,
        "scenario": {
            "active": False,
            "content_hash": str(plan.get("content_hash") or ""),
            "canonical": bool(plan.get("canonical")),
            "plan_version": str(plan.get("plan_version") or ""),
        },
        "watermark": {"images": [], "intact": False, "withheld": False},
    }
