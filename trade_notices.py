"""Read-only official trade-remedy listings. No detail or attachment downloads."""

import json
import re
from datetime import datetime, timedelta, timezone
from html.parser import HTMLParser
from urllib.parse import urlsplit
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from requests import RequestException


EU_HOST = "tron.trade.ec.europa.eu"
EU_LIST_PATH = "/investigations/api/eucase/list/ongoing"
EU_CASE_PATH = "/investigations/case-view"
EU_URL = f"https://{EU_HOST}{EU_LIST_PATH}"
MOFCOM_HOST = "www.mofcom.gov.cn"
_MOFCOM_ROOT = "/zcfb/blgg/gg/"
MOFCOM_LIST_PATH = _MOFCOM_ROOT + "index.html"
MOFCOM_URL = f"https://{MOFCOM_HOST}{MOFCOM_LIST_PATH}"
MOFCOM_ANNUAL_PATH = re.compile(rf"{_MOFCOM_ROOT}[0-9]{{4}}/index\.html")
MOFCOM_ARTICLE_PATH = re.compile(rf"{_MOFCOM_ROOT}[0-9]{{4}}/art/[0-9]{{4}}/art_([0-9a-f]{{32}})\.html")

_CST = timezone(timedelta(hours=8))
_EPOCH = datetime(1970, 1, 1, tzinfo=timezone.utc)
_ID = r"[1-9][0-9]{0,15}"
_EU_QUERY = re.compile(rf"caseId=({_ID})")
_IMPORT_REMEDY = re.compile(
    r"反倾销|反补贴|保障措施|反规避调查|进口[^，。；]{0,60}(?:国家安全|产业竞争力)(?:立案)?调查"
)
_DAY = re.compile(r"[0-9]{4}-[0-9]{2}-[0-9]{2}")

try:
    _BRUSSELS = ZoneInfo("Europe/Brussels")
except ZoneInfoNotFoundError:
    _BRUSSELS = None


def _official_parts(url, host, path=None):
    if not isinstance(url, str) or any(
        ch.isspace() or ord(ch) < 32 or ord(ch) == 127 or ch in "\\#" for ch in url
    ):
        return None
    try:
        parts = urlsplit(url)
    except ValueError:
        return None
    if parts.scheme == "https" and parts.netloc.lower() == host and (path is None or parts.path == path):
        return parts
    return None


def _detail_url(url, host, path, query, key):
    parts = _official_parts(url, host, path)
    match = query.fullmatch(parts.query) if parts else None
    return f"https://{host}{path}?{key}={match[1]}" if match else ""


def sanitize_eu_url(url):
    """Keep only TRON's public case-view route and one numeric caseId."""
    return _detail_url(url, EU_HOST, EU_CASE_PATH, _EU_QUERY, "caseId")


def eu_case_id(url):
    """Extract the numeric case ID from an allowlisted TRON case-view URL."""
    parts = _official_parts(url, EU_HOST, EU_CASE_PATH)
    match = _EU_QUERY.fullmatch(parts.query) if parts else None
    return int(match[1]) if match else None


def sanitize_mofcom_url(url):
    """Allow only query-free original articles on the MOFCOM main site."""
    parts = _official_parts(url, MOFCOM_HOST)
    if parts and "?" not in url and MOFCOM_ARTICLE_PATH.fullmatch(parts.path):
        return f"https://{MOFCOM_HOST}{parts.path}"
    return ""


def _download_listing(source, cfg, download, host, path):
    content, final_url = download(source, cfg, official_host=host)
    if _official_parts(final_url, host, path) is None or "?" in final_url:
        raise ValueError(f"Unexpected official listing URL for {host}")
    return content


def _day_in_cst(day):
    return datetime(day.year, day.month, day.day, tzinfo=_CST)


def _last_sunday(year, month):
    end = datetime(year, month, 31, 1, tzinfo=timezone.utc)
    return end - timedelta(days=(end.weekday() + 1) % 7)


def _eu_day(value):
    if type(value) is not int:
        return None
    try:
        utc = _EPOCH + timedelta(milliseconds=value)
        if _BRUSSELS is not None:
            local = utc.astimezone(_BRUSSELS)
        else:
            # Current EU DST rules, bounded for Windows without IANA tzdata.
            # The list and official RSS agree that the value is local midnight.
            if utc.hour not in (22, 23) or utc.minute or utc.second or utc.microsecond:
                return None
            year = utc.year
            if not 2022 <= year <= 2030:
                raise RuntimeError("Europe/Brussels tzdata is required for this TRON date")
            summer = _last_sunday(year, 3) <= utc < _last_sunday(year, 10)
            local = utc + timedelta(hours=2 if summer else 1)
    except (OverflowError, ValueError):
        return None
    if local.hour or local.minute or local.second or local.microsecond:
        return None
    return _day_in_cst(local.date())


def _text(value):
    return " ".join(value.split()) if isinstance(value, str) else ""


def fetch_eu(source, cfg, download):
    """Read ongoing TRON cases that have their own public case-view page."""
    content = _download_listing(source, cfg, download, EU_HOST, EU_LIST_PATH)
    records = json.loads(content)
    if not isinstance(records, list):
        raise ValueError("Expected a TRON ongoing case list")
    items = []
    for row in records:
        # TRON renders hasDetailPage=false as plain text; a parent history link
        # is not the case URL and does not necessarily exist for a single case.
        if not isinstance(row, dict) or row.get("hasDetailPage") is not True:
            continue
        case_id = row.get("id")
        if type(case_id) is not int or not re.fullmatch(_ID, str(case_id)):
            continue
        number, name = _text(row.get("caseNumber")), _text(row.get("shortName"))
        published = _eu_day(row.get("initDate"))
        if not number or not name or published is None:
            continue
        countries = row.get("caseCountries")
        names = dict.fromkeys(
            _text(country.get("countryName"))
            for country in (countries if isinstance(countries, list) else [])
            if isinstance(country, dict)
        )
        summary_parts = (_text(row.get("caseType")), ", ".join(filter(None, names)))
        items.append({
            "id": f"eu-tron:{case_id}",
            "title": f"{name} (Case No. {number})",
            "url": f"https://{EU_HOST}{EU_CASE_PATH}?caseId={case_id}",
            "summary": " | ".join(filter(None, summary_parts)),
            "published": published,
            "published_precision": "day",
            "case_number": number,
        })
    return items


class _MofcomListing(HTMLParser):
    """Each annual list row is a div with an article anchor followed by its date."""

    def __init__(self):
        super().__init__()
        self.found = False
        self.rows = []
        self.depth = 0
        self.row_depth = 0
        self.in_title = False
        self.hidden = None

    def handle_starttag(self, tag, attrs):
        if self.hidden:
            return
        if tag in {"script", "style", "template"}:
            self.hidden = tag
            return
        if tag == "div":
            self.depth += 1
        elif tag == "br" and self.in_title:
            self.title.append(" ")
        elif tag == "a" and not self.row_depth and self.depth:
            attrs = dict(attrs)
            if "ediAssetsTextCon" in (attrs.get("class") or "").split():
                self.found = self.in_title = True
                self.row_depth = self.depth
                self.href = attrs.get("href")
                self.title, self.date = [], []

    def handle_endtag(self, tag):
        if self.hidden:
            if tag == self.hidden:
                self.hidden = None
            return
        if tag == "a":
            self.in_title = False
        elif tag == "div":
            if self.row_depth and self.row_depth == self.depth:
                self.rows.append((self.href, _text("".join(self.title)), _text("".join(self.date))))
                self.row_depth = 0
                self.in_title = False
            self.depth = max(0, self.depth - 1)

    def handle_data(self, text):
        if self.row_depth and not self.hidden:
            (self.title if self.in_title else self.date).append(text)


def _mofcom_items(content):
    parser = _MofcomListing()
    parser.feed(content.decode("utf-8-sig"))
    parser.close()
    if not parser.found:
        raise ValueError("MOFCOM annual announcement listing not found")
    items = []
    for href, title, day in parser.rows:
        if not href or not _IMPORT_REMEDY.search(title) or not _DAY.fullmatch(day):
            continue
        if href.startswith("/"):
            href = f"https://{MOFCOM_HOST}{href}"
        url = sanitize_mofcom_url(href)
        if not url:
            continue
        try:
            published = _day_in_cst(datetime.fromisoformat(day))
        except ValueError:
            continue
        article_id = url.rsplit("/art_", 1)[1][:-5]
        items.append({
            "id": f"mofcom-gg:{article_id}",
            "title": title,
            "url": url,
            "summary": "",
            "published": published,
            "published_precision": "day",
        })
    return items


def fetch_mofcom(source, cfg, download, *, now=None, on_failure=None):
    """Read annual announcement listings, including the prior year on Jan 1-7 CST."""
    url = source["url"]
    parts = _official_parts(url, MOFCOM_HOST)
    if not parts or "?" in url:
        raise ValueError("Unexpected MOFCOM announcements source URL")
    path = parts.path
    if path == MOFCOM_LIST_PATH:
        if now is None:
            now = datetime.now(_CST)
        elif now.utcoffset() is not None:
            now = now.astimezone(_CST)
        years = [now.year]
        if now.month == 1 and now.day <= 7:
            years.append(now.year - 1)
        paths = [f"{_MOFCOM_ROOT}{year}/index.html" for year in years]
        listings = [(path, {**source, "url": f"https://{MOFCOM_HOST}{path}"}) for path in paths]
    elif MOFCOM_ANNUAL_PATH.fullmatch(path):
        listings = [(path, source)]
    else:
        raise ValueError("Unexpected MOFCOM announcements source URL")

    items, failures = {}, []
    for path, listing_source in listings:
        try:
            content = _download_listing(listing_source, cfg, download, MOFCOM_HOST, path)
            notices = _mofcom_items(content)
        except (RequestException, OSError, ValueError, RuntimeError) as exc:
            failures.append(exc)
            continue
        for item in notices:
            items.setdefault(item["id"], item)
    if len(failures) == len(listings):
        raise failures[0]
    if on_failure is not None:
        for exc in failures:
            on_failure(exc)
    return list(items.values())
