"""Public Official Journal documents linked by TRON case details."""

import json
import re
from datetime import timezone

from trade_notices import EU_HOST, EU_LIST_PATH, EU_URL, _CST, _ID, _download_listing, _eu_day, _official_parts, _text


_DETAIL_PREFIX = "/investigations/api/eucase/details/"
_EUR_LEX_HOST = "eur-lex.europa.eu"
_LANGUAGES = frozenset("BG CS DA DE EL EN ES ET FI FR GA HR HU IT LT LV MT NL PL PT RO SK SL SV".split())
_DOCUMENT_PATH = re.compile(r"/legal-content/([A-Z]{2})/TXT(?:/PDF)?/")
_DOCUMENT_QUERY = re.compile(r"uri=OJ:([CL]_[0-9]{9})")
_CASE_ID = re.compile(_ID)
_NON_JOURNAL_TYPE = re.compile(
    r"guidance\b|questionnaire\b|sampling form\b|information on inputs\b|information about complaint\b",
    re.IGNORECASE,
)
_PRIORITY_SLOTS = 4
_ROTATION_SLOTS = 4
_REVISIT_SLOTS = 2
MAX_ARCHIVE_CASES = 4
MAX_DOWNLOADS = 1 + _PRIORITY_SLOTS + _ROTATION_SLOTS + MAX_ARCHIVE_CASES


def _document_parts(url):
    parts = _official_parts(url, _EUR_LEX_HOST)
    if parts:
        path = _DOCUMENT_PATH.fullmatch(parts.path)
        query = _DOCUMENT_QUERY.fullmatch(parts.query)
        if path and path[1] in _LANGUAGES and query:
            return f"https://{_EUR_LEX_HOST}{parts.path}?{parts.query}", path[1], query[1]
    return None


def sanitize_document_url(url):
    """Keep only original EUR-Lex Official Journal item links."""
    parts = _document_parts(url)
    return parts[0] if parts else None


def journal_number(url):
    """Identify the legal document independently of language and format."""
    parts = _document_parts(url)
    return parts[2] if parts else None


def _archive_ids(source):
    values = source.get("archive_case_ids", ())
    if not isinstance(values, (list, tuple)) or len(values) > MAX_ARCHIVE_CASES:
        raise ValueError(f"archive_case_ids must be a list of at most {MAX_ARCHIVE_CASES} TRON case IDs")
    ids = {}
    for value in values:
        if type(value) not in (int, str) or not _CASE_ID.fullmatch(str(value)):
            raise ValueError("archive_case_ids must contain only positive numeric TRON case IDs")
        ids[int(value)] = None
    return list(ids)


def _select_cases(rows, archive_ids, now, revisit_ids=()):
    if not isinstance(rows, list):
        raise ValueError("Expected a TRON ongoing case list")
    current = set()
    dates = {}
    for row in rows:
        if not isinstance(row, dict):
            continue
        case_id, started = row.get("id"), row.get("initDate")
        if type(case_id) is not int or not _CASE_ID.fullmatch(str(case_id)):
            continue
        current.add(case_id)
        if row.get("hasDetailPage") is not True:
            continue
        # Undated cases still participate in rotation, but are not priority cases.
        if type(started) is not int:
            started = None
        previous = dates.get(case_id)
        if previous is None or (started is not None and started > previous):
            dates[case_id] = started

    revisit = sorted({i for i in revisit_ids if type(i) is int and _CASE_ID.fullmatch(str(i))}
                     - current - set(archive_ids))
    if now.utcoffset() is None:
        now = now.replace(tzinfo=_CST)
    hour = int(now.astimezone(timezone.utc).timestamp() // 3600)

    def batch(ids, slots):
        if not ids:
            return []
        batches = (len(ids) + slots - 1) // slots
        start = (hour % batches) * slots
        return ids[start:start + slots]

    priority_slots = _PRIORITY_SLOTS - (_REVISIT_SLOTS if revisit else 0)
    revisit = batch(revisit, _REVISIT_SLOTS)
    latest = sorted((i for i in dates if dates[i] is not None), key=lambda i: (-dates[i], -i))
    selected = list(dict.fromkeys(latest[:priority_slots] + archive_ids + revisit))
    return selected + batch(sorted(dates.keys() - set(selected)), _ROTATION_SLOTS)


def _documents(source, cfg, download, case_id):
    path = f"{_DETAIL_PREFIX}{case_id}"
    content = _download_listing({**source, "url": f"https://{EU_HOST}{path}"}, cfg, download, EU_HOST, path)
    case = json.loads(content)
    if not isinstance(case, dict) or type(case.get("id")) is not int or case["id"] != case_id:
        raise ValueError(f"Unexpected TRON detail record for case {case_id}")
    number, name = _text(case.get("caseNumber")), _text(case.get("shortName"))
    publications = case.get("publications")
    if publications is None and case.get("hasPublications") is False:
        publications = []
    if not number or not isinstance(publications, list):
        raise ValueError(f"Invalid TRON publication list for case {case_id}")

    documents = []
    for row in publications:
        if not isinstance(row, dict) or type(row.get("caseId")) is not int or row["caseId"] != case_id:
            continue
        kind = _text(row.get("typeOfPublication"))
        if (not kind or _NON_JOURNAL_TYPE.match(kind) or row.get("publicationOfTypeGuide") is True
                or row.get("fileExtension")):
            continue
        # The original URL is authoritative; never resolve an attachment, N/A,
        # or derived urlTransformed. The original also preserves the OJ language.
        link = _document_parts(row.get("url"))
        if link is None:
            continue
        title, published = _text(row.get("contents")), _eu_day(row.get("datePublication"))
        if not title or published is None:
            continue
        url, language, journal_id = link
        documents.append({
            "id": f"eu-tron-doc:{case_id}:{journal_id}:{language}",
            "title": title,
            "url": url,
            "summary": " | ".join(filter(None, (f"Case No. {number}", name, kind))),
            "published": published,
            "published_precision": "day",
            "case_number": number,
            "case_id": case_id,
            "publication_type": kind,
        })
    return documents


def fetch(source, cfg, now, download, *, on_failure, revisit_ids=()):
    """Fetch the ongoing root and bounded case details; report partial failures."""
    if source.get("url") != EU_URL:
        raise ValueError("EU document source URL must be the TRON ongoing case list")
    archive_ids = _archive_ids(source)
    content = _download_listing(source, cfg, download, EU_HOST, EU_LIST_PATH)
    case_ids = _select_cases(json.loads(content), archive_ids, now, revisit_ids)

    documents, failures = {}, []
    for case_id in case_ids:
        try:
            items = _documents(source, cfg, download, case_id)
        except (OSError, ValueError, RuntimeError) as exc:
            failures.append(exc)
            continue
        for item in items:
            documents.setdefault(item["id"], item)
    if failures and len(failures) == len(case_ids):
        raise failures[0]
    for exc in failures:
        on_failure(exc)
    return sorted(documents.values(), key=lambda item: (-item["published"].toordinal(), item["id"]))
