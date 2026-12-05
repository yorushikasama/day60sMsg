"""Conservative derived event index. Public titles and dates only, no model calls.

Three rules are accepted, all intentionally narrow:

* a formal case number from a configured issuing authority, with two distinct
  official documents (a case summary does not count as a document);
* a trade-remedy subject explicitly naming both the product and origin;
* an identical, distinctive title on the same publication day and topic, with
  distinct original links from at least two publishers.

Similar titles and transitive bridges never merge. A subject or a set of
matching headlines is not proof of the same formal case or independent reporting.
"""

import base64
from collections import defaultdict
from datetime import datetime
import hashlib
import json
import re
import sqlite3
import unicodedata

from trade_eu_documents import journal_number


SCHEMA = """
CREATE TABLE IF NOT EXISTS events (
    id TEXT PRIMARY KEY,
    kind TEXT NOT NULL,
    title TEXT NOT NULL,
    topic TEXT NOT NULL,
    first_day TEXT NOT NULL,
    last_day TEXT NOT NULL,
    last_activity TEXT NOT NULL,
    item_count INTEGER NOT NULL
);
CREATE TABLE IF NOT EXISTS event_items (
    event_id TEXT NOT NULL,
    item_id TEXT NOT NULL,
    position INTEGER NOT NULL,
    PRIMARY KEY (event_id, item_id)
) WITHOUT ROWID;
CREATE TABLE IF NOT EXISTS event_index_state (
    key TEXT PRIMARY KEY,
    value TEXT NOT NULL
) WITHOUT ROWID;
CREATE INDEX IF NOT EXISTS events_activity ON events(last_activity DESC, id DESC);
CREATE INDEX IF NOT EXISTS event_items_members ON event_items(item_id);
"""

LIST_LIMIT = 20
KINDS = ("case", "remedy", "same_day")

_CASE_LABELS = re.compile(
    r"(?:案号|案件编号|调查编号|案件号|Case\s*(?:No\.?|Number))\s*[：:#]?\s*"
    r"([A-Za-z0-9][A-Za-z0-9\-–—/〔〕\[\]．.]{2,39})",
    re.IGNORECASE,
)
_GENERIC = {
    "新闻公报", "新闻稿", "最新消息", "公告", "通知", "newsrelease", "pressrelease",
    "dailymarketreport", "市场快讯", "每日快报", "要闻",
}
_STAGES = (
    ("日落复审", "日落复审"),
    ("期中复审", "期中复审"),
    ("行政复审", "行政复审"),
    ("终裁", "终裁"),
    ("初裁", "初裁"),
    ("立案", "立案"),
    ("征求意见", "征求意见"),
    ("生效", "生效"),
)

# Trade-remedy notices name the product and the country of origin in the title.
# Only these topic labels may use that structure; ordinary headlines must not.
_CASE_TOPICS = ("贸易救济", "跨境贸易规则")
_ORIGIN = re.compile(
    r"^(?P<product>.+?)\s+[Ff]rom\s+(?:the\s+)?(?P<origin>[^:]{3,60}?)\s*:\s*(?P<rest>.+)$"
)


def _norm(value):
    return unicodedata.normalize("NFKC", value or "").casefold()


def title_key(value):
    return re.sub(r"[^\w]", "", _norm(value))


def case_number(value):
    """Return an explicitly labelled case number, or None. Never guess one."""
    match = _CASE_LABELS.search(unicodedata.normalize("NFKC", value or ""))
    if not match:
        return None
    number = re.sub(r"\s+", "", match.group(1)).strip("-_/.．")

    # A closing bracket means the label ended before it, not inside the number.
    number = re.split(r"[)）]", number, maxsplit=1)[0].strip("-_/.")
    return number if len(number) >= 3 else None


def normalize_case_number(value):
    """Normalize a formal identifier without collapsing distinct numbering schemes."""
    if not isinstance(value, str):
        return None
    value = unicodedata.normalize("NFKC", value).strip().upper().replace("–", "-").replace("—", "-")
    if re.fullmatch(r"(?=[A-Z0-9./-]{3,40}$)(?=.*[0-9])[A-Z0-9]+(?:[./-][A-Z0-9]+)*", value):
        return value
    return None


def publisher_of(row):
    """The actual outlet. Google News rows store it in ``source``."""
    return (row.get("source") or row.get("source_key") or "").strip()


def subject_of(value):
    """Return (product, origin) when a trade-remedy title states both, else None."""
    match = _ORIGIN.match(unicodedata.normalize("NFKC", (value or "").strip()))
    if not match:
        return None
    product = re.sub(r"\s+", " ", match.group("product")).strip().casefold()
    origin = re.sub(r"\s+", " ", match.group("origin")).strip().casefold()
    product = re.sub(r"^(?:certain|the|a|an)\s+", "", product)
    origin = re.sub(r"^(?:the)\s+", "", origin)
    if len(product) < 4 or len(origin) < 3:
        return None
    return product, origin


def stage_of(value):
    """Only report a stage the title itself states."""
    text = unicodedata.normalize("NFKC", value or "")
    if re.search(r"(?:启动|发起)[^，,。；;]{0,12}调查", text):
        return "立案"
    for needle, label in _STAGES:
        if needle in text:
            return label
    return None


def distinctive(value):
    """Reject short or boilerplate titles that would merge unrelated notices."""
    key = title_key(value)
    if len(key) < 12 or key in _GENERIC:
        return False
    cjk = sum(1 for char in key if "\u3400" <= char <= "\u9fff")
    if cjk:
        return len({char for char in key if "\u3400" <= char <= "\u9fff"}) >= 6
    return len(_norm(value).split()) >= 3


def _event_id(prefix, parts):
    payload = "\x00".join(str(part) for part in parts).encode("utf-8")
    return f"{prefix}-{hashlib.sha256(payload).hexdigest()[:16]}"


def _published_day(row):
    if row["date_precision"] not in {"day", "time"}:
        return None
    return (row["published"] or "")[:10] or None


def _load(conn):
    return conn.execute("""SELECT id,title,source_key,source,published,date_precision,
        first_seen,url,link_kind,case_number FROM items ORDER BY published IS NULL, published, first_seen, id""").fetchall()

def _link_key(url, kind):
    return url if kind in {"original", "aggregator"} and url else ""


def _groups(rows):
    """Yield (event_id, kind, key_title, topic, members) with conservative rules."""
    cases = defaultdict(list)
    for row in rows:
        authority = row.get("case_authority")
        if not authority or row["link_kind"] != "original" or row.get("case_record"):
            continue
        labelled = normalize_case_number(case_number(row["title"]))
        number = normalize_case_number(row["case_number"])
        if number and labelled and number != labelled:
            continue
        if number or labelled:
            cases[(authority, number or labelled)].append(row)
    for (authority, number), members in sorted(cases.items()):
        yield _event_id("case", [authority, number]), "case", number, members[0]["topic"], members

    # 1b) Trade-remedy notices in a relief-rules topic that name product and origin.
    #     Product and country are stated facts, not a similarity guess.
    subjects = defaultdict(list)
    for row in rows:
        if row["topic"] not in _CASE_TOPICS:
            continue
        subject = subject_of(row["title"])
        if subject:
            subjects[(row["topic"], *subject)].append(row)
    for (topic, product, origin), members in sorted(subjects.items()):
        if len(members) < 2:
            continue
        yield (_event_id("remedy", [topic, product, origin]), "remedy",
               f"{product} · {origin}", topic, members)

    # 2) Identical distinctive title, same publication day and topic, two publishers.
    #    Google News rows carry the real outlet in ``source``; grouping by the
    #    configured feed would count one article twice (aggregator + own RSS).
    same_day = defaultdict(list)
    for row in rows:
        day = _published_day(row)
        if not day or not distinctive(row["title"]):
            continue
        same_day[(row["topic"], day, title_key(row["title"]))].append(row)
    for (topic, day, key), members in sorted(same_day.items()):
        # Only original documents corroborate. An aggregator hit and a syndication
        # partner republishing the same wire copy are one report, not two, so
        # counting them would turn a single story into an "event" by the dozen.
        originals = [row for row in _prepare(members) if row["link_kind"] == "original"]
        if len({publisher_of(row).casefold() for row in originals}) < 2:
            continue
        yield _event_id("day", [topic, day, key]), "same_day", key, topic, members


def _prepare(members, *, kind=None):
    """Drop duplicate documents and keep a deterministic order."""
    seen, kept = set(), []
    for row in members:
        token = _link_key(row["url"], row["link_kind"])
        if kind == "case" and token and row["link_kind"] == "original":
            # Translations and formats of the same EU journal entry are one legal act.
            if number := journal_number(token):
                token = ("eu-journal", number)
        if not token or token in seen:
            continue
        seen.add(token)
        kept.append(row)
    kept.sort(key=lambda row: (row["published"] or "", row["first_seen"], row["id"]))
    return kept


def _row_factory(cursor, row):
    return sqlite3.Row(cursor, row)


def _policy_digest(registry):
    rules = sorted((key, source.get("type"), source.get("topic"),
                    source.get("case_authority"), sorted(source.get("hosts", ())))
                   for key, source in registry.items())
    # Bump the version when the indexing, headline or link rules change.
    return hashlib.sha256(json.dumps([2, rules], separators=(",", ":")).encode()).hexdigest()


def index_is_current(conn, registry):
    table = conn.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='event_index_state'").fetchone()
    if table is None:
        return False
    row = conn.execute("SELECT value FROM event_index_state WHERE key='policy'").fetchone()
    return row is not None and row[0] == _policy_digest(registry)


def rebuild(conn, registry, *, public_link):
    """Atomically rebuild the derived index using the current link policy."""
    conn.row_factory = _row_factory
    conn.executescript(SCHEMA)
    rows = []
    for row in _load(conn):
        source = registry.get(row["source_key"], {})
        if not source.get("topic"):
            continue
        url = public_link(row["url"], source)
        if url:
            rows.append({**dict(row), "url": url, "topic": source["topic"],
                         "case_authority": source.get("case_authority"),
                         "case_record": source.get("type") == "eu_trade_cases"})
    prepared = []
    for event_id, kind, title, topic, members in _groups(rows):
        kept = _prepare(members, kind=kind)
        if len(kept) < 2:
            continue
        days = [row["published"][:10] for row in kept if row["published"]]
        # The headline is the latest document, so a listing shows what is new.
        # Among same-day documents the most descriptive title wins.
        latest = max(kept, key=lambda row: (row["published"] or row["first_seen"], row["first_seen"],
                                            len(row["title"]), row["title"]))
        activity = latest["published"] or latest["first_seen"]
        headline = latest["title"]
        if kind == "case" and normalize_case_number(case_number(headline)) != title:
            headline = f"{title} · {headline}"
        prepared.append((event_id, kind, headline, topic,
                         min(days) if days else kept[0]["first_seen"][:10],
                         max(days) if days else kept[-1]["first_seen"][:10],
                         activity, len(kept), kept))
    with conn:
        conn.execute("DELETE FROM event_items")
        conn.execute("DELETE FROM events")
        for event_id, kind, headline, topic, first_day, last_day, activity, count, kept in prepared:
            conn.execute("""INSERT OR REPLACE INTO events
                (id,kind,title,topic,first_day,last_day,last_activity,item_count)
                VALUES (?,?,?,?,?,?,?,?)""",
                (event_id, kind, headline, topic, first_day, last_day, activity, count))
            conn.executemany("INSERT OR REPLACE INTO event_items (event_id,item_id,position) VALUES (?,?,?)",
                             [(event_id, row["id"], index) for index, row in enumerate(kept)])
        conn.execute("INSERT OR REPLACE INTO event_index_state VALUES ('policy', ?)", (_policy_digest(registry),))
    return {"events": len(prepared), "items": sum(count for *_, count, _ in prepared)}


def _encode(activity, event_id):
    payload = json.dumps([activity, event_id], separators=(",", ":")).encode()
    return base64.urlsafe_b64encode(payload).decode().rstrip("=")


def _decode(value):
    try:
        activity, event_id = json.loads(base64.b64decode(value + "=" * (-len(value) % 4),
                                                      altchars=b"-_", validate=True))
        parsed = datetime.fromisoformat(activity.replace("Z", "+00:00")) if isinstance(activity, str) else None
        if parsed is None or not isinstance(event_id, str) or not event_id:
            raise ValueError
        return activity, event_id
    except (ValueError, TypeError, UnicodeError) as exc:
        raise ValueError("Invalid event cursor") from exc


def list_events(conn, limit=LIST_LIMIT, cursor="", kinds=None):
    """One page of events, newest activity first. ``kinds`` restricts the rule."""
    scope, scope_args = "", []
    if kinds:
        if not set(kinds) <= set(KINDS):
            raise ValueError("Unknown event kind")
        scope = f" WHERE kind IN ({','.join('?' for _ in kinds)})"
        scope_args = list(kinds)
    # The total covers the whole group; only the page rows stop at the cursor.
    total = conn.execute(f"SELECT count(*) FROM events{scope}", scope_args).fetchone()[0]
    where, args = scope, list(scope_args)
    if cursor:
        activity, event_id = _decode(cursor)
        where += (" AND " if scope else " WHERE ") + "(last_activity, id) < (?, ?)"
        args.extend((activity, event_id))
    rows = conn.execute(f"""SELECT id,kind,title,topic,first_day,last_day,last_activity,item_count
        FROM events{where} ORDER BY last_activity DESC, id DESC LIMIT ?""", [*args, limit + 1]).fetchall()
    tail = rows[limit - 1] if len(rows) > limit else None
    return {"events": [dict(row) for row in rows[:limit]], "total": total,
            "next_cursor": _encode(tail["last_activity"], tail["id"]) if tail else None}


def get_event(conn, event_id):
    event = conn.execute("""SELECT id,kind,title,topic,first_day,last_day,last_activity,item_count
        FROM events WHERE id=?""", (event_id,)).fetchone()
    if event is None:
        return None
    members = conn.execute("""SELECT i.id,i.title,i.source_key,i.source,i.published,
        i.date_precision,i.first_seen,i.url,i.link_kind
        FROM event_items e JOIN items i ON i.id=e.item_id
        WHERE e.event_id=? ORDER BY e.position""", (event_id,)).fetchall()
    return {**dict(event), "items": [dict(row) for row in members]}
