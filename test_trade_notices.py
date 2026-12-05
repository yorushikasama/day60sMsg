"""Offline regression tests based on the official TRON and MOFCOM listings."""

import json
import unittest
from datetime import datetime, timezone
from unittest.mock import Mock, call, patch

from requests import RequestException

import trade_notices as trade


def _case(case_id, number, name, start, **extra):
    return {
        "id": case_id, "caseNumber": number, "shortName": name, "initDate": start,
        "parentId": case_id, "hasDetailPage": True, **extra,
    }


_ANNUAL = "https://www.mofcom.gov.cn/zcfb/blgg/gg/2026/index.html"
_CURRENT_ANNUAL = _ANNUAL.replace("/2026/", "/2027/")
_ROLLOVER = datetime(2026, 12, 31, 16, tzinfo=timezone.utc)


def _article(article_id, year=2026):
    return f"/zcfb/blgg/gg/{year}/art/{year}/art_{article_id}.html"


def _notice(href, title, date):
    return f'<div><a href="{href}" class="ediAssetsTextCon">{title}</a>&ensp;{date}</div>'


class TradeNoticeTests(unittest.TestCase):
    def _fetch(self, fetch, host, listing, body):
        source = {"url": listing}
        cfg = {"fetch": {"timeout": 7}}
        download = Mock(return_value=(body, listing))
        result = fetch(source, cfg, download)
        download.assert_called_once_with(source, cfg, official_host=host)
        return result

    def test_tron_single_case_and_independent_reviews_keep_their_own_urls(self):
        cases = [
            _case(2928, "AD769", "Trimethylolpropane ", 1796338800000,
                  caseType="Initial Investigation",
                  caseCountries=[{"countryName": "People's Republic of China"}]),
            _case(2933, "R883", "New battery electric vehicles for passengers",
                  1796079600000, parentId=2684, caseType="Accelerated review"),
            _case(2934, "R884", "New battery electric vehicles for passengers",
                  1796079600000, parentId=2684),
            _case(2912, "AD763", "Furfuryl alcohol", 1792101600000),
            _case(2839, "RF75/41-46-47-52", "Ductile pipes", 1773097200000,
                  parentId=2112, hasDetailPage=False),
            _case(2638, "RF84-02", "Refund only", 1667516400000, hasDetailPage=False),
        ]
        rows = self._fetch(trade.fetch_eu, trade.EU_HOST, trade.EU_URL, json.dumps(cases).encode())
        self.assertEqual([r["case_number"] for r in rows], ["AD769", "R883", "R884", "AD763"])
        self.assertEqual(len({r["id"] for r in rows}), 4)
        self.assertEqual([r["url"].split("/investigations/")[1] for r in rows],
                         [f"case-view?caseId={case_id}" for case_id in (2928, 2933, 2934, 2912)])
        self.assertTrue(all(trade.sanitize_eu_url(r["url"]) == r["url"] for r in rows))
        self.assertEqual(rows[0]["title"], "Trimethylolpropane (Case No. AD769)")
        self.assertEqual(rows[0]["summary"], "Initial Investigation | People's Republic of China")
        self.assertEqual([r["published"].isoformat() for r in rows], [
            "2026-12-04T00:00:00+08:00", "2026-12-01T00:00:00+08:00",
            "2026-12-01T00:00:00+08:00", "2026-10-16T00:00:00+08:00",
        ])
        self.assertTrue(all(r["published_precision"] == "day" for r in rows))

    def test_tron_without_tzdata_at_both_dst_transitions(self):
        # Midnight on a transition Sunday still uses the previous day's offset.
        with patch.object(trade, "_BRUSSELS", None):
            for utc, expected in [
                ("2026-03-28T23:00:00", "2026-03-29"),
                ("2026-03-29T22:00:00", "2026-03-30"),
                ("2026-10-24T22:00:00", "2026-10-25"),
                ("2026-10-25T23:00:00", "2026-10-26"),
            ]:
                with self.subTest(utc=utc):
                    ms = int(datetime.fromisoformat(utc).replace(tzinfo=timezone.utc).timestamp()) * 1000
                    self.assertEqual(trade._eu_day(ms).isoformat(), expected + "T00:00:00+08:00")
            self.assertIsNone(trade._eu_day(1792101600000 + 3_600_000))
            self.assertIsNone(trade._eu_day(1792101600000 + 1))
            self.assertIsNone(trade._eu_day(True))
            self.assertIsNone(trade._eu_day(0))

    def test_mofcom_uses_notice_rows_date_and_original_document_id(self):
        first = "907c242bfdb8426c8ebf17351cf3621e"
        second = "a1a2e9cab0a04f079f319161bc86178a"
        notices = [
            _notice(_article(first), "<span>商务部公告2026年第62号</span>&nbsp;聚苯硫醚反倾销裁定", "<span>2026-11-30</span>"),
            _notice(_article(second), "商务部公告2026年第56号 乙叉降冰片烯反倾销立案调查", "2026-11-06"),
            _notice(_article("1" * 32), "公布2027年货物出口配额总量", "2026-10-29"),
            _notice(_article("2" * 32), "进口牛肉保障措施", ""),
            _notice(_article("3" * 32), "进口牛肉保障措施", "2026-02-30"),
            _notice(_article("4" * 32), "进口牛肉保障措施", "更新于 2026-11-30"),
            _notice("https://example.org" + _article("5" * 32), "反补贴调查", "2026-11-27"),
            _notice("/file/questionnaire.pdf", "反倾销调查附件", "2026-11-30"),
        ]
        hidden = _notice(_article("6" * 32), "反倾销调查", "2026-11-30")
        html = f'<div>{"".join(notices)}</div><template>{hidden}</template>'
        rows = self._fetch(trade.fetch_mofcom, trade.MOFCOM_HOST, _ANNUAL,
                           html.encode("utf-8-sig"))
        self.assertEqual([r["id"] for r in rows], [f"mofcom-gg:{doc}" for doc in (first, second)])
        self.assertEqual(rows[0]["title"], "商务部公告2026年第62号 聚苯硫醚反倾销裁定")
        self.assertEqual(rows[0]["published"].isoformat(), "2026-11-30T00:00:00+08:00")
        self.assertEqual(rows[0]["url"], f"https://{trade.MOFCOM_HOST}{_article(first)}")
        self.assertTrue(all(r["summary"] == "" and r["published_precision"] == "day" for r in rows))
        self.assertTrue(all("case_number" not in r for r in rows))

    def test_mofcom_rollover_window_uses_beijing_dates_without_mutating_source(self):
        source = {"url": trade.MOFCOM_URL, "max_bytes": 60000}
        cfg = {"fetch": {"timeout": 7}}
        current_body = _notice(_article("a" * 32, 2027), "Unrelated", "2027-01-01").encode()
        prior_body = _notice(_article("b" * 32), "Unrelated", "2026-12-31").encode()
        for clock, urls in (
            ("2026-12-31T15:59:59+00:00", [_ANNUAL]),  # Dec 31 in Beijing
            ("2026-12-31T16:00:00+00:00", [_CURRENT_ANNUAL, _ANNUAL]),  # Jan 1
            ("2027-01-07T15:59:59+00:00", [_CURRENT_ANNUAL, _ANNUAL]),  # Jan 7
            ("2027-01-07T16:00:00+00:00", [_CURRENT_ANNUAL]),  # Jan 8
        ):
            with self.subTest(clock=clock):
                bodies = {_CURRENT_ANNUAL: current_body, _ANNUAL: prior_body}
                download = Mock(side_effect=[(bodies[url], url) for url in urls])
                failures = Mock()
                self.assertEqual(trade.fetch_mofcom(source, cfg, download, now=datetime.fromisoformat(clock),
                                                    on_failure=failures), [])
                self.assertEqual(download.call_args_list, [
                    call({**source, "url": url}, cfg, official_host=trade.MOFCOM_HOST) for url in urls
                ])
                failures.assert_not_called()
                self.assertEqual(source, {"url": trade.MOFCOM_URL, "max_bytes": 60000})

    def test_mofcom_explicit_year_only_fetches_requested_listing_during_rollover(self):
        source = {"url": _ANNUAL}
        body = _notice(_article("a" * 32), "Unrelated", "2026-12-31").encode()
        download = Mock(return_value=(body, _ANNUAL))
        self.assertEqual(trade.fetch_mofcom(source, {}, download, now=_ROLLOVER), [])
        download.assert_called_once_with(source, {}, official_host=trade.MOFCOM_HOST)
        self.assertIs(download.call_args.args[0], source)

    def test_mofcom_deduplicates_stable_ids_across_and_within_listings(self):
        shared = "a" * 32
        prior = "b" * 32
        current_body = (
            _notice(_article(shared, 2027), "2027年反倾销调查", "2027-01-01")
            + _notice(_article(shared, 2027), "反倾销调查重复条目", "2027-01-01")
        ).encode()
        prior_body = (
            _notice(_article(shared), "反倾销调查重复条目", "2026-12-31")
            + _notice(_article(prior), "2026年反补贴调查", "2026-12-30")
        ).encode()
        download = Mock(side_effect=[(current_body, _CURRENT_ANNUAL), (prior_body, _ANNUAL)])
        rows = trade.fetch_mofcom({"url": trade.MOFCOM_URL}, {}, download, now=_ROLLOVER)
        self.assertEqual([row["id"] for row in rows], [f"mofcom-gg:{shared}", f"mofcom-gg:{prior}"])
        self.assertEqual(rows[0]["url"], f"https://{trade.MOFCOM_HOST}{_article(shared, 2027)}")
        self.assertEqual(rows[0]["title"], "2027年反倾销调查")

    def test_mofcom_keeps_the_other_listing_after_download_or_parse_failure(self):
        network_error = RequestException("test download diagnostic")
        current_body = _notice(_article("a" * 32, 2027), "反倾销调查", "2027-01-01").encode()
        prior_body = _notice(_article("b" * 32), "反补贴调查", "2026-12-31").encode()
        cfg = {}
        for outcomes, article_id, error_type in (
            ([network_error, (prior_body, _ANNUAL)], "b", RequestException),
            ([(current_body, _CURRENT_ANNUAL), (b"<html>Maintenance</html>", _ANNUAL)], "a", ValueError),
        ):
            with self.subTest(error_type=error_type):
                download = Mock(side_effect=outcomes)
                failures = Mock()
                rows = trade.fetch_mofcom({"url": trade.MOFCOM_URL}, cfg, download, now=_ROLLOVER,
                                          on_failure=failures)
                self.assertEqual([row["id"] for row in rows], [f"mofcom-gg:{article_id * 32}"])
                self.assertEqual(download.call_args_list, [
                    call({"url": url}, cfg, official_host=trade.MOFCOM_HOST) for url in (_CURRENT_ANNUAL, _ANNUAL)
                ])
                failures.assert_called_once()
                error, = failures.call_args.args
                self.assertIsInstance(error, error_type)
                if error_type is RequestException:
                    self.assertIs(error, network_error)

    def test_mofcom_raises_when_all_selected_listings_fail(self):
        for url, count in ((trade.MOFCOM_URL, 2), (_ANNUAL, 1)):
            with self.subTest(url=url):
                error = TimeoutError("test timeout")
                download = Mock(side_effect=[error, (b"<html>Maintenance</html>", _ANNUAL)])
                failures = Mock()
                with self.assertRaises(TimeoutError) as raised:
                    trade.fetch_mofcom({"url": url}, {}, download, now=_ROLLOVER, on_failure=failures)
                self.assertIs(raised.exception, error)
                self.assertEqual(download.call_count, count)
                failures.assert_not_called()

    def test_mofcom_does_not_swallow_programming_errors(self):
        download = Mock(side_effect=TypeError("test bug"))
        failures = Mock()
        with self.assertRaises(TypeError):
            trade.fetch_mofcom({"url": trade.MOFCOM_URL}, {}, download, now=_ROLLOVER, on_failure=failures)
        self.assertEqual(download.call_count, 1)
        failures.assert_not_called()

    def test_detail_url_allowlists(self):
        valid = f"https://{trade.MOFCOM_HOST}{_article('907c242bfdb8426c8ebf17351cf3621e')}"
        self.assertEqual(trade.sanitize_mofcom_url(valid), valid)
        for url in [
            _ANNUAL, valid + "?", valid + "?redirect=https://example.org", valid + "#fragment", valid + "\n",
            valid.replace("https:", "http:"), valid.replace(trade.MOFCOM_HOST, trade.MOFCOM_HOST + ".example.org"),
            valid.replace(trade.MOFCOM_HOST, "user@" + trade.MOFCOM_HOST),
            valid.replace(trade.MOFCOM_HOST, trade.MOFCOM_HOST + ":443"),
            valid.replace("/art/", "/art/../art/"), valid.replace(".html", ".pdf"),
        ]:
            with self.subTest(url=url):
                self.assertEqual(trade.sanitize_mofcom_url(url), "")
        eu = f"https://{trade.EU_HOST}{trade.EU_CASE_PATH}?caseId=2928"
        self.assertEqual(trade.sanitize_eu_url(eu), eu)
        self.assertEqual(trade.sanitize_eu_url(eu + "&caseId=2933"), "")
        self.assertEqual(trade.sanitize_eu_url(eu.replace("case-view", "case-history")), "")
        self.assertEqual(trade.sanitize_eu_url(eu.replace("case-view", "notice")), "")

    def test_listing_drift_is_not_silently_accepted(self):
        for fetch, listing, invalid_body in [
            (trade.fetch_eu, trade.EU_URL, b'{"results": []}'),
            (trade.fetch_mofcom, _ANNUAL, b"<html><title>Maintenance</title></html>"),
        ]:
            with self.subTest(listing=listing):
                with self.assertRaisesRegex(ValueError, "Unexpected official listing URL"):
                    fetch({"url": listing}, {}, Mock(return_value=(b"", listing + "/other")))
                with self.assertRaises(ValueError):
                    fetch({"url": listing}, {}, Mock(return_value=(invalid_body, listing)))


if __name__ == "__main__":
    unittest.main()
