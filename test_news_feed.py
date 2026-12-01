import json
import sqlite3
import tempfile
import unittest
from contextlib import closing
from pathlib import Path

import news_feed as news


NOW = "2026-11-30T12:00:00+08:00"
OLD = "2024-05-01T00:00:00+08:00"


def article(id_, key="A", **fields):
    return {"id": str(id_), "source_key": key, "title": f"Article {id_}",
            "url": f"https://example.org/posts/{id_}", "published": OLD,
            "published_precision": "day", **fields}


def snapshot(items=(), status="ok"):
    return {"version": 1, "observed_at": NOW, "items": list(items),
            "sources": [{"name": "A", "status": status, "raw": "not public"}]}


class NewsCatalogTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.db = Path(self.tmp.name) / "news.sqlite3"
        self.registry = {key: {"hosts": {"example.org"}, "type": kind, "topic": topic}
                         for key, kind, topic in [("A", "rss", "财经"), ("B", "rss", "科技"),
                                                  ("C", "gnews", "科技")]}
        with closing(news.writer(self.db)):
            pass

    def ingest(self, items=(), status="ok"):
        with closing(news.writer(self.db)) as conn, conn:
            return news.ingest(conn, self.registry, snapshot(items, status))

    def items(self, **filters):
        with closing(news.reader(self.db)) as conn:
            return news.list_items(conn, self.registry, filters)

    def test_old_items_above_daily_cap_remain_searchable(self):
        self.ingest([article(0, title="Only older match")] + [article(i) for i in range(1, 72)])
        first = self.items()
        self.assertEqual(first["total"], 72)
        self.assertEqual(len(first["items"]), news.PAGE_SIZE)
        hit = self.items(q="OLDER MATCH", source="A", topic="财经", start="2024-05-01", end="2024-05-01")
        self.assertEqual([row["title"] for row in hit["items"]], ["Only older match"])
        self.assertEqual(hit["items"][0]["date_precision"], "day")
        self.assertEqual(self.items(start="2024-05-02")["total"], 0)

    def test_repeated_capture_and_source_failure_preserve_history(self):
        rows = [article(1), article(1, "B")]
        self.assertEqual(self.ingest(rows)["new"], 2)
        self.assertEqual(self.ingest(rows)["repeated"], 2)
        self.ingest(status="failed")
        with closing(news.reader(self.db)) as conn:
            catalog = news.catalog(conn, self.registry)
            self.assertEqual(catalog["total"], 2)
            self.assertEqual(catalog["sources"][0]["status"], "failed")
            self.assertEqual(catalog["sources"][0]["count"], 1)
            self.assertNotIn("raw", catalog["sources"][0])
            with self.assertRaises(sqlite3.OperationalError):
                conn.execute("DELETE FROM items")

    def test_cursor_traverses_all_existing_rows_despite_new_ingest(self):
        self.ingest(article(i) for i in range(67))
        page = self.items()
        ids = [row["id"] for row in page["items"]]
        self.ingest([article(100), article(101, published=None)])
        while page["next_cursor"]:
            page = self.items(cursor=page["next_cursor"])
            self.assertEqual(page["total"], 67)
            ids.extend(row["id"] for row in page["items"])
        self.assertEqual(len(ids), 67)
        self.assertEqual(len(set(ids)), 67)
        self.assertEqual(self.items()["total"], 69)

    def test_only_public_projection_and_approved_hosts_are_exported(self):
        self.registry["C"]["hosts"] = {"news.google.com"}
        self.ingest([article(1, url="https://example.org/story?token=secret#private", summary="not public", _tip="private"),
                     article(2, url="javascript:alert(1)"), article(3, url="https://private.example.net/news"),
                     article(4, "PRIVATE"), article(5, "C", url="https://news.google.com/rss/articles/abc?x=y"),
                     article(6, url="https://example.org/redirect?target=foo")])
        result = self.items()
        self.assertEqual(result["total"], 5)
        payload = json.dumps(result)
        for withheld in ("secret", "private", "PRIVATE", "not public", "_tip", "javascript:", "?x=y"):
            self.assertNotIn(withheld, payload)
        self.assertEqual({i["url"] for i in result["items"] if i["url"]},
                         {"https://example.org/story", "https://news.google.com/rss/articles/abc"})
        self.assertEqual({i["link_kind"] for i in result["items"]}, {"original", "aggregator", "missing"})
        self.assertEqual(self.items(source="PRIVATE")["total"], 0)

    def test_backfill_excludes_replays_and_bad_files(self):
        directory = Path(self.tmp.name) / "snapshots"
        for name, data in [("20261130-120000-123456", snapshot([article(1)])),
                           ("replay-20261130-120000-123456", snapshot([article(2)])),
                           ("20261130-130000-123456", None)]:
            child = directory / name
            child.mkdir(parents=True)
            (child / "snapshot.json").write_text(json.dumps(data), encoding="utf-8")
        with closing(news.writer(self.db)) as conn:
            report = news.backfill(conn, self.registry, directory)
        self.assertEqual((report["snapshots"], report["new"], report["invalid"]), (1, 1, 1))
        self.assertEqual(self.items()["total"], 1)

    def test_invalid_filters(self):
        for query in ("q=a&q=b", "url=https://example.org", "q=%FF"):
            with self.assertRaises(ValueError):
                news.parse_filters(query)
        for filters in ({"start": "2026-02-30"}, {"start": "2026-02-02", "end": "2026-02-01"},
                        {"cursor": "not-a-cursor"}):
            with self.assertRaises(ValueError):
                self.items(**filters)
