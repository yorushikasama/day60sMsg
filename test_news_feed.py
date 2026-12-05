import contextlib
import io
import json
import sqlite3
import sys
import tempfile
import unittest
from contextlib import closing
from datetime import datetime, timedelta
from pathlib import Path
from unittest.mock import patch

import news_feed as news


NOW = "2026-11-30T12:00:00+08:00"
OLD = "2024-05-01T00:00:00+08:00"


def article(id_, key="A", **fields):
    return {"id": str(id_), "source_key": key, "title": f"Article {id_}",
            "url": f"https://example.org/posts/{id_}", "published": OLD,
            "published_precision": "day", **fields}


def snapshot(items=(), status="ok", *, observed=NOW, **diagnostic):
    return {"version": 1, "observed_at": observed, "items": list(items),
            "sources": [{"name": "A", "status": status, "raw": "not public", **diagnostic}]}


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

    def ingest(self, items=(), status="ok", **options):
        with closing(news.writer(self.db)) as conn, conn:
            return news.ingest(conn, self.registry, snapshot(items, status, **options))

    def health(self):
        with closing(news.reader(self.db)) as conn:
            return news.catalog(conn, self.registry)["sources"][0]

    def items(self, **filters):
        with closing(news.reader(self.db)) as conn:
            return news.list_items(conn, self.registry, filters)

    def test_legacy_catalog_preserves_official_case_number_across_captures(self):
        legacy = self.db.with_name("legacy.sqlite3")
        with closing(sqlite3.connect(legacy)) as conn:
            conn.executescript(news.SCHEMA.replace(",\n    case_number TEXT", ""))
        self.registry["A"]["case_authority"] = "uk-tra"
        with closing(news.writer(legacy)) as conn, conn:
            news.ingest(conn, self.registry, snapshot([article(1, case_number=" ad0087 "),
                                                      article(2, "B", case_number="AD0087")]))
            news.ingest(conn, self.registry, snapshot([article(1)]))
            news.ingest(conn, self.registry, snapshot([article(1, case_number="AD9999")],
                                                       observed="2026-11-29T12:00:00+08:00"))
        with closing(news.writer(legacy)) as conn:
            self.assertEqual(conn.execute("SELECT case_number FROM items ORDER BY seq").fetchall(),
                             [("AD0087",), (None,)])

    def test_official_public_links_allow_only_the_expected_identifiers(self):
        registry = news.load_registry(news.ROOT / "news_sources.yaml")
        eu = next(row for row in registry.values() if row["type"] == "eu_trade_cases")
        root = "https://tron.trade.ec.europa.eu/investigations/case-view?caseId="
        self.assertEqual(news.public_link(root + "2928", eu), root + "2928")
        for suffix in ("2928&token=private", "2928#f", "../../other", "2928&caseId=2929"):
            self.assertIsNone(news.public_link(root + suffix, eu))
        uk = next(row for row in registry.values() if row["type"] == "uk_trade_files")
        self.assertIsNone(news.public_link("https://public-file.trade-remedies.service.gov.uk/case/ad0087", uk))

    def test_case_number_search_keeps_original_title(self):
        self.registry["A"]["case_authority"] = "uk-tra"
        self.ingest([article(1, title="Notice of Initiation", case_number="AD0087"),
                     article(2, "B", title="Unverified identifier", case_number="AD0087"),
                     article(3, title="No approved link", case_number="AD0087", url="https://offsite.example/notice")])
        result = self.items(q="ad0087")
        self.assertEqual(result["total"], 1)
        item = result["items"][0]
        self.assertEqual(item["title"], "Notice of Initiation")
        self.assertEqual(item["case_number"], "AD0087")
        self.assertEqual({row["title"] for row in self.items()["items"] if "case_number" in row},
                         {"Notice of Initiation"})

    def test_eu_revisit_recovers_a_final_notice_after_case_leaves_ongoing_list(self):
        from test_trade_eu_documents import detail, detail_url, listing, publication

        registry = {key: row for key, row in news.load_registry(news.ROOT / "news_sources.yaml").items()
                    if row["type"] in {"eu_trade_cases", "eu_trade_documents"}}
        for row in registry.values():
            row.pop("archive_case_ids", None)
        root = news.trade_notices.EU_URL
        start = datetime.fromisoformat(NOW)
        initial = publication(caseId=2700)
        final = publication(caseId=2700, contents="Final determination",
                            url="https://eur-lex.europa.eu/legal-content/EN/TXT/?uri=OJ:L_202402754")
        active = listing(2700, started=initial["datePublication"], caseNumber="AS689", shortName="Electric vehicles")

        def collect(now, ongoing, notices):
            calls = []
            pages = {root: ongoing, detail_url(2700): detail(2700, *notices)}

            def download(source, cfg, *, official_host):
                self.assertEqual(official_host, news.trade_notices.EU_HOST)
                url = source["url"]
                calls.append(url)
                return json.dumps(pages[url]).encode(), url

            with closing(news.writer(self.db)) as conn:
                revisit = news.recent_eu_case_ids(conn, registry, now)
                with patch.object(news.trial_fetch, "_download_feed", side_effect=download):
                    captured = news.trial_fetch.capture(news.capture_config(registry, revisit_ids=revisit),
                                                       now, detailed=True)
                self.assertTrue(all(row["status"] in {"ok", "empty"} for row in captured["sources"]))
                with conn:
                    news.ingest(conn, registry, captured)
                news.news_events.rebuild(conn, registry, public_link=news.public_link)
            return calls

        collect(start, [active], [initial])
        self.assertIn(detail_url(2700), collect(start + timedelta(hours=1), [], [initial]))
        with closing(news.reader(self.db)) as conn:
            self.assertEqual(news.event_response(conn, registry, {})["total"], 0)
        self.assertIn(detail_url(2700), collect(start + timedelta(hours=2), [], [initial, final]))
        with closing(news.reader(self.db)) as conn:
            source = next(key for key, row in registry.items() if row["type"] == "eu_trade_documents")
            result = news.list_items(conn, registry, {"q": "as689", "source": source})
            self.assertEqual(result["total"], 2)
            self.assertIn("Final determination", {row["title"] for row in result["items"]})
            event = news.event_response(conn, registry, {})["events"][0]
            self.assertEqual(event["kind"], "case")
            self.assertEqual(event["item_count"], 2)
        self.assertNotIn(detail_url(2700), collect(start + timedelta(days=31), [], [initial, final]))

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
        self.ingest(status="failed", observed="2026-11-30T13:00:00+08:00")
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
        self.assertEqual(self.health()["recent_runs"], [])
        self.assertIsNone(self.health()["last_new_at"])

    def test_backfill_command_refreshes_the_event_index(self):
        registry_path = self.db.with_name("sources.yaml")
        registry_path.write_text(
            "sources:\n"
            "  - [EU, eu_trade_documents, 'https://tron.trade.ec.europa.eu/investigations/api/eucase/list/ongoing',"
            " 国际, 贸易救济, [eur-lex.europa.eu]]\n"
            "options:\n"
            "  EU: {case_authority: eu-commission}\n", encoding="utf-8")
        directory = Path(self.tmp.name) / "snapshots"
        (directory / "20261204-180000-000000").mkdir(parents=True)
        notices = [{"id": str(index), "source_key": "EU", "title": title,
                    "url": f"https://eur-lex.europa.eu/legal-content/EN/TXT/?uri=OJ:{number}",
                    "published": OLD, "published_precision": "day", "case_number": "AS689"}
                   for index, (title, number) in enumerate(
                       (("Notice of initiation", "C_202300160"), ("Final determination", "L_202402754")), start=1)]
        (directory / "20261204-180000-000000" / "snapshot.json").write_text(
            json.dumps({"version": 1, "observed_at": NOW, "items": notices}), encoding="utf-8")
        registry = news.load_registry(registry_path)
        argv = ["news_feed.py", "--db", str(self.db), "--registry", str(registry_path), "backfill", str(directory)]

        def run(*patches):
            output = io.StringIO()
            with contextlib.ExitStack() as stack:
                for item in patches:
                    stack.enter_context(item)
                stack.enter_context(patch.object(sys, "argv", argv))
                stack.enter_context(contextlib.redirect_stdout(output))
                news.main()
            return json.loads(output.getvalue())

        result = run()
        self.assertEqual((result["new"], result["events"]), (2, {"events": 1, "items": 2}))
        with closing(news.reader(self.db)) as conn:
            self.assertEqual(news.event_response(conn, registry, {})["total"], 1)
        # A failed refresh is reported without detail and leaves the catalog and index intact.
        rebuild = patch.object(news.news_events, "rebuild", side_effect=sqlite3.OperationalError("private detail"))
        failed = run(rebuild)
        self.assertEqual((failed["repeated"], failed["events"]), (2, {"error": "OperationalError"}))
        with closing(news.reader(self.db)) as conn:
            self.assertEqual(news.list_items(conn, registry, {})["total"], 2)
            self.assertEqual(news.event_response(conn, registry, {})["total"], 1)

    def test_backup_snapshots_committed_wal_content_and_prunes_only_its_own_files(self):
        dest = Path(self.tmp.name) / "backups"
        dest.mkdir()
        (dest / "notes.txt").write_text("keep", encoding="utf-8")
        (dest / "catalog-old.sqlite3").write_bytes(b"not a snapshot")
        moment = datetime.fromisoformat(NOW)
        with closing(news.writer(self.db)) as conn:
            with conn:
                news.ingest(conn, self.registry, snapshot([article(1), article(2)]))
            # The rows are still in the write-ahead log while this connection stays open.
            self.assertGreater(self.db.with_name(self.db.name + "-wal").stat().st_size, 0)
            first = news.backup(self.db, dest, moment, keep=2)
        self.assertEqual(first, {"backup": str(dest / "catalog-20261130-120000.sqlite3"), "items": 2,
                                 "integrity": "ok", "kept": 2, "removed": []})
        with closing(sqlite3.connect(first["backup"])) as copy:
            self.assertEqual(copy.execute("PRAGMA integrity_check").fetchone(), ("ok",))
            self.assertEqual(copy.execute("SELECT count(*) FROM items").fetchone(), (2,))
        second = news.backup(self.db, dest, moment + timedelta(hours=1), keep=2)
        third = news.backup(self.db, dest, moment + timedelta(hours=2), keep=2)
        self.assertEqual((second["removed"], third["removed"]), ([], ["catalog-20261130-120000.sqlite3"]))
        self.assertEqual(sorted(path.name for path in dest.iterdir()),
                         ["catalog-20261130-130000.sqlite3", "catalog-20261130-140000.sqlite3",
                          "catalog-old.sqlite3", "notes.txt"])

    def test_backup_failure_leaves_no_partial_file(self):
        dest = Path(self.tmp.name) / "backups"
        with self.assertRaises(sqlite3.OperationalError):
            news.backup(self.db.with_name("missing.sqlite3"), dest, datetime.fromisoformat(NOW))
        self.assertEqual(list(dest.iterdir()), [])

    def test_backup_command_writes_one_snapshot(self):
        self.ingest([article(1)])
        dest = Path(self.tmp.name) / "backups"
        output = io.StringIO()
        argv = ["news_feed.py", "--db", str(self.db), "backup", "--dest", str(dest), "--keep", "3"]
        with patch.object(sys, "argv", argv), contextlib.redirect_stdout(output):
            news.main()
        result = json.loads(output.getvalue())
        self.assertEqual((result["items"], result["integrity"], result["kept"], result["removed"]),
                         (1, "ok", 3, []))
        self.assertEqual(Path(result["backup"]).parent, dest)

    def test_health_tracks_distinct_runs_and_recovery(self):
        self.ingest([article(1)], count=1, elapsed_ms=42)
        self.ingest([article(1)], count=1, elapsed_ms=42)
        self.ingest([article(1)], observed="2026-11-30T12:30:00+08:00", count=1)
        self.ingest(status="failed", observed="2026-11-30T13:00:00+08:00", error_kind="timeout")
        self.ingest(status="failed", observed="2026-11-30T14:00:00+08:00", error_kind="private URL")
        self.ingest(status="standby", observed="2026-11-30T15:00:00+08:00")
        health = self.health()
        self.assertEqual(health["consecutive_failures"], 2)
        self.assertEqual(health["last_new_at"], news.timestamp(NOW))
        self.assertEqual([row["new_count"] for row in health["recent_runs"]], [0, 0, 0, 0, 1])
        self.assertEqual(health["recent_runs"][2]["error_kind"], "timeout")
        self.assertEqual(health["recent_runs"][-1]["elapsed_ms"], 42)
        self.assertNotIn("private URL", str(health))
        self.ingest(status="empty", observed="2026-11-30T16:00:00+08:00", count=0)
        health = self.health()
        self.assertEqual(health["consecutive_failures"], 0)
        self.assertEqual(health["last_success_at"], news.timestamp("2026-11-30T16:00:00+08:00"))
        self.assertEqual(len(health["recent_runs"]), news.RECENT_RUN_LIMIT)

    def test_partial_capture_preserves_items_and_health(self):
        self.ingest(observed="2026-11-30T10:00:00+08:00")
        self.ingest(status="failed", observed="2026-11-30T11:00:00+08:00", error_kind="http")
        source = {"name": "A", "type": "uk_trade_files", "topic": "贸易救济", "section": "国际"}

        def fetch(source, cfg, now, download, *, on_failure):
            on_failure(TimeoutError("not for publication"))
            return [article(1, published=news.datetime.fromisoformat(OLD))]

        config = {"trial": {"sources_extra": [source]}}
        with patch.object(news.trial_fetch.trade_uk, "fetch", side_effect=fetch):
            result = news.trial_fetch.capture(config, news.datetime.fromisoformat(NOW), detailed=True)
        with closing(news.writer(self.db)) as conn, conn:
            self.assertEqual(news.ingest(conn, self.registry, result)["new"], 1)
        health = self.health()
        self.assertEqual(health["status"], "partial")
        self.assertEqual(health["recent_runs"][0]["error_kind"], "timeout")
        self.assertNotIn("not for publication", json.dumps(result))
        self.assertEqual(health["last_success_at"], news.timestamp("2026-11-30T10:00:00+08:00"))
        self.assertEqual(health["last_new_at"], news.timestamp(NOW))
        self.assertEqual(health["consecutive_failures"], 0)

    def test_legacy_database_retains_summary_without_inventing_history(self):
        self.ingest([article(1)])
        with closing(sqlite3.connect(self.db)) as conn, conn:
            conn.execute("DROP TABLE source_run_history")
        with closing(news.writer(self.db)):
            pass
        health = self.health()
        self.assertEqual(health["status"], "ok")
        self.assertEqual(health["count"], 1)
        self.assertEqual(health["last_success_at"], news.timestamp(NOW))
        self.assertIsNone(health["consecutive_failures"])
        self.assertEqual(health["recent_runs"], [])

    def test_recapture_repairs_date_and_link_and_keeps_identity(self):
        self.ingest([article(1, published=None, url="")])
        original = self.items()["items"][0]
        later = "2026-12-01T09:00:00+08:00"
        self.ingest([article(1, title="Updated", published_precision="time")], observed=later)
        self.ingest([article(1, title="Stale", published="2025-01-01T00:00:00+08:00",
                             url="https://example.org/other")], observed=NOW)
        self.ingest([article(1, title="Updated", published=None, url="https://offsite.example/path")],
                    observed="2026-12-02T09:00:00+08:00")
        result = self.items(start="2024-05-01", end="2024-05-01")["items"][0]
        self.assertEqual(result["id"], original["id"])
        self.assertEqual(result["published"], news.timestamp(OLD))
        self.assertEqual(result["date_precision"], "time")
        self.assertEqual(result["url"], "https://example.org/posts/1")
        self.assertEqual(result["title"], "Updated")
        self.assertEqual(result["first_seen"], original["first_seen"])

    def test_collection_sort_date_and_since_across_pages(self):
        later = "2026-12-01T09:00:00+08:00"
        self.ingest([article(1, published=None)])
        self.ingest([article(i) for i in range(2, 37)], observed=later)
        self.assertEqual(self.items()["items"][0]["title"], "Article 1")
        filters = dict(sort="collected", since="2026-11-30T04:00:00Z", start="2026-12-01", end="2026-12-01")
        page = self.items(**filters)
        self.assertEqual(page["total"], 35)
        self.assertEqual(page["items"][0]["title"], "Article 36")
        cursor = page["next_cursor"]
        tail = self.items(**filters, cursor=cursor)
        self.assertEqual(len(tail["items"]), 5)
        self.assertFalse({row["id"] for row in page["items"]} & {row["id"] for row in tail["items"]})
        with self.assertRaises(ValueError):
            self.items(**{**filters, "sort": "published"}, cursor=cursor)

    def test_detailed_capture_uses_sanitized_categories(self):
        registry = {"A": {"name": "A", "type": "rss", "section": "test", "hosts": set()}}
        cfg = news.capture_config(registry)
        now = news.datetime.fromisoformat(NOW)
        with patch.object(news.trial_fetch, "_fetch_trial_rss", side_effect=TimeoutError("private URL")):
            detailed = news.trial_fetch.capture(cfg, now, detailed=True)["sources"][0]
            default = news.trial_fetch.capture(cfg, now)["sources"][0]
        self.assertEqual(detailed["error_kind"], "timeout")
        self.assertIsInstance(detailed["elapsed_ms"], int)
        self.assertNotIn("private URL", str(detailed))
        self.assertNotIn("error_kind", default)

    def test_rate_limiting_is_reported_without_upstream_details(self):
        registry = {"A": {"name": "A", "type": "rss", "section": "test", "hosts": set()}}
        response = news.sources.requests.Response()
        response.status_code = 429
        error = news.sources.requests.HTTPError("private URL", response=response)
        with patch.object(news.trial_fetch, "_fetch_trial_rss", side_effect=error):
            captured = news.trial_fetch.capture(news.capture_config(registry), datetime.fromisoformat(NOW),
                                                detailed=True)
        with closing(news.writer(self.db)) as conn, conn:
            news.ingest(conn, self.registry, captured)
        self.assertEqual(self.health()["recent_runs"][0]["error_kind"], "rate_limited")
        self.assertNotIn("private URL", json.dumps(captured))
        response.status_code = 503
        self.assertEqual(news.trial_fetch._failure_kind(error), "http")

    def test_retry_after_accepts_seconds_and_dates(self):
        now = datetime.fromisoformat(NOW)
        for value, hours in (("7200", 2), ("Mon, 30 Nov 2026 07:00:00 GMT", 3),
                             ("Mon, 30 Nov 2026 03:00:00 GMT", 0), ("0", 0),
                             ("garbage", 6), (None, 6)):
            with self.subTest(value=value):
                self.assertEqual(news.trial_fetch._retry_after(value, now), now + timedelta(hours=hours))

    def test_web_cooldown_persists_and_preserves_other_sources(self):
        primary, mirror = news.trial_fetch._PAIR_60S
        registry = {name: {"name": name, "type": "60s", "section": "国内", "topic": "国内动态", "hosts": set()}
                    for name in (primary, mirror)}
        registry["A"] = {"name": "A", "type": "rss", "section": "国际", **self.registry["A"]}
        start = datetime.fromisoformat(NOW)
        response = news.sources.requests.Response()
        response.status_code = 429
        response.headers["Retry-After"] = "7200"
        limited = news.sources.requests.HTTPError("private upstream response", response=response)

        def collect(at):
            with closing(news.writer(self.db)) as conn:
                retry_until = news.website_retry_until(conn)
                captured = news.trial_fetch.capture(news.capture_config(registry), at, detailed=True,
                                                    respect_60s_retry=True, retry_until=retry_until)
                with conn:
                    news.ingest(conn, registry, captured)
                    news.record_website_retry(conn, captured)
                return {row["name"]: row["status"] for row in captured["sources"]}

        rss_item = article(1, published=datetime.fromisoformat(OLD))
        with patch.dict(news.sources.FETCHERS, {"60s": self._fake_60s_fetch(limited, mirror)}), \
                patch.object(news.trial_fetch, "_fetch_trial_rss", return_value=[rss_item]) as rss:
            self.assertEqual(collect(start), {primary: "failed", mirror: "cooldown", "A": "ok"})
            with closing(news.reader(self.db)) as conn:
                expiry = news.website_retry_until(conn)
                self.assertGreaterEqual(expiry, start + timedelta(hours=2))
            self.assertEqual(collect(start + timedelta(hours=1)),
                             {primary: "cooldown", mirror: "cooldown", "A": "ok"})
            self.assertEqual(collect(expiry), {primary: "ok", mirror: "standby", "A": "ok"})
            self.assertEqual(rss.call_count, 3)
        with closing(news.reader(self.db)) as conn:
            self.assertEqual(news.list_items(conn, registry, {})["total"], 2)
            source = next(row for row in news.catalog(conn, registry)["sources"] if row["key"] == primary)
            self.assertEqual([row["status"] for row in source["recent_runs"]], ["ok", "cooldown", "failed"])
            self.assertEqual(source["consecutive_failures"], 0)

    def _fake_60s_fetch(self, limited, mirror):
        calls = []

        def fetch(source, cfg):
            calls.append(source["name"])
            self.assertNotIn(mirror, calls)
            if len(calls) == 1:
                raise limited
            self.assertEqual(len(calls), 2)
            return [article(2, url="", published=datetime.fromisoformat(OLD))]

        return fetch

    def test_mirror_rate_limit_pauses_only_when_website_opts_in(self):
        primary, mirror = news.trial_fetch._PAIR_60S
        registry = {name: {"name": name, "type": "60s", "section": "国内", "hosts": set()}
                    for name in (primary, mirror)}
        now = datetime.fromisoformat(NOW)
        response = news.sources.requests.Response()
        response.status_code = 429
        limited = news.sources.requests.HTTPError(response=response)
        for website in (False, True):
            calls = []

            def fetch(source, cfg):
                calls.append(source["name"])
                if source["name"] == primary:
                    return [] if website else (_ for _ in ()).throw(limited)
                raise limited

            with patch.dict(news.sources.FETCHERS, {"60s": fetch}):
                captured = news.trial_fetch.capture(news.capture_config(registry), now, detailed=True,
                                                   respect_60s_retry=website)
            self.assertEqual(calls, [primary, mirror])
            self.assertNotIn("retry_until", captured["sources"][0])
            self.assertEqual("retry_until" in captured["sources"][1], website)

    def test_invalid_filters(self):
        for query in ("q=a&q=b", "url=https://example.org", "q=%FF"):
            with self.assertRaises(ValueError):
                news.parse_filters(query)
        for filters in ({"start": "2026-02-30"}, {"start": "2026-02-02", "end": "2026-02-01"},
                        {"cursor": "not-a-cursor"}):
            with self.assertRaises(ValueError):
                self.items(**filters)
