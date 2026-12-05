"""Public documents from the UK Trade Remedies Authority register."""

import re
from dataclasses import dataclass, field
from datetime import date, datetime, time, timedelta, timezone
from html.parser import HTMLParser
from urllib.parse import urlsplit

from requests import RequestException


HOST = "public-file.trade-remedies.service.gov.uk"
ROOT = f"https://{HOST}/"
CST = timezone(timedelta(hours=8), "CST")
_PRIORITY_SLOTS = 4
_ROTATION_SLOTS = 4
_RECENT_DAYS = 30
MAX_DOWNLOADS = 1 + _PRIORITY_SLOTS + _ROTATION_SLOTS
_ROOT_TABLES = {"active-table": 8, "completed-table": 7}
_CASE_PATH = re.compile(r"/case/([A-Za-z]{2}[0-9]{4})")
_SUBMISSION_PATH = re.compile(r"/case/([A-Za-z]{2}[0-9]{4})/submission/([0-9]{1,12}|s-[0-9]{10}-[a-z0-9]{4})")
_DISPLAY_DATE = re.compile(r"([0-9]{1,2}) ([A-Za-z]{3}) ([0-9]{4})")
_MONTHS = "jan feb mar apr may jun jul aug sep oct nov dec".split()
_VOID = set("area base br col embed hr img input link meta param source track wbr".split())
_PARTY = "trade remedies authority"


def _text(parts):
    return " ".join("".join(parts).split())


@dataclass
class _Cell:
    text: list = field(default_factory=list)
    links: list = field(default_factory=list)


class _RegisterTables(HTMLParser):
    """Read only the register tables, omitting mobile labels and hidden sort keys."""

    def __init__(self, content):
        super().__init__()
        self.rows = {}
        self._stack = []
        self.feed(content.decode("utf-8", errors="replace"))
        self.close()

    def handle_starttag(self, tag, attrs):
        _, public, table, row, cell, anchor, hidden = self._stack[-1] if self._stack else (None,) * 7
        attrs = dict(attrs)
        classes = (attrs.get("class") or "").split()
        style = re.sub(r"\s+", "", (attrs.get("style") or "").lower())
        hidden = (hidden or tag in {"script", "style", "template"} or "hidden" in attrs
                  or "govuk-visually-hidden--mobile" in classes
                  or any(rule in {"display:none", "display:none!important"} for rule in style.split(";")))
        if not hidden:
            element_id = attrs.get("id")
            public = public or element_id == "publicFiles"
            if tag == "table":
                table = (element_id if not table and (element_id in _ROOT_TABLES
                         or (public and element_id == "submission-table")) else None)
                if table:
                    self.rows.setdefault(table, [])
                row = cell = anchor = None
            elif tag == "tr" and table:
                row, cell, anchor = [], None, None
            elif tag == "td" and row is not None:
                cell, anchor = _Cell(), None
                row.append(cell)
            elif tag == "a" and cell is not None:
                anchor = []
                cell.links.append((attrs.get("href"), anchor))
            elif tag == "br":
                self.handle_data(" ")
        if tag not in _VOID:
            self._stack.append((tag, public, table, row, cell, anchor, hidden))

    def handle_data(self, data):
        if self._stack:
            _, _, _, _, cell, anchor, hidden = self._stack[-1]
            if cell is not None and not hidden:
                cell.text.append(data)
                if anchor is not None:
                    anchor.append(data)

    def handle_endtag(self, tag):
        if tag in _VOID:
            return
        for i in range(len(self._stack) - 1, -1, -1):
            opened, _, table, row, _, _, hidden = self._stack[i]
            if opened == tag:
                del self._stack[i:]
                if tag == "tr" and table and row and not hidden:
                    self.rows[table].append(row)
                return


def _official_path(url, *, relative=False):
    if (not isinstance(url, str) or not url or "\\" in url or "?" in url or "#" in url
            or any(c.isspace() or ord(c) < 32 or ord(c) == 127 for c in url)):
        return None
    if relative and url.startswith("/") and not url.startswith("//"):
        return url
    try:
        parts = urlsplit(url)
    except ValueError:
        return None
    if parts.scheme == "https" and parts.netloc.lower() in {HOST, HOST + ":443"}:
        return parts.path or "/"
    return None


def submission_url(url, case_number=None):
    match = _SUBMISSION_PATH.fullmatch(_official_path(url) or "")
    if not match or (case_number is not None and match[1].upper() != case_number):
        return None
    return f"{ROOT}case/{match[1].lower()}/submission/{match[2]}"


def _date(value):
    try:
        if re.fullmatch(r"[0-9]{4}-[0-9]{2}-[0-9]{2}", value):
            return date.fromisoformat(value)
        if match := _DISPLAY_DATE.fullmatch(value):
            day, month, year = match.groups()
            return date(int(year), _MONTHS.index(month.lower()) + 1, int(day))
    except ValueError:
        pass
    return None


@dataclass(frozen=True)
class _Case:
    number: str
    title: str
    activity: date | None


def _cases(content):
    tables = _RegisterTables(content).rows
    if not any(name in tables for name in _ROOT_TABLES):
        raise ValueError("TRA register case tables are missing")
    cases = {}
    for name, width in _ROOT_TABLES.items():
        for row in tables.get(name, ()):
            if len(row) != width or len(row[0].links) != 1:
                continue
            href, label = row[0].links[0]
            path = _official_path(href, relative=True)
            match = _CASE_PATH.fullmatch(path or "")
            number = _text(label).upper()
            title = _text(row[1].text)
            if not match or match[1].upper() != number or not title:
                continue
            activity = _date(_text(row[6].text)) or _date(_text(row[5].text))
            case = cases.get(number)
            if case is None or (activity or date.min) > (case.activity or date.min):
                cases[number] = _Case(number, title, activity)
    return cases


def _selected_cases(cases, now):
    local = now.astimezone(CST) if now.utcoffset() is not None else now.replace(tzinfo=CST)
    today = local.date()
    recent = [case for case in cases.values()
              if case.activity and 0 <= (today - case.activity).days < _RECENT_DAYS]
    recent.sort(key=lambda case: (-case.activity.toordinal(), case.number))
    priority = recent[:_PRIORITY_SLOTS]
    priority_ids = {case.number for case in priority}
    remaining = [cases[number] for number in sorted(cases.keys() - priority_ids)]
    if not remaining:
        return priority
    batches = (len(remaining) + _ROTATION_SLOTS - 1) // _ROTATION_SLOTS
    hour = int(local.timestamp() // 3600)
    start = (hour % batches) * _ROTATION_SLOTS
    return priority + remaining[start:start + _ROTATION_SLOTS]


def _documents(content, case):
    tables = _RegisterTables(content).rows
    if "submission-table" not in tables:
        raise ValueError("TRA public submission table is missing")
    for row in tables["submission-table"]:
        if len(row) != 5 or _text(row[1].text).casefold() != _PARTY or len(row[0].links) != 1:
            continue
        href, label = row[0].links[0]
        match = _SUBMISSION_PATH.fullmatch(_official_path(href, relative=True) or "")
        title, day = _text(label), _date(_text(row[3].text))
        if not match or match[1].upper() != case.number or not title or day is None:
            continue
        yield {"id": f"{case.number}:{match[2]}", "title": title,
               "url": f"{ROOT}case/{case.number.lower()}/submission/{match[2]}",
               "summary": f"{case.number}: {case.title}",
               "published": datetime.combine(day, time.min, CST),
               "published_precision": "day", "case_number": case.number}


def fetch(source, cfg, now, download, *, on_failure=None):
    """Return public documents from up to eight case pages, reporting partial failures."""
    if _official_path(source.get("url")) != "/":
        raise ValueError("TRA source URL must be the HTTPS register root")

    def read(path):
        content, final_url = download({**source, "url": ROOT.rstrip("/") + path}, cfg, official_host=HOST)
        if _official_path(final_url) != path:
            raise ValueError("Unexpected TRA register response URL")
        return content

    cases = _selected_cases(_cases(read("/")), now)
    documents, failures = {}, []
    for case in cases:
        try:
            items = list(_documents(read(f"/case/{case.number.lower()}"), case))
        except (RequestException, OSError, ValueError, RuntimeError) as exc:
            failures.append(exc)
            continue
        for item in items:
            documents.setdefault(item["id"], item)
    if failures and len(failures) == len(cases):
        raise failures[0]
    if on_failure is not None:
        for exc in failures:
            on_failure(exc)
    return sorted(documents.values(), key=lambda item: (-item["published"].date().toordinal(), item["id"]))
