import unittest
from datetime import datetime, timedelta
from unittest.mock import patch

import trial_fetch
from sources import CST

NOW = datetime(2026, 11, 27, 21, tzinfo=CST)
YICAI = {"name": "Yicai", "type": "yicai_news_html", "section": "domestic",
         "url": "https://www.yicai.com/news/"}
PBC = {"name": "PBC", "type": "pbc_news_html", "section": "domestic", "role": "primary",
       "url": "https://www.pbc.gov.cn/goutongjiaoliu/113456/113469/index.html"}
PBC_DIR = PBC["url"].removesuffix("index.html")
MOFCOM = {"name": "MOFCOM", "type": "mofcom_policy_html", "section": "domestic", "role": "primary",
          "url": "https://wms.mofcom.gov.cn/zcfb/index.html"}
NDRC = {"name": "NDRC", "type": "ndrc_notices_html", "section": "domestic", "role": "primary",
        "url": "https://www.ndrc.gov.cn/xwdt/tzgg/"}
BOJ = {"name": "Bank of Japan", "type": "rss", "section": "international", "role": "primary",
       "url": "https://www.boj.or.jp/en/rss/whatsnew.xml"}
MOFCOM_POLICY = "wmzc/art/2026/art_f053f73974fb41e59156215c7b49d117.html"
MOFCOM_MANAGEMENT = "/zcfb/wmgl/art/2026/art_9823a241bff442cea855b026dafbe04d.html"
NDRC_NOTICE = "./202611/t20261103_1408561.html"


def yicai_card(href, title, summary="", css="f-db"):
    return f'''<a target="_blank" href="{href}" class="{css}">
          <div class="m-list m-list-1 f-cb">
            <div class="lef"><img src="//imgcdn.yicai.com/listing.jpg"></div>
            <div class="common"><h2>{title}</h2><p>{summary}</p>
              <div class="author"><div class="rightspan"><span>26&#20998;&#38047;&#21069;</span></div></div>
            </div>
          </div>
        </a>'''


def pbc_cell(href, title, date="", title_flag="true"):
    return f'''<tr><td width="15"></td><td height="22" align="left">
          <font class="newslist_style"><a istitle="{title_flag}" href="{href}">{title}</a></font>{date}
        </td></tr>'''


class TrialSourceTests(unittest.TestCase):
    def capture(self, source, markup, *, base=None, now=NOW, previous=None):
        cfg = {"fetch": {"window_hours": 24}, "trial": {"sources_extra": [source]}}
        download = (markup.encode("utf-8"), base or source["url"])
        with patch.object(trial_fetch, "_download_feed", return_value=download) as downloader, \
                patch.object(trial_fetch.sources.requests, "get") as get:
            batch = trial_fetch.capture(cfg, now, previous)
        downloader.assert_called_once()
        get.assert_not_called()
        return batch

    def test_yicai_extracts_only_per_card_excerpts_and_uses_first_observation(self):
        markup = '<div id="newslist">' + "".join([
            yicai_card("/news/123.html#top", "Rates &amp; output", "Policy <em>details</em><br> &lt;3%."),
            yicai_card("456.html", "Undated with no excerpt"),
            yicai_card("/topic/123/", "Promoted topic", "Not an article"),
            yicai_card("/news/", "Listing navigation"),
            yicai_card("/news/789.html", "Unrelated link", css="not-f-db"),
            yicai_card("//www.yicai.com.example.org/news/789.html", "Off-site article"),
            yicai_card("https://reader@www.yicai.com/news/789.html", "Credentialed link"),
            '<a class="f-db" href="/news/789.html">Header link</a>',
            '<template>' + yicai_card("/news/789.html", "Hidden template card") + '</template>',
        ]) + '</div>'
        batch = self.capture(YICAI, markup)
        a, b = batch["items"]
        self.assertEqual([a["url"], b["url"]],
                         ["https://www.yicai.com/news/123.html", "https://www.yicai.com/news/456.html"])
        self.assertEqual(a["title"], "Rates & output")
        self.assertEqual(a["summary"], "Policy details <3%.")
        self.assertEqual(b["summary"], "")
        for item in (a, b):
            self.assertEqual(item["link_kind"], "original")
            self.assertIsNone(item["published"])
            self.assertNotIn("published_precision", item)
            self.assertEqual(item["first_seen_at"], NOW.isoformat())
        [diagnostic] = batch["sources"]
        self.assertEqual((diagnostic["status"], diagnostic["evidence"], diagnostic["undated"]), ("ok", 1, 2))
        later = self.capture(YICAI, markup, now=NOW + timedelta(days=2), previous=batch)
        self.assertEqual(later["sources"][0]["fresh"], 0)
        self.assertEqual(later["items"][0]["first_seen_at"], NOW.isoformat())

    def test_pbc_uses_only_same_cell_dates_and_preserves_day_precision(self):
        date = '<span class="date hui12">2026-11-26</span>'
        markup = '<table>' + "".join([
            pbc_cell("123/index.html", "Official <b>statement</b>", date),
            pbc_cell("/goutongjiaoliu/113456/113469/456/index.html", "No same-cell date"),
            f"<tr><td>{date}</td></tr>",
            pbc_cell("789/index.html", "Invalid date", '<span class="hui12">2026-02-30</span>'),
            pbc_cell("index1.html", "Pagination", date),
            pbc_cell("//example.org/goutongjiaoliu/113456/113469/123/index.html", "External", date),
            pbc_cell("/other/123/index.html", "Another section", date),
            pbc_cell("100/index.html", "Unmarked title", date, title_flag="false"),
            '<tr><td><a href="222/index.html" istitle="true">Navigation</a></td></tr>',
        ]) + '</table>'
        batch = self.capture(PBC, markup)
        dated, missing, invalid = batch["items"]
        self.assertEqual([item["url"] for item in batch["items"]],
                         [PBC_DIR + f"{n}/index.html" for n in (123, 456, 789)])
        self.assertEqual(dated["title"], "Official statement")
        self.assertEqual(dated["published"], "2026-11-26T00:00:00+08:00")
        self.assertEqual(dated["published_precision"], "day")
        for item in (missing, invalid):
            self.assertIsNone(item["published"])
            self.assertNotIn("published_precision", item)
        self.assertTrue(all(item["summary"] == "" for item in batch["items"]))
        [diagnostic] = batch["sources"]
        self.assertEqual((diagnostic["status"], diagnostic["evidence"], diagnostic["undated"]), ("ok", 0, 2))

    def test_boj_rss_uses_only_the_item_pubdate(self):
        markup = '''<?xml version="1.0" encoding="UTF-8"?>
        <rss version="2.0"><channel><title>Bank of Japan</title>
          <item><title>Economic Activity, Prices, and Monetary Policy in Japan</title>
            <description></description><pubDate>Thu, 26 Nov 2026 10:00:00 +0900</pubDate>
            <link>http://www.boj.or.jp/en/about/press/koen_2026/ko261126a.htm</link></item>
          <item><title>November 26, 2026 update</title>
            <link>http://www.boj.or.jp/en/about/press/koen_2026/ko261126b.htm</link></item>
        </channel></rss>'''
        batch = self.capture(BOJ, markup)
        dated, undated = batch["items"]
        self.assertEqual(dated["published"], "2026-11-26T09:00:00+08:00")
        self.assertNotIn("published_precision", dated)
        self.assertIsNone(undated["published"])
        self.assertTrue(all(i["summary"] == "" and i["link_kind"] == "original" for i in batch["items"]))
        self.assertEqual(batch["sources"][0]["undated"], 1)

    def test_trial_rss_preserves_day_precision_summary_and_safe_links(self):
        markup = '''<rss version="2.0"><channel><title>Development Bank</title>
          <pubDate>Fri, 27 Nov 2026 12:15:00 +0800</pubDate>
          <item><title>New water management program</title>
            <description>Financing was approved for improvements in water management.</description>
            <pubDate>2026-11-27</pubDate>
            <link>https://www.adb.org/news/water-program</link></item>
          <item><title>Missing item date</title><link>javascript:alert(1)</link></item>
        </channel></rss>'''
        source = {**BOJ, "name": "ADB", "url": "https://feeds.feedburner.com/adb_news"}
        dated, undated = self.capture(source, markup)["items"]
        self.assertEqual(dated["published"], "2026-11-27T00:00:00+08:00")
        self.assertEqual(dated["published_precision"], "day")
        self.assertEqual(dated["summary"], "Financing was approved for improvements in water management.")
        self.assertEqual(dated["url"], "https://www.adb.org/news/water-program")
        self.assertIsNone(undated["published"])
        self.assertEqual(undated["url"], "")

    def test_mofcom_parses_policy_and_management_lists_without_inference(self):
        markup = f'''<section class="listCon">
          <ul class="bjgList_01">
            <li><a href="{MOFCOM_POLICY}#top">Trade <em>policy</em> &amp; measures</a>
              <span>\n2026-11-26\n</span></li>
            <li><a href="wmzc/index.html">Navigation</a><span>2026-11-25</span></li>
          </ul>
          <ul class="bjgList_01">
            <li><a href="{MOFCOM_MANAGEMENT}">Management rules 2026-11-27</a>
              <p>2026-11-27 is not a date field or an excerpt.</p></li>
            <li><span>2026-11-24</span></li>
          </ul>
          <ul class="txtList_02">
            <li><a href="{MOFCOM_MANAGEMENT}">Sidebar</a><span>2026-11-27</span></li>
          </ul>
        </section>'''
        batch = self.capture(MOFCOM, markup)
        policy, management = batch["items"]
        self.assertEqual(policy["url"], "https://wms.mofcom.gov.cn/zcfb/" + MOFCOM_POLICY)
        self.assertEqual(policy["title"], "Trade policy & measures")
        self.assertEqual(policy["published"], "2026-11-26T00:00:00+08:00")
        self.assertEqual(policy["published_precision"], "day")
        self.assertEqual(management["url"], "https://wms.mofcom.gov.cn" + MOFCOM_MANAGEMENT)
        self.assertIsNone(management["published"])
        self.assertNotIn("published_precision", management)
        self.assertTrue(all(i["summary"] == "" and i["role"] == "primary" for i in batch["items"]))

    def test_ndrc_takes_date_from_its_own_notice_not_the_url(self):
        markup = f'''<ul class="u-list">
          <li><a href="{NDRC_NOTICE}">Conservation plan</a><span>2026/11/04</span></li>
          <li><a href="./202611/t20261125_1409000.html">No date</a>
            <div><span>2026/11/25</span></div></li>
          <li><a href="./202611/t20261126_1409001.html">Wrong format</a><span>2026-11-26</span></li>
          <li><a href="./202611/t20261126_1409002.html">Invalid date</a><span>2026/02/30</span></li>
          <li><a href="./202611/t20261126_1409003.html">Ambiguous date</a>
            <span>2026/11/26</span><span>2026/11/27</span></li>
        </ul>'''
        batch = self.capture(NDRC, markup)
        dated, *undated = batch["items"]
        self.assertEqual(dated["url"], NDRC["url"] + NDRC_NOTICE[2:])
        self.assertEqual(dated["published"], "2026-11-04T00:00:00+08:00")
        self.assertEqual(dated["published_precision"], "day")
        self.assertEqual(len(undated), 4)
        for item in undated:
            self.assertIsNone(item["published"])
            self.assertNotIn("published_precision", item)
        self.assertTrue(all(i["summary"] == "" for i in batch["items"]))

    def test_new_html_sources_reject_unsafe_or_out_of_section_links(self):
        for source, css, path in (
            (MOFCOM, "bjgList_01", "/zcfb/" + MOFCOM_POLICY),
            (NDRC, "u-list", "/xwdt/tzgg/" + NDRC_NOTICE[2:]),
        ):
            host = source["url"].split("/")[2]
            urls = [path, path + "x", "/other" + path, "index.html",
                    f"//{host}.example.org{path}", f"https://reader@{host}{path}",
                    f"https://{host}:8443{path}", f"javascript:{path}"]
            markup = f'<ul class="{css}">' + "".join(
                f'<li><a href="{url}">Notice {i}</a></li>' for i, url in enumerate(urls)
            ) + '</ul>'
            with self.subTest(source=source["name"]):
                batch = self.capture(source, markup)
                self.assertEqual([i["url"] for i in batch["items"]], [f"https://{host}{path}"])
                for base in (source["url"].replace(host, f"{host}:8443"),
                             source["url"].replace("https:", "http:")):
                    self.assertEqual(self.capture(source, markup, base=base)["sources"][0]["status"], "failed")

    def test_structure_drift_is_failed_not_empty(self):
        for source, markup in (
            (YICAI, '<a class="f-db" href="/news/123.html"><h2>Moved headline</h2></a>'),
            (PBC, '<td><div class="newslist_style"><a istitle="true" href="123/index.html">Moved title</a></div></td>'),
            (MOFCOM, f'<ul class="other"><li><a href="{MOFCOM_POLICY}">Moved title</a></li></ul>'),
            (NDRC, f'<ul class="other"><li><a href="{NDRC_NOTICE}">Moved title</a></li></ul>'),
        ):
            with self.subTest(source=source["name"]):
                with patch.object(trial_fetch, "_download_feed", return_value=(markup.encode(), source["url"])):
                    with self.assertRaisesRegex(RuntimeError, "No recognized article rows"):
                        trial_fetch._fetch_news_listing(source, {})
                batch = self.capture(source, markup)
                self.assertEqual(batch["items"], [])
                self.assertEqual(batch["sources"][0]["status"], "failed")

    def test_unexpected_listing_host_is_failed(self):
        batch = self.capture(YICAI, yicai_card("https://www.yicai.com/news/123.html", "Valid-looking card"),
                             base="https://example.org/news/")
        self.assertEqual(batch["items"], [])
        self.assertEqual(batch["sources"][0]["status"], "failed")


if __name__ == "__main__":
    unittest.main()
