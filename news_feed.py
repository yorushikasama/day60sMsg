"""Shared public news catalog. No mail configuration or send state is loaded."""

import argparse
import base64
from collections import Counter
from contextlib import closing
from datetime import date, datetime, timedelta
import hashlib
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import os
from pathlib import Path
import re
import sqlite3
from tempfile import NamedTemporaryFile
from urllib.parse import parse_qs, urlsplit, urlunsplit

import yaml

import sources
import trade_eu_documents
import trade_notices
import trade_uk
import trial_fetch

try:
    import news_events
except ImportError:  # The event index is optional for the mail-adjacent tooling.
    news_events = None


ROOT = Path(__file__).resolve().parent
PAGE_SIZE = 30
STATUSES = {"ok", "empty", "partial", "failed", "standby", "cooldown"}
ERROR_KINDS = {"timeout", "http", "rate_limited", "network", "parse", "limit", "other"}
# Same-day headline pairs stay in the index but are not served to the public site.
PUBLIC_EVENT_KINDS = ("case", "remedy")
RECENT_RUN_LIMIT = 5
ASSETS = {"/": ("index.html", "text/html; charset=utf-8"),
          "/index.html": ("index.html", "text/html; charset=utf-8"),
          "/styles.css": ("styles.css", "text/css; charset=utf-8"),
          "/app.js": ("app.js", "text/javascript; charset=utf-8")}
SNAPSHOT_DIR = re.compile(r"\d{8}-\d{6}-\d{6}")
DAY = re.compile(r"\d{4}-\d{2}-\d{2}")
DIGEST_COVERAGE = timedelta(days=7)
DIGEST_TIP_AGE = timedelta(hours=24)
ITEM_ADDITIONS = ("case_number", "legacy_id", "digest_excerpt")
BACKUP_NAME = re.compile(r"catalog-\d{8}-\d{6}\.sqlite3")
SCHEMA = """
CREATE TABLE IF NOT EXISTS source_runs (
    key TEXT PRIMARY KEY, status TEXT NOT NULL, observed_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS source_cooldowns (
    key TEXT PRIMARY KEY, retry_until TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS source_run_history (
    key TEXT NOT NULL,
    observed_at TEXT NOT NULL,
    status TEXT NOT NULL,
    count INTEGER,
    new_count INTEGER NOT NULL,
    error_kind TEXT,
    elapsed_ms INTEGER,
    PRIMARY KEY (key, observed_at)
) WITHOUT ROWID;
CREATE TABLE IF NOT EXISTS items (
    seq INTEGER PRIMARY KEY,
    id TEXT NOT NULL UNIQUE,
    title TEXT NOT NULL,
    source_key TEXT NOT NULL,
    source TEXT NOT NULL,
    published TEXT,
    date_precision TEXT NOT NULL,
    first_seen TEXT NOT NULL,
    last_seen TEXT NOT NULL,
    sort_at TEXT NOT NULL,
    display_day TEXT NOT NULL,
    url TEXT,
    link_kind TEXT NOT NULL,
    case_number TEXT,
    legacy_id TEXT,
    digest_excerpt TEXT
);
CREATE TABLE IF NOT EXISTS digest_state (
    singleton INTEGER PRIMARY KEY CHECK (singleton = 1),
    cutoff TEXT NOT NULL,
    tip TEXT,
    tip_at TEXT,
    tip_source TEXT
);
CREATE INDEX IF NOT EXISTS items_order ON items(sort_at DESC, seq DESC);
CREATE INDEX IF NOT EXISTS items_source ON items(source_key);
CREATE INDEX IF NOT EXISTS items_collected ON items(first_seen DESC, seq DESC);
"""


def load_registry(path):
    data = yaml.safe_load(Path(path).read_text(encoding="utf-8"))
    registry = {}
    for name, kind, url, section, topic, hosts in data["sources"]:
        parts = urlsplit(url)
        if name in registry or parts.scheme != "https" or not parts.hostname or parts.username is not None:
            raise ValueError("Invalid public source registry")
        extras = data.get("options", {}).get(name, {})
        authority = extras.get("case_authority")
        if authority is not None and (not isinstance(authority, str) or
                                      not re.fullmatch(r"[a-z][a-z0-9-]{1,39}", authority)):
            raise ValueError("Invalid case authority")
        registry[name] = {"name": name, "type": kind, "url": url, "section": section,
                          "topic": topic, "hosts": frozenset(hosts),
                          **{key: extras[key] for key in ("query", "max_bytes", "read_deadline", "case_authority",
                                                         "archive_case_ids", "legacy_rss_id") if key in extras}}
    return registry


def capture_config(registry, *, revisit_ids=()):
    # Extra RSS sources use the bounded downloader and preserve date-only precision.
    feeds = [{k: v for k, v in source.items() if k != "hosts"} for source in registry.values()]
    for source in feeds:
        if source["type"] == "eu_trade_documents":
            source["revisit_ids"] = revisit_ids
    return {"trial": {"fetch": {"timeout": 8, "retries": 0}, "sources_extra": feeds}}


def website_retry_until(conn):
    row = conn.execute("SELECT retry_until FROM source_cooldowns WHERE key='60s'").fetchone()
    return datetime.fromisoformat(row[0]) if row else None


def record_website_retry(conn, snapshot):
    # Only live collection calls this; historical snapshots cannot schedule a pause.
    for row in snapshot["sources"]:
        if row["name"] not in trial_fetch._PAIR_60S or row.get("error_kind") != "rate_limited":
            continue
        if deadline := timestamp(row.get("retry_until")):
            conn.execute("""INSERT INTO source_cooldowns VALUES ('60s', ?)
                ON CONFLICT(key) DO UPDATE SET retry_until=max(source_cooldowns.retry_until, excluded.retry_until)""",
                (deadline,))


def recent_eu_case_ids(conn, registry, now):
    keys = [key for key, source in registry.items() if source["type"] == "eu_trade_cases"]
    if not keys:
        return ()
    params = ",".join("?" for _ in keys)
    rows = conn.execute(f"""SELECT url FROM items
        WHERE source_key IN ({params}) AND last_seen >= ? AND last_seen <= ?
              AND link_kind='original'""",
        [*keys, timestamp((now - timedelta(days=30)).isoformat()), timestamp(now.isoformat())])
    return tuple(sorted({case_id for (url,) in rows if (case_id := trade_notices.eu_case_id(url)) is not None}))


def writer(path):
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(path, timeout=10)
    try:
        conn.execute("PRAGMA journal_mode=WAL")
        conn.executescript(SCHEMA)
        if set(ITEM_ADDITIONS) - _item_columns(conn):
            with conn:
                conn.execute("BEGIN IMMEDIATE")
                columns = _item_columns(conn)
                for column in ITEM_ADDITIONS:
                    if column not in columns:
                        conn.execute(f"ALTER TABLE items ADD COLUMN {column} TEXT")
        return conn
    except BaseException:
        conn.close()
        raise


def _item_columns(conn):
    return {row[1] for row in conn.execute("PRAGMA table_info(items)")}


def reader(path):
    conn = sqlite3.connect(Path(path).resolve().as_uri() + "?mode=ro", uri=True, timeout=5)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA query_only=ON")
    conn.create_function("casefold", 1, str.casefold, deterministic=True)
    return conn


def timestamp(value):
    if not isinstance(value, str):
        return None
    try:
        parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
        return parsed.astimezone(sources.CST).isoformat(timespec="microseconds") if parsed.tzinfo else None
    except (ValueError, OverflowError):
        return None


def text(value, limit):
    return sources._clean(value, limit) if isinstance(value, str) else ""


def public_link(value, source):
    value = trial_fetch._article_url(value)
    if not value or len(value) > 4096:
        return None
    parts = urlsplit(value)
    if parts.hostname not in source["hosts"] or parts.port not in (None, 443 if parts.scheme == "https" else 80):
        return None
    if source["type"] == "uk_trade_files":
        return trade_uk.submission_url(value)
    if source["type"] == "eu_trade_cases":
        return trade_notices.sanitize_eu_url(value) or None
    if source["type"] == "eu_trade_documents":
        return trade_eu_documents.sanitize_document_url(value)
    if source["type"] == "mofcom_trade_notices":
        return trade_notices.sanitize_mofcom_url(value) or None
    if source["type"] == "gnews" and not parts.path.startswith(("/rss/articles/", "/articles/", "/read/")):
        return None
    # No query strings, fragments, account URLs, or URL credentials are exported.
    if not parts.path or parts.path == "/" or parts.path.lower().startswith(("/login", "/account", "/oauth", "/redirect")):
        return None
    return urlunsplit((parts.scheme, parts.hostname, parts.path, "", ""))


def metric(value):
    return value if type(value) is int and 0 <= value <= (1 << 63) - 1 else None


def ingest(conn, registry, snapshot, *, record_history=True):
    observed = timestamp(snapshot.get("observed_at"))
    if snapshot.get("version") != 1 or not observed:
        raise ValueError("Invalid capture snapshot")
    report = dict(new=0, repeated=0, skipped=0, without_link=0)
    diagnostics = {row["name"]: row for row in snapshot.get("sources", [])
                   if row.get("name") in registry and row.get("status") in STATUSES}
    additions = Counter()
    for row in snapshot.get("items", []):
        key = row.get("source_key")
        title = text(row.get("title"), 220)
        upstream_id = row.get("id")
        if key not in registry or not title or not isinstance(upstream_id, str) or not upstream_id:
            report["skipped"] += 1
            continue
        source = registry[key]
        url = public_link(row.get("url"), source)
        kind = ("aggregator" if source["type"] in {"60s", "gnews"} else "original") if url else "missing"
        publisher = text(row.get("source"), 100) if source["type"] == "gnews" else key
        # Query strings are not public, but may distinguish entries on an upstream site.
        stable_id = hashlib.sha256(f"{key}\0{upstream_id}".encode()).hexdigest()
        seen = min(timestamp(row.get("first_seen_at")) or observed, observed)
        published = timestamp(row.get("published"))
        if published and published > observed:
            published = None
        precision = ("day" if row.get("published_precision") == "day" else "time") if published else "unknown"
        formal_number = (news_events.normalize_case_number(row.get("case_number"))
                         if news_events and source.get("case_authority") and kind == "original" else None)
        legacy_id = row.get("legacy_id") or (None if source.get("legacy_rss_id") else upstream_id)
        if not isinstance(legacy_id, str) or not re.fullmatch(r"[A-Za-z0-9._:/-]{1,160}", legacy_id):
            legacy_id = None
        excerpt = text(row.get("summary"), 360) or None
        order = published or seen
        created = conn.execute("""INSERT OR IGNORE INTO items
            (id,title,source_key,source,published,date_precision,first_seen,last_seen,sort_at,display_day,
             url,link_kind,case_number,legacy_id,digest_excerpt)
            VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
            (stable_id, title, key, publisher or key, published, precision, seen, observed, order,
             order[:10], url, kind, formal_number, legacy_id, excerpt)).rowcount
        if created:
            report["new"] += 1
            additions[key] += 1
        else:
            report["repeated"] += 1
            old = conn.execute("""SELECT title,source,published,date_precision,first_seen,last_seen,url
                FROM items WHERE id=?""", (stable_id,)).fetchone()
            old_title, old_source, old_date, old_precision, old_seen, old_last, old_url = old
            current = observed >= old_last
            seen = min(old_seen, seen)
            if not published or (old_date and (not current or (precision == "day" and old_precision == "time"))):
                published, precision = old_date, old_precision
            saved_url = public_link(old_url, source)
            if not url or (saved_url and not current):
                url = saved_url
            kind = ("aggregator" if source["type"] in {"60s", "gnews"} else "original") if url else "missing"
            order = published or seen
            conn.execute("""UPDATE items SET title=?,source=?,published=?,date_precision=?,first_seen=?,
                last_seen=?,sort_at=?,display_day=?,url=?,link_kind=?,
                case_number=COALESCE(?, case_number),
                legacy_id=CASE WHEN ? THEN COALESCE(?, legacy_id) ELSE COALESCE(legacy_id, ?) END,
                digest_excerpt=CASE WHEN ? THEN COALESCE(?, digest_excerpt) ELSE COALESCE(digest_excerpt, ?) END
                WHERE id=?""",
                (title if current else old_title, (publisher or key) if current else old_source,
                 published, precision, seen, max(old_last, observed), order, order[:10], url, kind,
                 formal_number if current else None, current, legacy_id, legacy_id,
                 current, excerpt, excerpt, stable_id))
        if not url:
            report["without_link"] += 1
    for key, row in diagnostics.items():
        status = row["status"]
        conn.execute("""INSERT INTO source_runs VALUES (?, ?, ?)
            ON CONFLICT(key) DO UPDATE SET status=excluded.status, observed_at=excluded.observed_at
            WHERE excluded.observed_at > source_runs.observed_at""", (key, status, observed))
        if record_history:
            error = row.get("error_kind")
            conn.execute("""INSERT OR IGNORE INTO source_run_history
                (key,observed_at,status,count,new_count,error_kind,elapsed_ms) VALUES (?,?,?,?,?,?,?)""",
                (key, observed, status, metric(row.get("count")), additions[key],
                 error if status in {"failed", "partial"} and isinstance(error, str) and error in ERROR_KINDS else None,
                 metric(row.get("elapsed_ms"))))
    return report


def backfill(conn, registry, directory):
    totals = dict(snapshots=0, new=0, repeated=0, skipped=0, without_link=0, invalid=0)
    for child in sorted(Path(directory).iterdir()):
        path = child / "snapshot.json"
        if not SNAPSHOT_DIR.fullmatch(child.name) or not path.is_file():
            continue
        try:
            snapshot = json.loads(path.read_text(encoding="utf-8"))
            with conn:
                result = ingest(conn, registry, snapshot, record_history=False)
        except (ValueError, TypeError, AttributeError):
            totals["invalid"] += 1
            continue
        totals["snapshots"] += 1
        for key, count in result.items():
            totals[key] += count
    return totals


def encode_cursor(order, seq, ceiling, scope):
    payload = json.dumps([order, seq, ceiling, scope], separators=(",", ":")).encode()
    return base64.urlsafe_b64encode(payload).decode().rstrip("=")


def decode_cursor(value, scope):
    try:
        order, seq, ceiling, tag = json.loads(base64.b64decode(value + "=" * (-len(value) % 4), altchars=b"-_", validate=True))
        if (timestamp(order) != order or type(seq) is not int or type(ceiling) is not int
                or not 0 < seq <= ceiling <= (1 << 63) - 1 or not order or tag != scope):
            raise ValueError
        return order, seq, ceiling
    except (ValueError, TypeError, UnicodeError) as exc:
        raise ValueError("Invalid page cursor") from exc


def list_items(conn, registry, filters, limit=PAGE_SIZE):
    q, source, topic, start, end = (filters.get(key, "").strip() for key in ("q", "source", "topic", "start", "end"))
    for value in (start, end):
        if value and (not DAY.fullmatch(value) or date.fromisoformat(value).isoformat() != value):
            raise ValueError("Invalid calendar date")
    if start and end and start > end:
        raise ValueError("Invalid date range")
    sort = filters.get("sort", "published").strip() or "published"
    since = filters.get("since", "").strip()
    cutoff = timestamp(since)
    if sort not in {"published", "collected"} or (since and cutoff is None):
        raise ValueError("Invalid collection view")
    # Calendar filters follow the selected sort. Without a publication date,
    # the publication view still uses the first observation as before.
    order_column = "first_seen" if sort == "collected" else "sort_at"
    day_column = "substr(first_seen,1,10)" if sort == "collected" else "display_day"
    scope = hashlib.sha256(json.dumps([q, source, topic, start, end, sort, cutoff]).encode()).hexdigest()[:16]
    cursor = decode_cursor(filters["cursor"], scope) if filters.get("cursor") else None
    keys = [key for key, entry in registry.items() if (not source or key == source) and (not topic or topic == entry["topic"])]
    if not keys:
        return {"items": [], "total": 0, "next_cursor": None}
    ceiling = cursor[2] if cursor else conn.execute("SELECT coalesce(max(seq), 0) FROM items").fetchone()[0]
    where = [f"source_key IN ({','.join('?' for _ in keys)})", "seq <= ?"]
    args = [*keys, ceiling]
    if q:
        where.append("(instr(casefold(title), ?) > 0 OR instr(casefold(source), ?) > 0 "
                     "OR instr(lower(case_number), ?) > 0)")
        args.extend((q.casefold(),) * 3)
    if start:
        where.append(f"{day_column} >= ?")
        args.append(start)
    if end:
        where.append(f"{day_column} <= ?")
        args.append(end)
    if cutoff:
        where.append("first_seen > ?")
        args.append(cutoff)
    clause = " AND ".join(where)
    total = conn.execute(f"SELECT count(*) FROM items WHERE {clause}", args).fetchone()[0]
    if cursor:
        clause += f" AND ({order_column}, seq) < (?, ?)"
        args.extend(cursor[:2])
    rows = conn.execute(f"""SELECT seq,{order_column} AS page_order,id,title,source_key,source,published,
        date_precision,first_seen,url,link_kind,case_number FROM items WHERE {clause}
        ORDER BY {order_column} DESC,seq DESC LIMIT ?""", [*args, limit + 1]).fetchall()
    items = [{key: row[key] for key in row.keys() if key not in {"seq", "page_order", "case_number"}}
             for row in rows[:limit]]
    for item, row in zip(items, rows):
        entry = registry[item["source_key"]]
        item["topic"] = entry["topic"]
        item["summary"] = ""
        item["url"] = public_link(item["url"], entry)
        if not item["url"]:
            item["link_kind"] = "missing"
        if news_events and entry.get("case_authority") and item["link_kind"] == "original":
            if number := news_events.normalize_case_number(row["case_number"]):
                item["case_number"] = number
    tail = rows[limit - 1] if len(rows) > limit else None
    return {"items": items, "total": total,
            "next_cursor": encode_cursor(tail["page_order"], tail["seq"], ceiling, scope) if tail else None}


def source_health(conn, key, latest):
    fields = "observed_at,status,count,new_count,error_kind,elapsed_ms"
    recent = [dict(row) for row in conn.execute(f"""SELECT {fields} FROM source_run_history
        WHERE key=? ORDER BY observed_at DESC LIMIT ?""", (key, RECENT_RUN_LIMIT))]
    success, added = conn.execute("""SELECT
        max(CASE WHEN status IN ('ok','empty') THEN observed_at END),
        max(CASE WHEN new_count > 0 THEN observed_at END)
        FROM source_run_history WHERE key=?""", (key,)).fetchone()
    if latest and latest["status"] in {"ok", "empty"}:
        success = max(success or "", latest["observed_at"])
    # Partial runs break a streak of total failures but do not advance last_success_at.
    # Standby does not count as an attempt.
    failures = None
    if recent:
        failures = conn.execute("""SELECT count(*) FROM source_run_history
            WHERE key=? AND status='failed' AND observed_at > coalesce( (
                SELECT max(observed_at) FROM source_run_history
                WHERE key=? AND status IN ('ok','empty','partial')), '')""", (key, key)).fetchone()[0]
    return {"last_success_at": success, "last_new_at": added,
            "consecutive_failures": failures, "recent_runs": recent}


def catalog(conn, registry):
    observed = {row["key"]: row for row in conn.execute("SELECT * FROM source_runs")}
    counts = {row[0]: row[1:] for row in conn.execute(
        "SELECT source_key,count(*),min(first_seen) FROM items GROUP BY source_key")}
    rows, topics, starts = [], {}, []
    for key, entry in registry.items():
        run = observed.get(key)
        count, start = counts.get(key, (0, None))
        if start:
            starts.append(start)
        topic = entry["topic"]
        topics[topic] = topics.get(topic, 0) + count
        rows.append({"key": key, "name": key, "topic": topic, "count": count,
                     "status": run["status"] if run else "unobserved", "observed_at": run["observed_at"] if run else None,
                     **source_health(conn, key, run)})
    return {"sources": rows, "topics": [{"name": k, "count": v} for k, v in sorted(topics.items()) if v],
            "total": sum(topics.values()), "coverage_start": min(starts, default=None),
            "updated_at": max((row["observed_at"] for row in rows if row["observed_at"]), default=None)}


def event_response(conn, registry, filters):
    """Serve the optional event index. Unknown ids return None (a 404)."""
    if news_events is None:
        raise ValueError("Event index unavailable")
    allowed = {"id", "cursor", "kind"}
    if any(key not in allowed for key in filters):
        raise ValueError("Invalid query parameters")
    event_id = filters.get("id", "").strip()
    kind = filters.get("kind", "").strip()
    if kind and kind not in PUBLIC_EVENT_KINDS:
        raise ValueError("Invalid query parameters")
    if not news_events.index_is_current(conn, registry):
        return None if event_id else {"events": [], "total": 0, "next_cursor": None}
    if event_id:
        event = news_events.get_event(conn, event_id)
        if event is None or event["kind"] not in PUBLIC_EVENT_KINDS:
            return None
        items = []
        for row in event.pop("items"):
            source = registry.get(row["source_key"])
            if source is None:
                continue
            row["url"] = public_link(row["url"], source)
            if not row["url"]:
                row["link_kind"] = "missing"
            row["stage"] = news_events.stage_of(row["title"])
            items.append(row)
        event["items"] = items
        return event
    existing = conn.execute("SELECT count(*) FROM events").fetchone()[0]
    if not existing:
        return {"events": [], "total": 0, "next_cursor": None}
    return news_events.list_events(conn, cursor=filters.get("cursor", "").strip(),
                                   kinds=(kind,) if kind else PUBLIC_EVENT_KINDS)


def parse_filters(query):
    values = parse_qs(query, max_num_fields=8, keep_blank_values=True, errors="strict")
    allowed = {"q": 160, "source": 120, "topic": 120, "start": 10, "end": 10,
               "cursor": 256, "sort": 9, "since": 40, "id": 64, "kind": 12}
    if any(key not in allowed or len(row) != 1 or len(row[0]) > allowed[key] for key, row in values.items()):
        raise ValueError("Invalid query parameters")
    return {key: row[0] for key, row in values.items()}


def handler_for(db, registry, web):
    class NewsHandler(BaseHTTPRequestHandler):
        def send_payload(self, code, payload, content_type):
            self.send_response(code)
            self.send_header("Content-Type", content_type)
            self.send_header("Content-Length", str(len(payload)))
            self.send_header("Cache-Control", "no-store")
            self.send_header("X-Content-Type-Options", "nosniff")
            self.end_headers()
            if self.command != "HEAD":
                self.wfile.write(payload)

        def send_json(self, code, data):
            payload = json.dumps(data, ensure_ascii=False, separators=(",", ":")).encode()
            self.send_payload(code, payload, "application/json; charset=utf-8")

        def do_GET(self):
            try:
                request = urlsplit(self.path)
                if request.path in {"/api/items", "/api/sources", "/api/events"}:
                    filters = parse_filters(request.query)
                    with closing(reader(db)) as conn:
                        conn.execute("BEGIN")
                        if request.path == "/api/sources" and filters:
                            raise ValueError("Invalid query parameters")
                        if request.path == "/api/events":
                            result = event_response(conn, registry, filters)
                        else:
                            result = list_items(conn, registry, filters) if request.path == "/api/items" else catalog(conn, registry)
                    if result is None:
                        self.send_json(404, {"error": "Not found"})
                    else:
                        self.send_json(200, result)
                elif request.path in ASSETS:
                    filename, content_type = ASSETS[request.path]
                    self.send_payload(200, (web / filename).read_bytes(), content_type)
                else:
                    self.send_json(404, {"error": "Not found"})
            except (ValueError, UnicodeError):
                self.send_json(400, {"error": "Invalid query"})
            except (OSError, sqlite3.Error):
                self.send_json(503, {"error": "Catalog unavailable"})

        do_HEAD = do_GET

        def log_request(self, code="-", size="-"):
            # Don't log readers' search terms or raw request data.
            pass

    return NewsHandler


def refresh_events(db, registry, result):
    # The catalog is already committed. A failed rebuild leaves the previous index intact.
    if news_events is None:
        return
    try:
        with closing(writer(db)) as conn:
            result["events"] = news_events.rebuild(conn, registry, public_link=public_link)
    except sqlite3.Error as exc:
        result["events"] = {"error": exc.__class__.__name__}


def record_digest_capture(conn, registry, snapshot):
    """Advance the export cutoff only for a live round with usable source results."""
    observed = timestamp(snapshot["observed_at"])
    usable = {row["name"] for row in snapshot["sources"]
              if row.get("name") in registry and row.get("status") in {"ok", "empty", "partial"}}
    if not usable:
        return False
    pair = set(trial_fetch._PAIR_60S)
    tip, tip_source = None, None
    for row in snapshot["items"]:
        key = row.get("source_key")
        if key in usable & pair and registry[key]["type"] == "60s" and (value := text(row.get("_tip"), 120)):
            tip, tip_source = value, key
            break
    conn.execute("""INSERT INTO digest_state VALUES (1, ?, ?, ?, ?)
        ON CONFLICT(singleton) DO UPDATE SET cutoff=excluded.cutoff,
        tip=coalesce(excluded.tip, digest_state.tip), tip_at=coalesce(excluded.tip_at, digest_state.tip_at),
        tip_source=coalesce(excluded.tip_source, digest_state.tip_source)
        WHERE excluded.cutoff >= digest_state.cutoff""", (observed, tip, observed if tip else None, tip_source))
    return True


def export_digest(db, registry, dest):
    """Publish a replaceable local mail projection, never an HTTP resource."""
    dest = Path(dest)
    db_path = Path(db).resolve()
    target = dest.resolve()
    if (target in {db_path, *[db_path.with_name(db_path.name + suffix) for suffix in ("-wal", "-shm", "-journal")]}
            or (ROOT / "web").resolve() in target.parents or dest.is_symlink()):
        raise ValueError("Digest destination must be a separate private file")
    with closing(reader(db)) as conn:
        conn.execute("BEGIN")
        digest = conn.execute("SELECT cutoff,tip,tip_at,tip_source FROM digest_state WHERE singleton=1").fetchone()
        if digest is None:
            raise ValueError("No successful live capture to export")
        cutoff = datetime.fromisoformat(digest["cutoff"])
        lower = timestamp((cutoff - DIGEST_COVERAGE).isoformat())
        tip = ""
        if digest["tip_source"] in registry and digest["tip_at"]:
            if timedelta(0) <= cutoff - datetime.fromisoformat(digest["tip_at"]) < DIGEST_TIP_AGE:
                tip = digest["tip"]
        items = []
        rows = conn.execute("""SELECT id,legacy_id,source_key,source,title,digest_excerpt,url,published,first_seen
            FROM items WHERE first_seen > ? AND first_seen <= ? ORDER BY first_seen DESC, seq DESC""",
                            (lower, digest["cutoff"]))
        for row in rows:
            source = registry.get(row["source_key"])
            if source is None:
                continue
            items.append({"id": row["legacy_id"] or row["id"], "catalog_id": row["id"],
                          "source_key": row["source_key"], "source": row["source"], "section": source["section"],
                          "title": row["title"], "summary": row["digest_excerpt"] or "",
                          "url": public_link(row["url"], source) or "", "published": row["published"],
                          "first_seen": row["first_seen"]})
        payload = {"version": 1, "cutoff": digest["cutoff"], "coverage_start": lower, "items": items, "tip": tip}

    partial = None
    try:
        with NamedTemporaryFile(mode="w", encoding="utf-8", dir=dest.parent, prefix=".digest-",
                                delete=False) as output:
            partial = Path(output.name)
            json.dump(payload, output, ensure_ascii=False, separators=(",", ":"))
            output.flush()
            os.fsync(output.fileno())
        partial.chmod(0o640)
        partial.replace(dest)
    finally:
        if partial is not None:
            partial.unlink(missing_ok=True)
    return {"cutoff": payload["cutoff"], "items": len(items)}


def backup(db, dest, now, *, keep=7):
    """Snapshot the catalog consistently; only files named by this command are pruned."""
    dest = Path(dest)
    dest.mkdir(parents=True, exist_ok=True)
    name = f"catalog-{now:%Y%m%d-%H%M%S}.sqlite3"
    target, partial = dest / name, dest / f"{name}.partial"
    try:
        with closing(reader(db)) as src, closing(sqlite3.connect(partial)) as copy:
            src.backup(copy)
            integrity = copy.execute("PRAGMA integrity_check").fetchone()[0]
            items = copy.execute("SELECT count(*) FROM items").fetchone()[0]
    except BaseException:
        partial.unlink(missing_ok=True)
        raise
    if integrity != "ok":
        partial.unlink(missing_ok=True)
        raise sqlite3.DatabaseError(f"Backup integrity check returned {integrity}")
    partial.chmod(0o640)
    partial.replace(target)
    keep = max(1, keep)
    stale = sorted(path for path in dest.iterdir() if BACKUP_NAME.fullmatch(path.name))[:-keep]
    for path in stale:
        path.unlink()
    return {"backup": str(target), "items": items, "integrity": integrity,
            "kept": keep, "removed": [path.name for path in stale]}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--db", type=Path, default=ROOT / "data" / "news" / "catalog.sqlite3")
    parser.add_argument("--registry", type=Path, default=ROOT / "news_sources.yaml")
    commands = parser.add_subparsers(dest="command", required=True)
    collector = commands.add_parser("collect")
    collector.add_argument("--export-digest", type=Path, metavar="PATH")
    digest_cmd = commands.add_parser("export-digest")
    digest_cmd.add_argument("destination", type=Path)
    commands.add_parser("reindex-events")
    backfill_cmd = commands.add_parser("backfill")
    backfill_cmd.add_argument("directory", type=Path)
    server = commands.add_parser("serve")
    server.add_argument("--port", type=int, default=8766)
    backup_cmd = commands.add_parser("backup")
    backup_cmd.add_argument("--dest", type=Path, required=True)
    backup_cmd.add_argument("--keep", type=int, default=7)
    args = parser.parse_args()
    if args.command == "backup":
        result = backup(args.db, args.dest, datetime.now(sources.CST), keep=args.keep)
        print(json.dumps(result, ensure_ascii=False))
        return
    registry = load_registry(args.registry)
    if args.command == "serve":
        with closing(writer(args.db)):
            pass
        with ThreadingHTTPServer(("127.0.0.1", args.port), handler_for(args.db, registry, ROOT / "web")) as httpd:
            print(f"http://127.0.0.1:{httpd.server_port}/", flush=True)
            httpd.serve_forever()
        return
    if args.command == "reindex-events":
        if news_events is None:
            raise SystemExit("Event index module is unavailable")
        with closing(writer(args.db)) as conn, conn:
            result = news_events.rebuild(conn, registry, public_link=public_link)
    elif args.command == "export-digest":
        result = export_digest(args.db, registry, args.destination)
    elif args.command == "collect":
        now = datetime.now(sources.CST)
        with closing(writer(args.db)) as conn:
            revisit_ids = recent_eu_case_ids(conn, registry, now)
            retry_until = website_retry_until(conn)
        snapshot = trial_fetch.capture(capture_config(registry, revisit_ids=revisit_ids), now, detailed=True,
                                       respect_60s_retry=True, retry_until=retry_until)
        with closing(writer(args.db)) as conn, conn:
            result = ingest(conn, registry, snapshot)
            record_website_retry(conn, snapshot)
            export_ready = record_digest_capture(conn, registry, snapshot)
            result["sources"] = {status: sum(row["status"] == status for row in snapshot["sources"]) for status in sorted(STATUSES)}
    else:
        with closing(writer(args.db)) as conn:
            result = backfill(conn, registry, args.directory)
    if args.command in {"collect", "backfill"}:
        refresh_events(args.db, registry, result)
    if args.command == "collect" and args.export_digest is not None:
        result["digest"] = (export_digest(args.db, registry, args.export_digest) if export_ready
                            else {"status": "unchanged", "reason": "no_usable_source"})
    print(json.dumps(result, ensure_ascii=False))


if __name__ == "__main__":
    main()
