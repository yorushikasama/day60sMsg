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

    def test_structure_drift_is_failed_not_empty(self):
        for source, markup in (
            (YICAI, '<a class="f-db" href="/news/123.html"><h2>Moved headline</h2></a>'),
            (PBC, '<td><div class="newslist_style"><a istitle="true" href="123/index.html">Moved title</a></div></td>'),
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
