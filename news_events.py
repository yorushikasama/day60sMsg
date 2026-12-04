"""Conservative derived event index. Public titles and dates only, no model calls.

Two rules are accepted, both intentionally narrow:

* an explicitly labelled case number in an official title, namespaced by the
  publishing source, so unrelated bodies cannot collide;
* an identical, distinctive title on the same publication day, in the same
  topic, reported by at least two different sources.

Everything else stays ungrouped. Similar titles, aggregation links and
transitive bridges never merge, and an event needs at least two distinct
original links to become visible.
"""

import base64
from collections import defaultdict
from datetime import datetime
import hashlib
import json
import re
import sqlite3
import unicodedata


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
CREATE INDEX IF NOT EXISTS events_activity ON events(last_activity DESC, id DESC);
CREATE INDEX IF NOT EXISTS event_items_members ON event_items(item_id);
"""

LIST_LIMIT = 20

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
        first_seen,url,link_kind FROM items ORDER BY published IS NULL, published, first_seen, id""").fetchall()

def _link_key(url, kind):
    return url if kind in {"original", "aggregator"} and url else ""


def _groups(rows):
    """Yield (event_id, kind, key_title, topic, members) with conservative rules."""
    # 1) Explicit case numbers. Same topic plus the same labelled number is the
    #    case, so different publishers can share one timeline; unrelated bodies
    #    in other topics keep separate keys.
    cases = defaultdict(list)
    for row in rows:
        number = case_number(row["title"])
        if number:
            cases[(row["topic"], number)].append(row)
    for (topic, number), members in sorted(cases.items()):
        yield _event_id("case", [topic, number]), "case", number, topic, members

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


def _prepare(members):
    """Drop duplicate documents and keep a deterministic order.

    A document is identified by its link, so the same notice ingested twice
    counts once. Distinct notices from one official body (an antidumping and a
    countervailing filing on the same day) stay separate: they are different
    documents in the same proceeding, which is exactly the timeline worth
    showing.
    """
    seen, kept = set(), []
    for row in members:
        token = _link_key(row["url"], row["link_kind"])
        # Two notices without a usable link are not proof of two reports.
        if not token or token in seen:
            continue
        seen.add(token)
        kept.append(row)
    kept.sort(key=lambda row: (row["published"] or "", row["first_seen"], row["id"]))
    return kept


def _row_factory(cursor, row):
    return sqlite3.Row(cursor, row)


def rebuild(conn, registry):
    """Rebuild the derived index atomically. Raises nothing on a clean rebuild."""
    conn.row_factory = _row_factory
    conn.executescript(SCHEMA)
    rows = [{**dict(row), "topic": registry.get(row["source_key"], {}).get("topic", "")} for row in _load(conn)]
    rows = [row for row in rows if row["topic"]]
    prepared = []
    for event_id, kind, title, topic, members in _groups(rows):
        kept = _prepare(members)
        if len(kept) < 2:
            continue
        days = [row["published"][:10] for row in kept if row["published"]]
        activity = max((row["published"] or row["first_seen"]) for row in kept)
        headline = min((row["title"] for row in kept), key=lambda value: (len(value), value))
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


def list_events(conn, limit=LIST_LIMIT, cursor=""):
    where, args = "", []
    if cursor:
        activity, event_id = _decode(cursor)
        where = " WHERE (last_activity, id) < (?, ?)"
        args = [activity, event_id]
    total = conn.execute("SELECT count(*) FROM events").fetchone()[0]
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
