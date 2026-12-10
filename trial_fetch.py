"""Read-only, pre-deduplication feed capture for the trial pipeline."""

import json
import re
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
from email.utils import parsedate_to_datetime
from html.parser import HTMLParser
from time import monotonic
from urllib.parse import urljoin, urlsplit

import sources
import trade_eu_documents
import trade_notices
import trade_uk


_PAIR_60S = ("每天60秒读懂世界", "每天60秒读懂世界(备用)")
_PRIMARY = {"OpenAI 官方博客", "Google DeepMind", "Hugging Face"}
_ANALYSIS = {"Simon Willison", "MIT Tech Review AI"}
_ROLES = {"primary", "reporting", "analysis", "lead"}
_MONTHS = "Jan Feb Mar Apr May Jun Jul Aug Sep Oct Nov Dec".lower().split()
_MONTH_DATE = re.compile(r"([A-Za-z]{3})\s+([0-9]{1,2}),\s+([0-9]{4})")
_DAY_DATE = re.compile(r"[0-9]{4}-[0-9]{2}-[0-9]{2}")
_NDRC_DAY_DATE = re.compile(r"[0-9]{4}/[0-9]{2}/[0-9]{2}")
_DEFAULT_FEED_BYTES = 2 * 1024 * 1024
_MAX_FEED_BYTES = 8 * 1024 * 1024
_MAX_READ_DEADLINE = 45.0
_EXCERPT_LIMIT = 360
_HTML_LISTINGS = {
    "yicai_news_html": ("www.yicai.com", re.compile(r"/news/[0-9]+\.html")),
    "pbc_news_html": ("www.pbc.gov.cn", re.compile(r"/goutongjiaoliu/113456/113469/[0-9]+/index\.html")),
    "mofcom_policy_html": ("wms.mofcom.gov.cn", re.compile(r"/zcfb/(?:wmzc|wmgl)/art/[0-9]{4}/art_[0-9a-f]{32}\.html")),
    "ndrc_notices_html": ("www.ndrc.gov.cn", re.compile(r"/xwdt/tzgg/[0-9]{6}/t[0-9]{8}_[0-9]+\.html")),
}
_GOV_LIST_CLASSES = {"mofcom_policy_html": "bjgList_01", "ndrc_notices_html": "u-list"}
_HTML_VOID = set("area base br col embed hr img input link meta param source track wbr".split())


def _aware_date(value):
    try:
        if isinstance(value, str):
            value = datetime.fromisoformat(value[:-1] + "+00:00" if value.endswith("Z") else value)
        if isinstance(value, datetime) and value.utcoffset() is not None:
            return value
    except (ValueError, OverflowError):
        pass
    return None


def _article_url(value):
    if not isinstance(value, str):
        return ""
    value = value.strip()
    if "\\" in value or any(c.isspace() or ord(c) < 32 or ord(c) == 127 for c in value):
        return ""
    try:
        parts = urlsplit(value)
        _ = parts.port  # Reject invalid ports along with malformed hosts.
        if (parts.scheme in {"http", "https"} and parts.hostname
                and parts.username is None and parts.password is None):
            return value
    except ValueError:
        pass
    return ""


def _rss_date(entry, date_format):
    for field in ("published", "updated"):
        raw = str(entry.get(field) or "").strip()
        try:
            if _DAY_DATE.fullmatch(raw):
                return datetime.fromisoformat(raw).replace(tzinfo=sources.CST), "day"
            if date_format == "unix_ms" and re.fullmatch(r"[0-9]{1,16}", raw):
                epoch = datetime(1970, 1, 1, tzinfo=timezone.utc)
                return (epoch + timedelta(milliseconds=int(raw))).astimezone(sources.CST), None
            if date_format == "month_name" and (match := _MONTH_DATE.fullmatch(raw)):
                month, day, year = match.groups()
                return datetime(int(year), _MONTHS.index(month.lower()) + 1, int(day),
                                tzinfo=sources.CST), "day"
        except (ValueError, OverflowError):
            continue
        try:
            parsed = sources._to_cst(entry.get(field + "_parsed"))
        except (TypeError, ValueError, OverflowError):
            continue
        if parsed is not None:
            return parsed, None
    return None, None


def _excerpt(entry, title):
    values = [entry.get("summary"), entry.get("description")]
    values.extend(part.get("value") for part in entry.get("content", [])
                  if isinstance(part, dict))
    cleaned = (sources._clean(text, _EXCERPT_LIMIT - 1)
               for text in values if isinstance(text, str))
    return max((text for text in cleaned if text.casefold() != title.casefold()),
               key=len, default="")


def _download_feed(source, cfg, *, official_host=None):
    url = source["url"]
    options = {}
    if official_host is not None:
        parts = urlsplit(_article_url(url))
        if parts.scheme != "https" or parts.hostname != official_host or parts.port not in (None, 443):
            raise ValueError("Unexpected official feed URL")
        options["allow_redirects"] = False
    timeout = cfg["fetch"]["timeout"]
    read_deadline = max(0.1, min(_MAX_READ_DEADLINE, float(source.get("read_deadline", timeout))))
    max_bytes = max(1, min(_MAX_FEED_BYTES, int(source.get("max_bytes", _DEFAULT_FEED_BYTES))))
    deadline = monotonic() + read_deadline
    content = bytearray()
    with sources.requests.get(url, timeout=min(timeout, read_deadline), stream=True,
                              headers={"User-Agent": sources.UA}, **options) as response:
        response.raise_for_status()
        if official_host is not None and response.status_code != 200:
            raise RuntimeError("Unexpected official feed status")
        for chunk in response.iter_content(chunk_size=8192):
            if monotonic() > deadline or len(content) + len(chunk) > max_bytes:
                raise RuntimeError("Trial feed download exceeded limits")
            content.extend(chunk)
        if monotonic() > deadline:
            raise RuntimeError("Trial feed download exceeded time limit")
        return bytes(content), _article_url(response.url)


def _fetch_trial_rss(source, cfg):
    content, base_url = _download_feed(source, cfg)
    feed = sources.feedparser.parse(content, response_headers={"content-location": base_url})
    if not feed.entries and (feed.bozo or not feed.version):
        raise RuntimeError("Invalid RSS/Atom feed")
    # The old mail adapter parsed without a response base. Match its ID from
    # the same bytes, while leaving the catalog's resolved URL and ID intact.
    legacy = sources.feedparser.parse(content).entries if source.get("legacy_rss_id") else ()
    items = []
    for index, entry in enumerate(feed.entries):
        title = sources._clean(entry.get("title"), 160)
        if not title:
            continue
        url = _article_url(entry.get("link"))
        published, precision = _rss_date(entry, source.get("pubdate_format"))
        item = {"id": sources._item_id(url, title), "title": title, "url": url,
                "summary": _excerpt(entry, title), "published": published}
        if index < len(legacy):
            old = legacy[index]
            old_title = sources._clean(old.get("title"), 160)
            if old_title == title:
                item["legacy_id"] = sources._item_id(old.get("link", ""), old_title)
        if precision:
            item["published_precision"] = precision
        items.append(item)
    return items


def _fetch_gov_policy_json(source, cfg):
    content, base_url = _download_feed(source, cfg)
    records = json.loads(content)
    if not isinstance(records, list):
        raise ValueError("Invalid government policy list")
    items = []
    for record in records:
        if not isinstance(record, dict) or not isinstance(record.get("TITLE"), str):
            continue
        title = sources._clean(record["TITLE"], 160)
        if not title:
            continue
        link = record.get("URL")
        try:
            url = _article_url(urljoin(base_url, link.strip())) if isinstance(link, str) and link.strip() else ""
        except ValueError:
            url = ""
        date = record.get("DOCRELPUBTIME")
        published = None
        if isinstance(date, str) and _DAY_DATE.fullmatch(date.strip()):
            try:
                published = datetime.fromisoformat(date.strip()).replace(tzinfo=sources.CST)
            except ValueError:
                pass
        items.append({"id": sources._item_id(url, title), "title": title, "url": url,
                      "summary": "", "published": published, "published_precision": "day"})
    return items


class _NewsListingParser(HTMLParser):
    """Extract only fields within the source's verified listing rows."""

    def __init__(self, kind):
        super().__init__()
        self.yicai = kind == "yicai_news_html"
        self.list_class = _GOV_LIST_CLASSES.get(kind)
        self.rows = []
        self._stack = []

    def handle_starttag(self, tag, attrs):
        _, parent, row, text, hidden = self._stack[-1] if self._stack else (None,) * 5
        hidden = hidden or tag in {"script", "style", "template"}
        part = field = None
        if not hidden:
            attrs = dict(attrs)
            classes = (attrs.get("class") or "").split()
            if self.yicai:
                if tag == "a" and "f-db" in classes:
                    part, row, text = "row", {"href": attrs.get("href")}, None
                elif row is not None and tag == "div" and "common" in classes:
                    part = "card_body"
                elif parent == "card_body" and tag in {"h2", "p"}:
                    field = "title" if tag == "h2" else "summary"
            elif self.list_class:
                if tag == "ul" and self.list_class in classes:
                    part, row, text = "list", None, None
                elif parent == "list" and tag == "li":
                    part, row, text = "row", {}, None
                elif parent == "row" and tag == "a":
                    field = "title"
                    row["href"] = attrs.get("href") if "title" not in row else None
                elif parent == "row" and tag == "span":
                    if "date" in row:
                        row["date"] = []  # Ambiguous date fields are not evidence of a date.
                    else:
                        field = "date"
            elif tag == "td":
                part, row, text = "row", {}, None
            elif parent == "row" and tag == "font" and "newslist_style" in classes:
                part = "title_font"
            elif parent == "title_font" and tag == "a" and attrs.get("istitle") == "true":
                if "title" not in row:
                    row["href"] = attrs.get("href")
                field = "title"
            elif parent == "row" and tag == "span" and "hui12" in classes:
                field = "date"
            if field is not None and field not in row:
                text = row[field] = []
            if tag == "br" and text is not None:
                text.append(" ")
        if tag not in _HTML_VOID:
            self._stack.append((tag, part, row, text, hidden))

    def handle_data(self, data):
        if self._stack:
            _, _, _, text, hidden = self._stack[-1]
            if not hidden and text is not None:
                text.append(data)

    def handle_endtag(self, tag):
        if tag in _HTML_VOID:
            return
        for i in range(len(self._stack) - 1, -1, -1):
            opened, part, row, _, _ = self._stack[i]
            if opened == tag:
                del self._stack[i:]
                if part == "row" and row.get("href"):
                    self.rows.append(row)
                return


def _listing_text(row, field, limit):
    text = " ".join("".join(row.get(field, ())).split())
    return text if len(text) <= limit else text[:limit - 1].rstrip() + "\N{HORIZONTAL ELLIPSIS}"


def _listing_article_url(base_url, href, host, article_path):
    if not href:
        return ""
    href = href.strip()
    if not href or "\\" in href or any(c.isspace() or ord(c) < 32 or ord(c) == 127 for c in href):
        return ""
    try:
        url = _article_url(urljoin(base_url, href))
    except ValueError:
        return ""
    parts = urlsplit(url)
    default_port = 443 if parts.scheme == "https" else 80
    if parts.hostname == host and parts.port in (None, default_port) and article_path.fullmatch(parts.path):
        return parts._replace(fragment="").geturl()
    return ""


def _fetch_news_listing(source, cfg):
    kind = source["type"]
    host, article_path = _HTML_LISTINGS[kind]
    content, base_url = _download_feed(source, cfg)
    parts = urlsplit(base_url)
    default_port = 443 if parts.scheme == "https" else 80
    if parts.hostname != host or parts.port not in (None, default_port):
        raise RuntimeError(f"Unexpected host or port for {kind} listing")
    if kind in _GOV_LIST_CLASSES and urlsplit(source["url"]).scheme == "https" and parts.scheme != "https":
        raise RuntimeError(f"Unexpected HTTPS downgrade for {kind} listing")
    parser = _NewsListingParser(kind)
    date_pattern = _NDRC_DAY_DATE if kind == "ndrc_notices_html" else _DAY_DATE
    parser.feed(content.decode("utf-8-sig"))
    parser.close()
    items = []
    for row in parser.rows:
        url = _listing_article_url(base_url, row["href"], host, article_path)
        title = _listing_text(row, "title", 160)
        if not url or not title:
            continue
        summary = _listing_text(row, "summary", _EXCERPT_LIMIT)
        item = {"id": sources._item_id(url, title), "title": title, "url": url,
                "summary": summary if summary != title else "", "published": None}
        # Yicai only supplies relative article times, so it has no date field.
        date = _listing_text(row, "date", 11)
        if date_pattern.fullmatch(date):
            try:
                item["published"] = datetime.fromisoformat(date.replace("/", "-")).replace(tzinfo=sources.CST)
                item["published_precision"] = "day"
            except ValueError:
                pass
        items.append(item)
    if not items:
        raise RuntimeError(f"No recognized article rows in {kind} listing")
    return items


def _first_seen(previous, now):
    previous = previous or {}
    observed = _aware_date(previous.get("observed_at"))
    observed = observed if observed is not None and observed <= now else None
    first_seen = {}
    for item in previous.get("items") or []:
        key = (item.get("source_key") or item.get("source"), item.get("id"))
        value = _aware_date(item.get("first_seen_at"))
        if value is None or value > (observed or now):
            value = observed
        if all(key) and value is not None and (key not in first_seen or value < first_seen[key]):
            first_seen[key] = value
    return first_seen


def _metadata(source, cohort, mirror_publishers):
    name = source["name"]
    publisher = source.get("publisher") or mirror_publishers.get(name) or name
    if source["type"] == "60s" and name == _PAIR_60S[1] and publisher == name:
        publisher = _PAIR_60S[0]
    return {"name": name, "cohort": cohort, "topic": source.get("topic") or source["section"],
            "publisher": publisher}


def _role(source):
    if source["type"] in {"60s", "gnews"}:
        return "lead"
    role = source.get("role")
    if role in _ROLES:
        return role
    if source["type"] == "gov_policy_json" or source["name"] in _PRIMARY:
        return "primary"
    if source["name"] in _ANALYSIS:
        return "analysis"
    return "reporting"


def _normalize(raw, source, metadata, now, first_seen):
    url = _article_url(raw.get("url"))
    link_kind = "missing"
    if url:
        host = urlsplit(url).hostname.rstrip(".")
        link_kind = ("aggregator" if source["type"] in {"60s", "gnews"}
                     or host == "news.google.com" else "original")
    name = metadata["name"]
    display_source = raw.get("source") or name
    role = _role(source)
    published = _aware_date(raw.get("published"))
    if published is not None and published > now:
        published = None
    seen = first_seen.get((name, raw["id"]), now)
    weight = int(raw.get("weight", source.get("weight", 1)))
    item = {"id": raw["id"], "title": raw["title"], "url": url,
            "summary": raw.get("summary") or "", "source_key": name,
            "source": display_source, "section": source["section"], "weight": weight,
            "event_weight": min(weight, 2) if role == "lead" else weight,
            "cohort": metadata["cohort"], "topic": metadata["topic"], "role": role,
            "publisher": (display_source if source["type"] == "gnews" and not source.get("publisher")
                          else metadata["publisher"]), "link_kind": link_kind,
            "published": published.isoformat() if published is not None else None,
            "first_seen_at": seen.isoformat()}
    if published is not None and raw.get("published_precision") == "day":
        item["published_precision"] = "day"
    if isinstance(raw.get("legacy_id"), str):
        item["legacy_id"] = raw["legacy_id"]
    if isinstance(raw.get("case_number"), str):
        item["case_number"] = raw["case_number"]
    if raw.get("_tip"):
        item["_tip"] = raw["_tip"]
    return item, published or seen


def _fallback_pair(feeds, names):
    if not isinstance(names, (list, tuple)) or len(names) != 2 or names[0] == names[1]:
        return None
    matched = [i for i, (s, _) in enumerate(feeds) if s["type"] == "60s" and s["name"] in names]
    if len(matched) == 2:
        first, second = matched
        a, b = feeds[first][0], feeds[second][0]
        if a["name"] != b["name"] and a["section"] == b["section"]:
            return first, second
    return None


def _diagnostics(metadata, status, items=(), fresh=0):
    originals = [item for item in items if item["link_kind"] == "original"]
    return {**metadata, "status": status, "count": len(items), "fresh": fresh,
            "originals": len(originals), "evidence": sum(bool(item["summary"]) for item in originals),
            "undated": sum(item["published"] is None for item in items)}


def _failure_kind(exc):
    errors = sources.requests.exceptions
    if isinstance(exc, (errors.Timeout, TimeoutError)):
        return "timeout"
    if isinstance(exc, errors.HTTPError):
        if exc.response is not None and exc.response.status_code == 429:
            return "rate_limited"
        return "http"
    if isinstance(exc, errors.RequestException):
        return "network"
    if isinstance(exc, (ValueError, RuntimeError, TypeError)):
        return "parse"
    return "other"


def _retry_after(value, now):
    """Convert a Retry-After header into an aware time; invalid values wait six hours."""
    value = value.strip() if isinstance(value, str) else ""
    fallback = timedelta(hours=6)
    ceiling = datetime.max.replace(tzinfo=now.tzinfo)
    if re.fullmatch(r"[0-9]+", value):
        digits = value.lstrip("0") or "0"
        if len(digits) > 12:
            return ceiling
        return min(timedelta(seconds=int(digits)), ceiling - now) + now
    if value:
        try:
            date = parsedate_to_datetime(value)
            if date.tzinfo is None:
                date = date.replace(tzinfo=timezone.utc)
            return max(now, date.astimezone(now.tzinfo))
        except (ValueError, TypeError, OverflowError):
            pass
    return now + min(fallback, ceiling - now)


def capture(cfg, now, previous=None, *, detailed=False, respect_60s_retry=False, retry_until=None):
    """Return a JSON-ready v1 snapshot, without writes, deduplication or item caps.

    ``trial.fetch`` overrides timeout, retries and window; request timeout is
    capped at 10 seconds and retries at one. ``trial.fallback_60s`` can name a
    replacement pair; the first enabled member in config order is primary.
    Trial RSS, government policy JSON and HTML listings accept per-source
    ``max_bytes`` and ``read_deadline`` (seconds), capped at 8 MiB and 45 seconds respectively.
    A naive ``now`` means CST. Freshness uses publication or first observation.
    Evidence counts items with both an original link and a feed excerpt.
    ``detailed`` adds elapsed time and a fixed error category to source diagnostics.
    The website can opt in to pausing the default 60s mirror pair on HTTP 429.
    """
    if not isinstance(now, datetime):
        raise TypeError("now must be a datetime")
    if now.utcoffset() is None:
        now = now.replace(tzinfo=sources.CST)
    trial = cfg.get("trial") or {}
    override = trial.get("fetch") or {}
    fetch = {**(cfg.get("fetch") or {}), **override,
             "timeout": max(0.1, min(10.0, float(override.get("timeout", 6)))),
             "retries": max(0, min(1, int(override.get("retries", 0))))}
    fetch_cfg = {**cfg, "fetch": fetch}
    cutoff = now - timedelta(hours=max(0, float(fetch.get("window_hours", 24))))
    first_seen = _first_seen(previous, now)
    feeds = [(source, cohort) for cohort, group in (("baseline", cfg.get("sources") or []),
                                                    ("extra", trial.get("sources_extra") or []))
             for source in group if source.get("enabled", True)]
    pair = _fallback_pair(feeds, trial.get("fallback_60s", _PAIR_60S))
    primary, mirror = pair if pair is not None else (None, None)
    pause_pair = respect_60s_retry and pair is not None and {
        feeds[index][0]["name"] for index in pair} == set(_PAIR_60S)
    capture_started = monotonic() if pause_pair else None
    mirror_publishers = {}
    if pair is not None:
        a, b = feeds[primary][0], feeds[mirror][0]
        mirror_publishers[b["name"]] = a.get("publisher") or a["name"]

    def run(index, skip=None):
        source, cohort = feeds[index]
        metadata = _metadata(source, cohort, mirror_publishers)
        started = monotonic()

        def result(status, items=(), fresh=0, error=None):
            info = _diagnostics(metadata, status, items, fresh)
            if detailed:
                info.update(elapsed_ms=None if skip else round((monotonic() - started) * 1000),
                            error_kind=error)
            return items, info

        if skip:
            return result(skip)
        error = None
        for _ in range(1 + fetch["retries"]):
            try:
                kind = source["type"]
                detail_errors = []

                def note_failure(exc):
                    detail_errors.append(_failure_kind(exc))

                if kind == "gov_policy_json":
                    raw = _fetch_gov_policy_json(source, fetch_cfg)
                elif cohort == "extra" and kind == "uk_trade_files":
                    raw = trade_uk.fetch(source, fetch_cfg, now, _download_feed, on_failure=note_failure)
                elif cohort == "extra" and kind == "eu_trade_cases":
                    raw = trade_notices.fetch_eu(source, fetch_cfg, _download_feed)
                elif cohort == "extra" and kind == "eu_trade_documents":
                    raw = trade_eu_documents.fetch(source, fetch_cfg, now, _download_feed,
                                                   on_failure=note_failure,
                                                   revisit_ids=source.get("revisit_ids", ()))
                elif cohort == "extra" and kind == "mofcom_trade_notices":
                    raw = trade_notices.fetch_mofcom(source, fetch_cfg, _download_feed,
                                                    now=now, on_failure=note_failure)
                elif cohort == "extra" and kind in _HTML_LISTINGS:
                    raw = _fetch_news_listing(source, fetch_cfg)
                elif kind == "rss" and (cohort == "extra" or any(
                        key in source for key in ("pubdate_format", "max_bytes", "read_deadline"))):
                    raw = _fetch_trial_rss(source, fetch_cfg)
                else:
                    raw = sources.FETCHERS[kind](source, fetch_cfg)
                rows = [_normalize(item, source, metadata, now, first_seen) for item in raw]
                items = [item for item, _ in rows]
                status = "partial" if detail_errors else ("ok" if items else "empty")
                return result(status, items, sum(at >= cutoff for _, at in rows),
                              detail_errors[0] if detail_errors else None)
            except Exception as exc:
                # Never expose exception text: it may contain private URLs or bodies.
                if detailed or pause_pair:
                    error = _failure_kind(exc)
                    if pause_pair and index in pair and error == "rate_limited":
                        received = now + timedelta(seconds=monotonic() - capture_started)
                        deadline = _retry_after(exc.response.headers.get("Retry-After"), received)
                        outcome = result("failed", error=error)
                        outcome[1]["retry_until"] = deadline.isoformat()
                        return outcome
        return result("failed", error=error)

    def run_group(index):
        if index != primary:
            return [(index, run(index))]
        if pause_pair and retry_until is not None and retry_until > now:
            return [(index, run(index, "cooldown")), (mirror, run(mirror, "cooldown"))]
        result = run(index)
        skip = ("cooldown" if "retry_until" in result[1] else
                "standby" if result[1]["status"] == "ok" else None)
        return [(index, result), (mirror, run(mirror, skip))]

    items, diagnostics = [], []
    if feeds:
        with ThreadPoolExecutor(max_workers=min(8, len(feeds))) as pool:
            groups = pool.map(run_group, (i for i in range(len(feeds)) if i != mirror))
            results = dict(result for group in groups for result in group)
        for i in range(len(feeds)):
            feed_items, diagnostic = results[i]
            items.extend(feed_items)
            diagnostics.append(diagnostic)
    return {"version": 1, "observed_at": now.isoformat(), "items": items, "sources": diagnostics}
