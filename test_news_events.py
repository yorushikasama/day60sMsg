import json
import sqlite3
import tempfile
import threading
import unittest
from contextlib import closing
from http.server import ThreadingHTTPServer
from pathlib import Path
from urllib.error import HTTPError
from urllib.parse import urlencode
from urllib.request import ProxyHandler, build_opener

import news_events as events
import news_feed as news


SOURCES = {"A": ("贸易救济", {"example.org"}), "B": ("贸易救济", {"example.org"}),
           "C": ("货币政策", {"example.org"}), "D": ("自动驾驶", {"example.org"})}
REGISTRY = {key: {"name": key, "type": "rss", "topic": topic, "hosts": hosts}
            for key, (topic, hosts) in SOURCES.items()}
REGISTRY["A"]["case_authority"] = REGISTRY["B"]["case_authority"] = "authority-one"
REGISTRY["C"].update(case_authority="authority-two", topic="贸易救济")


def item(id_, title, key="A", day="2026-11-30", url=None, precision="day", first_seen=None, kind="original"):
    return {"id": id_, "title": title, "source_key": key,
            "published": f"{day}T00:00:00+08:00" if day else None,
            "date_precision": precision if day else "unknown",
            "first_seen": first_seen or f"{day or '2026-11-30'}T12:00:00+08:00",
            "url": url if url is not None else f"https://example.org/{id_}.html",
            "link_kind": "missing" if url == "" else kind}


class EventIndexTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.db = Path(self.tmp.name) / "catalog.sqlite3"
        with closing(news.writer(self.db)):
            pass

    def build(self, rows, registry=REGISTRY):
        with closing(news.writer(self.db)) as conn, conn:
            for row in rows:
                conn.execute("""INSERT OR IGNORE INTO items
                    (id,title,source_key,source,published,date_precision,first_seen,last_seen,sort_at,display_day,url,link_kind,case_number)
                    VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)""",
                    (row["id"], row["title"], row["source_key"], row.get("source") or row["source_key"],
                     row["published"],
                     row["date_precision"], row["first_seen"], row["first_seen"],
                     row["published"] or row["first_seen"], (row["published"] or row["first_seen"])[:10],
                     row["url"], row["link_kind"], row.get("case_number")))
            return events.rebuild(conn, registry, public_link=news.public_link)

    def listing(self, **kwargs):
        with closing(news.reader(self.db)) as conn:
            return events.list_events(conn, **kwargs)

    def detail(self, event_id):
        with closing(news.reader(self.db)) as conn:
            return events.get_event(conn, event_id)

    def request_events(self):
        server = ThreadingHTTPServer(("127.0.0.1", 0), news.handler_for(self.db, REGISTRY, Path("web")))
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        self.addCleanup(thread.join, 5)
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)
        opener = build_opener(ProxyHandler({}))

        def request(**query):
            url = f"http://127.0.0.1:{server.server_port}/api/events?{urlencode(query)}"
            with opener.open(url, timeout=5) as response:
                return json.load(response)

        return request

    def test_explicit_case_numbers_namespaced_and_staged(self):
        self.build([
            item(1, "关于启动反倾销调查的公告（案号：2026-01-A）", "A"),
            item(2, "反倾销调查初裁公告，案号 2026-01-A", "B", day="2026-12-02"),
            item(3, "关于启动反倾销调查的公告（案号：2026-01-B）", "A", day="2026-12-01"),
            item(4, "另一主管机构公布初裁，案号 2026-01-A", "C", day="2026-12-02"),
        ])
        listing = self.listing()
        self.assertEqual(listing["total"], 1)
        event = self.detail(listing["events"][0]["id"])
        self.assertEqual(event["kind"], "case")
        self.assertEqual([row["id"] for row in event["items"]], ["1", "2"])
        self.assertEqual(events.stage_of(event["items"][0]["title"]), "立案")
        self.assertEqual(events.stage_of(event["items"][1]["title"]), "初裁")

    def test_case_needs_two_distinct_official_documents(self):
        def member(id_, key, title, **kwargs):
            return {**item(id_, title, key, **kwargs), "case_number": "ad0087"}

        shared = "https://example.org/first"
        rows = [member(1, "A", "Notice of initiation", url=shared),
                member(2, "B", "Duplicate notice", url=shared),
                member(3, "A", "Aggregation only", kind="aggregator"),
                member(4, "C", "Different issuing authority"),
                member(5, "B", "Inconsistent identifier (Case No. AD0088)")]
        self.build(rows)
        self.assertEqual(self.listing()["total"], 0)
        self.build(rows + [member(6, "B", "Provisional determination", day="2026-12-01")])
        listing = self.listing()
        self.assertEqual(listing["total"], 1)
        event_id = listing["events"][0]["id"]
        self.assertEqual(event_id, events._event_id("case", ["authority-one", "AD0087"]))
        self.assertEqual(listing["events"][0]["title"], "AD0087 · Provisional determination")
        members = self.detail(event_id)["items"]
        self.assertEqual([(r["id"], r["title"]) for r in members],
                         [("1", "Notice of initiation"), ("6", "Provisional determination")])

    def test_headline_is_the_latest_and_most_descriptive_document(self):
        def member(id_, title, day):
            return {**item(id_, title, "A", day=day), "case_number": "AD0076"}

        self.build([member(1, "Notice of Initiation", "2025-12-19"),
                    member(2, "Older submission", "2026-10-05"),
                    member(3, "Case Timeline", "2026-12-04"),
                    member(4, "Statement of Essential Facts", "2026-12-04")])
        event = self.listing()["events"][0]
        self.assertEqual((event["title"], event["first_day"], event["last_day"], event["item_count"]),
                         ("AD0076 · Statement of Essential Facts", "2025-12-19", "2026-12-04", 4))

    def test_public_api_serves_only_case_and_remedy_groups(self):
        title = "国务院关税税则委员会公布对部分进口商品加征关税"
        self.build([
            item(1, "关于启动反倾销调查的公告（案号：2026-01-A）", "A"),
            item(2, "反倾销调查初裁公告，案号 2026-01-A", "B", day="2026-12-02"),
            item(3, "Certain Paper Plates From the People's Republic of China: Final Results", "A", day="2026-12-03"),
            item(4, "Certain Paper Plates From the People's Republic of China: Preliminary Determination", "A",
                 day="2026-12-04"),
            item(5, title, "A", day="2026-12-05"),
            item(6, title, "B", day="2026-12-05"),
        ])
        self.assertEqual(self.listing()["total"], 3)
        hidden = self.detail(self.listing()["events"][0]["id"])
        self.assertEqual(hidden["kind"], "same_day")
        with closing(news.reader(self.db)) as conn:
            public = news.event_response(conn, REGISTRY, {})
            self.assertEqual(public["total"], 2)
            self.assertEqual([(row["kind"], row["title"]) for row in public["events"]], [
                ("remedy", "Certain Paper Plates From the People's Republic of China: Preliminary Determination"),
                ("case", "反倾销调查初裁公告，案号 2026-01-A")])
            self.assertEqual(news.event_response(conn, REGISTRY, {"kind": "case"})["total"], 1)
            self.assertEqual(news.event_response(conn, REGISTRY, {"kind": "remedy"})["total"], 1)
            self.assertEqual(news.event_response(conn, REGISTRY,
                                                 {"id": public["events"][1]["id"]})["item_count"], 2)
            self.assertIsNone(news.event_response(conn, REGISTRY, {"id": hidden["id"]}))
            for query in ({"kind": "same_day"}, {"kind": "bogus"}):
                with self.assertRaises(ValueError):
                    news.event_response(conn, REGISTRY, query)
        request = self.request_events()
        self.assertEqual([row["kind"] for row in request(kind="remedy")["events"]], ["remedy"])
        for query, code in (({"kind": "same_day"}, 400), ({"id": hidden["id"]}, 404)):
            with self.assertRaises(HTTPError) as caught:
                request(**query)
            with caught.exception as error:
                self.assertEqual(error.code, code)

    def test_rebuild_uses_current_link_policy_and_canonical_urls(self):
        rows = [item(1, "Initiation (Case No. AD0087)", url="https://example.org/notice?ref=old"),
                item(2, "Reposted (Case No. AD0087)", url="https://example.org/notice?ref=new"),
                item(3, "Invalid (Case No. AD0087)", url="https://offsite.example/notice")]
        self.build(rows)
        self.assertEqual(self.listing()["total"], 0)
        self.build([item(4, "Determination (Case No. AD0087)", "B")])
        event = self.listing()["events"][0]
        self.assertEqual(event["item_count"], 2)
        registry = {**REGISTRY, "B": {**REGISTRY["B"], "hosts": set()}}
        with closing(news.reader(self.db)) as conn:
            self.assertEqual(news.event_response(conn, REGISTRY, {})["total"], 1)
            self.assertEqual(news.event_response(conn, registry, {}),
                             {"events": [], "total": 0, "next_cursor": None})
            self.assertIsNone(news.event_response(conn, registry, {"id": event["id"]}))
            self.assertEqual(news.list_items(conn, registry, {})["total"], 4)
        self.build([], registry)
        self.assertEqual(self.listing()["total"], 0)
        with closing(news.reader(self.db)) as conn:
            self.assertTrue(events.index_is_current(conn, registry))
            self.assertEqual(conn.execute("SELECT count(*) FROM items").fetchone()[0], 4)

    def test_eu_translations_are_one_document_per_case(self):
        registry = news.load_registry(news.ROOT / "news_sources.yaml")
        key = next(name for name, source in registry.items() if source["type"] == "eu_trade_documents")

        def publication(id_, lang, number):
            return {**item(id_, f"Notice {id_}", key, url=(
                f"https://eur-lex.europa.eu/legal-content/{lang}/TXT/?uri=OJ:{number}")),
                "case_number": "AS689"}

        translations = [publication(1, "EN", "C_202300160"), publication(2, "FR", "C_202300160")]
        self.build(translations, registry)
        self.assertEqual(self.listing()["total"], 0)
        self.build(translations + [publication(3, "EN", "L_202402754")], registry)
        self.assertEqual(self.listing()["events"][0]["item_count"], 2)

    def test_bond_tenors_and_daily_duplicates_do_not_merge(self):
        self.build([
            item(1, "中国人民银行发行 2026 年第五期中央银行票据（五年期）", "A", url="https://example.org/5y"),
            item(2, "中国人民银行发行 2026 年第二期中央银行票据（两年期）", "A", day="2026-11-29", url="https://example.org/2y"),
            item(3, "香港金融管理局公布外汇基金票据投标结果", "B", day="2026-11-26", url="https://example.org/hk26"),
            item(4, "香港金融管理局公布外汇基金票据投标结果", "B", day="2026-11-27", url="https://example.org/hk27"),
        ])
        self.assertEqual(self.listing()["total"], 0)

    def test_same_day_cross_source_only_with_distinct_originals(self):
        title = "国务院关税税则委员会公布对部分进口商品加征关税"
        self.build([
            item(1, title, "A"),
            item(2, title, "B"),
            item(3, title, "B", url="https://example.org/dup", day="2026-12-01"),
            item(4, "新闻公报", "A", day="2026-12-01", url="https://example.org/p1"),
            item(5, "新闻公报", "B", day="2026-12-01", url="https://example.org/p2"),
        ])
        listing = self.listing()
        self.assertEqual(listing["total"], 1)
        event = self.detail(listing["events"][0]["id"])
        self.assertEqual(event["kind"], "same_day")
        self.assertEqual({row["id"] for row in event["items"]}, {"1", "2"})

    def test_same_source_or_url_alone_is_not_an_event(self):
        title = "欧盟委员会就对华电动汽车反补贴措施发布实施条例"
        self.build([
            item(1, title, "A"),
            item(2, title, "A", url="https://example.org/other"),
            item(3, title, "B", url="https://example.org/1.html"),
        ])
        self.assertEqual(self.listing()["total"], 0)

    def test_one_outlet_reported_twice_is_not_two_publishers(self):
        title = "Anthropic denies that Claude is trained to sabotage work"
        rows = [item(1, title, "A")]
        rows[0]["source"] = "TechCrunch"
        other = item(2, title, "B", url="https://example.org/other")
        other["source"] = "TechCrunch"
        self.build(rows + [other])
        self.assertEqual(self.listing()["total"], 0)
        # Distinct outlets with distinct originals do form an event.
        third = item(3, title, "B", url="https://example.org/third")
        third["source"] = "The Verge"
        self.build(rows + [other, third])
        self.assertEqual(self.listing()["total"], 1)

    def test_aggregator_hits_alone_never_corroborate(self):
        # One wire story syndicated to many local sites: same title, same day,
        # many "sources", but every link is an aggregator pointer.
        title = "Anthropic begins trading in the biggest IPO on record"
        registry = {**REGISTRY, "G": {"type": "gnews", "topic": "贸易救济", "hosts": {"news.google.com"}}}
        rows = [{**item(index, title, "G", url=f"https://news.google.com/rss/articles/CBM{index}",
                        kind="aggregator"), "source": f"Outlet {index}"}
                for index in range(1, 6)]
        self.assertTrue(all(news.public_link(row["url"], registry["G"]) for row in rows))
        originals = [item(9, title, "A", url="https://example.org/a.html"),
                     item(10, title, "B", url="https://example.org/b.html")]
        self.build(rows, registry)
        self.assertEqual(self.listing()["total"], 0)
        self.build(originals[:1], registry)
        self.assertEqual(self.listing()["total"], 0)
        self.build(originals[1:], registry)
        self.assertEqual(self.listing()["total"], 1)

    def test_ids_are_stable_and_rebuild_is_atomic(self):
        rows = [item(1, "关于对进口钢铝产品发起保障措施调查的公告（案号：SG-2026-7）", "A"),
                item(2, "保障措施调查听证通知（案号：SG-2026-7）", "B", day="2026-12-01")]
        self.build(rows)
        first = self.listing()["events"][0]["id"]
        self.build(rows)
        second = self.listing()["events"][0]["id"]
        self.assertEqual(first, second)
        # A rebuild that fails midway must leave the previous index intact.
        with closing(news.writer(self.db)) as conn:
            conn.execute("CREATE TRIGGER fail_insert BEFORE INSERT ON events BEGIN SELECT RAISE(ABORT, 'x'); END")
            with self.assertRaises(sqlite3.DatabaseError):
                events.rebuild(conn, REGISTRY, public_link=news.public_link)
        self.assertEqual(self.listing()["events"][0]["id"], first)

    def test_missing_publication_day_is_not_used_for_same_day_rule(self):
        title = "美国联邦储备委员会宣布调整联邦基金利率目标区间"
        self.build([item(1, title, "A", day=None), item(2, title, "B", day=None)])
        self.assertEqual(self.listing()["total"], 0)

    def test_listing_pagination_and_unknown_event(self):
        rows = []
        # Distinct labelled numbers in one topic; same originating publisher.
        for index in range(25):
            rows.append(item(index * 2, f"关于贸易救济案件的立案公告（案号：TR-2026-{index:03d}）", "A",
                             day=f"2026-11-{index % 28 + 1:02d}"))
            rows.append(item(index * 2 + 1, f"贸易救济案件初裁公告（案号：TR-2026-{index:03d}）", "B",
                             day=f"2026-11-{index % 28 + 1:02d}"))
        self.build(rows)
        request = self.request_events()
        page = request()
        self.assertEqual(page["total"], 25)
        self.assertEqual(len(page["events"]), 20)
        tail = request(cursor=page["next_cursor"])
        self.assertEqual(tail["total"], 25)
        self.assertEqual(len(tail["events"]), 5)
        self.assertIsNone(tail["next_cursor"])
        ids = [event["id"] for event in page["events"] + tail["events"]]
        self.assertEqual(len(set(ids)), 25)
        detail = request(id=ids[0])
        self.assertEqual(detail["item_count"], 2)
        self.assertEqual([row["stage"] for row in detail["items"]], ["立案", "初裁"])
        self.assertTrue(all(row["url"].startswith("https://example.org/") for row in detail["items"]))
        with self.assertRaises(HTTPError) as caught:
            request(cursor="broken")
        with caught.exception as error:
            self.assertEqual(error.code, 400)

    def test_api_is_empty_not_an_error_before_index_exists(self):
        request = self.request_events()
        self.assertEqual(request(), {"events": [], "total": 0, "next_cursor": None})
        with self.assertRaises(HTTPError) as caught:
            request(id="case-missing")
        with caught.exception as error:
            self.assertEqual(error.code, 404)

    def test_trade_remedy_product_and_origin_only_in_case_topics(self):
        self.build([
            item(1, "Certain Paper Plates From the People's Republic of China: Final Results", "A"),
            item(2, "Certain Paper Plates from the People's Republic of China: Preliminary Determination", "A",
                 day="2026-12-01"),
            # Same product, different origin: a different case.
            item(3, "Certain Paper Plates From India: Final Results", "A"),
            # Same shape in an unrelated topic must not group.
            item(4, "Widgets From Somewhere: A Feature Story", "D"),
            item(5, "Widgets From Somewhere: Another Feature Story", "D"),
        ])
        listing = self.listing()
        self.assertEqual(listing["total"], 1)
        event = self.detail(listing["events"][0]["id"])
        self.assertEqual(event["kind"], "remedy")
        self.assertEqual(event["title"],
                         "Certain Paper Plates from the People's Republic of China: Preliminary Determination")
        self.assertEqual({row["id"] for row in event["items"]}, {"1", "2"})
        self.assertEqual(events.subject_of("Certain Paper Plates From China: Final Results"),
                         ("paper plates", "china"))
        self.assertIsNone(events.subject_of("TRA proposes new anti-dumping measure on boom lifts"))

    def test_case_number_parsing_is_explicit_only(self):
        self.assertEqual(events.case_number("反倾销调查（案号：AD-2026-15）"), "AD-2026-15")
        self.assertEqual(events.case_number("Case No. DOT-OST-2026-0001: Notice"), "DOT-OST-2026-0001")
        for text in ("2026 年第 5 号公告", "2026-11-30 新闻发布", "关于编号 12345 的说明"):
            self.assertIsNone(events.case_number(text))


if __name__ == "__main__":
    unittest.main()
