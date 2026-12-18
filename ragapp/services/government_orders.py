import re
import datetime

# ---------------------------------------------------------------------
# Date parsing
# ---------------------------------------------------------------------
_DATE_FORMATS = [
    "%d.%m.%Y", "%d-%m-%Y", "%d/%m/%Y",
    "%d.%m.%y", "%d-%m-%y", "%d/%m/%y",
    "%Y-%m-%d", "%Y/%m/%d",
    "%d %B %Y", "%d %b %Y",
    "%B %d, %Y", "%b %d, %Y",
]

_DATE_PATTERN = re.compile(
    r"\d{1,2}[./\-]\d{1,2}[./\-]\d{2,4}|\d{4}-\d{1,2}-\d{1,2}|"
    r"\d{1,2}\s+[A-Za-z]+\s+\d{4}|[A-Za-z]+\s+\d{1,2},?\s+\d{4}"
)


def parse_go_date(date_str):
    """Best-effort parse of a govt-order date string into a datetime.date."""
    if not date_str:
        return None
    date_str = str(date_str).strip()

    for fmt in _DATE_FORMATS:
        try:
            return datetime.datetime.strptime(date_str, fmt).date()
        except ValueError:
            continue

    match = _DATE_PATTERN.search(date_str)
    if match:
        candidate = match.group(0)
        for fmt in _DATE_FORMATS:
            try:
                return datetime.datetime.strptime(candidate, fmt).date()
            except ValueError:
                continue
    return None


# ---------------------------------------------------------------------
# Metadata field lookup
# ---------------------------------------------------------------------
def _find_metadata_field(metadata, patterns):
    """Return the value of the first metadata key whose name matches any
    of the given regex patterns (case-insensitive)."""
    for key, value in metadata.items():
        for pattern in patterns:
            if re.search(pattern, key, flags=re.IGNORECASE):
                if value not in (None, ""):
                    return value
    return None


_GO_NO_PATTERNS = [r"g\.?\s*o\.?\s*no", r"order\s*no", r"memo\s*no", r"^no\.?$"]
_GO_DATE_PATTERNS = [r"date"]
_GO_SUBJECT_PATTERNS = [r"subject", r"title", r"particulars", r"heading"]


# ---------------------------------------------------------------------
# Category inference
# ---------------------------------------------------------------------
CATEGORY_KEYWORDS = [
    ("Pay & Allowances", [
        "pay scale", "pay scales", "pay commission", "pay structure",
        "pay and allowance", "pay of the", "revision of pay",
        "dearness allowance", "house rent allowance", "h.r.a", "hra",
        "medical allowance", "arrears", "increment", "ad-hoc bonus",
        "adhoc bonus", "fellowship", "incentive", "grant of incentives",
        "festival advance", "rop a", "ropa", "salary",
    ]),
    ("Retirement & Pension", [
        "death-cum-retirement", "death cum retiring", "retirement benefit",
        "superannuation", "pension", "provident fund", "gpf",
        "voluntary retirement",
    ]),
    ("Leave", [
        "leave rule", "leave rules", "casual leave", "study leave",
        "earned leave", "maternity leave", "paternity", "child care leave",
        "leave encashment", "list of holidays", "leave for",
    ]),
    ("Recruitment & Appointment", [
        "recruitment rule", "recruitment of", "appointment of",
        "minimum qualification", "eligibility", "selection", "vacancy",
        "guest faculty", "direct recruitment",
    ]),
    ("Promotion & Career Advancement", [
        "promotion to", "career advancement", "redesignation",
        "placement in the post", "cas ", "api score",
    ]),
    ("Reservation & Disability", [
        "reservation", "persons with disabilities", "sc/st", "obc",
        "backward class", "relaxation/facilities",
    ]),
    ("Admissions", [
        "admission into", "online admission", "on-line admission",
        "sanctioned seats", "enhanced", "enhancement of sanctioned",
    ]),
    ("Student Affairs & Elections", [
        "students' union", "students union", "election to",
        "elections to the students",
    ]),
    ("Establishment & Posts", [
        "creation of", "sanctioned post", "temporary post", "cadre",
        "conversion of", "conferment of the status", "establishment",
        "raised to 40 years", "age limit",
    ]),
    ("Grants & Finance", [
        "grant-in-aid", "grant in aid", "financial grant", "budget",
        "funds", "cosa software", "five year plan",
    ]),
    ("Examinations", [
        "examination", "answer script", "checking answer",
    ]),
    ("Institutional Policy & Regulation", [
        "private universit", "ncte regulation", "naac", "accreditation",
        "policy and guideline", "regulations on", "residential",
        "domiciled certificate",
    ]),
]


def infer_category(subject_text: str) -> str:
    """Rule-based category tagging from the Subject/Title text already
    extracted from the PDF's table — no manual tagging, no LLM call."""
    text = (subject_text or "").lower()
    for category, keywords in CATEGORY_KEYWORDS:
        if any(kw in text for kw in keywords):
            return category
    return "Uncategorized"


# ---------------------------------------------------------------------
# Persist GOs to Django DB
# ---------------------------------------------------------------------
def save_government_orders(output, source_pdf):
    """
    Upserts one GovernmentOrder row per entry from extract_pdf_content()'s
    output. Returns {new_id: pk} so chunks can be tagged with which GO
    row they belong to.
    """
    from ragapp.models import GovernmentOrder  # local import avoids circular import

    new_id_to_pk = {}

    for item in output:
        md = item["Meta_data"]
        page_contents = item.get("Page_contents", [])

        order_number = _find_metadata_field(md, _GO_NO_PATTERNS) or ""
        subject = _find_metadata_field(md, _GO_SUBJECT_PATTERNS) or md.get("title") or ""
        date_raw = _find_metadata_field(md, _GO_DATE_PATTERNS)
        parsed_date = parse_go_date(date_raw)

        book_pages = md.get("book_pages") or []
        pdf_pages = [p["pdf_page"] for p in page_contents] or [0]

        go, _created = GovernmentOrder.objects.update_or_create(
            source_pdf=source_pdf,
            order_number=order_number,
            pdf_page_start=pdf_pages[0],
            defaults={
                "date": parsed_date,
                "year": parsed_date.year if parsed_date else None,
                "subject": subject,
                "category": infer_category(subject),
                "book_page_start": book_pages[0] if book_pages else None,
                "book_page_end": book_pages[-1] if book_pages else None,
                "pdf_page_end": pdf_pages[-1],
                "full_text": item["Content"],
            },
        )
        new_id_to_pk[md.get("new_id")] = go.pk

    return new_id_to_pk
