import unittest
from datetime import datetime, timedelta, timezone
from html import escape
from unittest.mock import Mock, call

from requests import RequestException

import trade_uk


ROOT = trade_uk.ROOT
CFG = {"fetch": {"timeout": 3}}
SOURCE = {"name": "UK TRA", "type": "uk_tra", "url": ROOT, "max_bytes": 12345}
NOW = datetime(2026, 9, 9, 9, tzinfo=trade_uk.CST)
_MOBILE = '<span class="govuk-visually-hidden--mobile">{}</span>'


def _cell(label, body):
    return f'<td class="govuk-table__cell">{_MOBILE.format(label)}{body}</td>'


def _link(href, text):
    return f'<a class="govuk-link" href = "{escape(href)}">{text}</a>'


def _case_row(number, title="Glass Containers from China", activity="08 Sep 2026", *,
              completed=False, opened="05 Mar 2026", href=None):
    url = href if href is not None else f"{ROOT}case/{number.lower()}"
    cells = [_cell("No.", _link(url, f" {number} ")), _cell("Case", _link(url, f" {title} ")),
             _cell("Commodity", "Container glass"), _cell("Country", "China"),
             _cell("Type", "Dumping Investigation"),
             _cell("Initiated", f'<span style="display: none;">2026-03-05</span> {opened}'),
             _cell("Closed" if completed else "Updated", activity)]
    if not completed:
        cells.append(_cell("Action", _link(f"{ROOT}case/{number.lower()}/registration-of-interest",
                                           "Register interest")))
    return f'<tr class="govuk-table__row">{"".join(cells)}</tr>'


def _index(active=(), completed=()):
    return f'<table id=active-table><tbody>{"".join(active)}</tbody></table>\n' \
           f'<table id=completed-table><tbody>{"".join(completed)}</tbody></table>'


def _document(href, title, party="Trade Remedies Authority", published="05 Mar 2026", kind="No type provided"):
    cells = [_cell("Submission: ", _link(href, title)), _cell("Party: ", party), _cell("Type: ", kind),
             _cell("Published: ", f'<span style="display: none;">2026-03-05</span> {published}'),
             _cell("No. of files: ", '1 <a href="https://cdn.example/attachment.pdf">Download</a>')]
    return f'<tr class="govuk-table__row">{"".join(cells)}</tr>'


def _case_page(*rows):
    return ('<div class="govuk-tabs__panel govuk-tabs__panel--hidden" id="publicFiles">'
            f'<div class="table-container"><table id=submission-table><tbody>{"".join(rows)}</tbody>'
            '</table></div></div>')


class TRARegisterTest(unittest.TestCase):
    def _download(self, pages):
        calls = []

        def fake(source, cfg, *, official_host):
            self.assertIs(cfg, CFG)
            self.assertEqual(official_host, trade_uk.HOST)
            self.assertEqual({k: v for k, v in source.items() if k != "url"},
                             {k: v for k, v in SOURCE.items() if k != "url"})
            requested = source["url"]
            calls.append(requested)
            self.assertIn(requested, pages, "unexpected network request")
            result = pages[requested]
            if isinstance(result, Exception):
                raise result
            if isinstance(result, tuple):
                html, final_url = result
            else:
                html, final_url = result, requested
            return html.encode(), final_url

        return fake, calls

    def test_real_structure_filters_by_party_and_keeps_publication_day(self):
        case = f"{ROOT}case/ad0087"
        noi = f"{case}/submission/s-0000010842-v0g2"
        pad = f"{case}/submission/1112"
        private = "/case/ad0087/submission/s-0000010109-t7x6"
        page = _case_page(
            _document(noi, "Notice of <strong>Initiation</strong>"),
            _document("/case/ad0087/submission/1112", "Provisional Affirmative Determination (PAD) and Guarantee Recommendation",
                      published="08 Sep 2026", kind="Trade Remedies Authority"),
            _document(private, "Notice of Initiation", "Shandong Pharmaceutical Glass Co., Ltd.",
                      kind="Trade Remedies Authority"),
            _document("/case/ad0087/submission/1113", "Application", "Anonymous"),
            _document("/case/ad0087/submission/1114", "Not official", "Trade Remedies Authority Ltd"),
            _document("/case/ad0087/submission/1115", "Bad date", published="31 Feb 2026"),
            _document("/case/ad0087/submission/1116", "Hidden-only date", published=""),
            _document(noi, "Duplicate"),
        ) + ('<table id=submission-table>' + _document("/case/ad0087/submission/1117", "Outside public files")
             + '</table>')
        fake, calls = self._download({ROOT: _index([_case_row("AD0087")]), case: page})
        items = trade_uk.fetch(SOURCE, CFG, NOW, fake)
        self.assertEqual(calls, [ROOT, case])
        self.assertEqual(items, [{
            "id": "AD0087:1112", "title": "Provisional Affirmative Determination (PAD) and Guarantee Recommendation",
            "url": pad, "summary": "AD0087: Glass Containers from China",
            "published": datetime(2026, 9, 8, tzinfo=trade_uk.CST), "published_precision": "day",
            "case_number": "AD0087",
        }, {
            "id": "AD0087:s-0000010842-v0g2", "title": "Notice of Initiation", "url": noi,
            "summary": "AD0087: Glass Containers from China", "published": datetime(2026, 3, 5, tzinfo=trade_uk.CST),
            "published_precision": "day", "case_number": "AD0087",
        }])
        self.assertEqual(items[0]["published"].isoformat(), "2026-09-08T00:00:00+08:00")

    def test_only_allow_fixed_same_host_case_and_submission_paths(self):
        case = f"{ROOT}case/ad0087"
        bad_case_links = ["http://" + trade_uk.HOST + "/case/ad0001", "//example.com/case/ad0001",
                          f"{ROOT}case/ad0002", f"{ROOT}case/ad0001/registration-of-interest",
                          f"{ROOT}case/ad0001?next=other", f"{ROOT}case/ad0001#publicFiles",
                          f"{ROOT}case/ad0001/../ad0001", f"https://{trade_uk.HOST}.example.com/case/ad0001",
                          f"https://{trade_uk.HOST}:444/case/ad0001", f"https://name@{trade_uk.HOST}/case/ad0001"]
        listing = _index([_case_row("AD0001", href=link) for link in bad_case_links]
                         + [_case_row("AD0087", href="/case/ad0087")])
        paths = ["//example.com/case/ad0087/submission/1112", "/case/ad0002/submission/1112",
                 "/case/ad0087/submission/1112.pdf", "/case/ad0087/submission/1112?download=1",
                 "/case/ad0087/submission/1112/", "/case/ad0087/submission/%3112", "/case/ad0087/submission/../1112",
                 f"http://{trade_uk.HOST}/case/ad0087/submission/1112", f"{ROOT}case/ad0087/submission/1112#file"]
        fake, calls = self._download({ROOT: listing, case: _case_page(*(_document(path, "Fake") for path in paths))})
        self.assertEqual(trade_uk.fetch(SOURCE, CFG, NOW, fake), [])
        self.assertEqual(calls, [ROOT, case])

    def test_reject_invalid_source_and_unexpected_response_url(self):
        case = f"{ROOT}case/ad0087"
        root_page = _index([_case_row("AD0087")])
        fake, calls = self._download({})
        for url in ("https://example.com/", ROOT.replace("https:", "http:"), ROOT + "case/ad0087"):
            with self.subTest(url=url), self.assertRaisesRegex(ValueError, "HTTPS register root"):
                trade_uk.fetch({**SOURCE, "url": url}, CFG, NOW, fake)
        self.assertEqual(calls, [])
        for request, unexpected in ((ROOT, "https://example.com/"), (ROOT, ROOT.replace("https:", "http:")),
                                    (ROOT, case), (case, f"{ROOT}case/ad0088"), (case, case + "?other")):
            with self.subTest(request=request, unexpected=unexpected):
                pages = {ROOT: root_page, case: _case_page()}
                pages[request] = (pages[request], unexpected)
                fake, calls = self._download(pages)
                with self.assertRaisesRegex(ValueError, "response URL"):
                    trade_uk.fetch(SOURCE, CFG, NOW, fake)
                self.assertEqual(calls, [ROOT] if request == ROOT else [ROOT, case])

    def test_case_download_and_parse_failures_keep_documents_from_other_cases(self):
        first, second, third = [f"{ROOT}case/ad{i:04d}" for i in range(1, 4)]
        root = _index([_case_row(f"AD{i:04d}") for i in range(1, 4)])
        network_error = RequestException("test download diagnostic")
        submission = f"{third}/submission/1112"
        fake, calls = self._download({
            ROOT: root, first: network_error,
            second: '<div id="publicFiles">Unexpected layout</div>',
            third: _case_page(_document(submission, "Notice of Initiation")),
        })
        failures = Mock()
        items = trade_uk.fetch(SOURCE, CFG, NOW, fake, on_failure=failures)
        self.assertEqual(calls, [ROOT, first, second, third])
        self.assertEqual([item["url"] for item in items], [submission])
        self.assertEqual(failures.call_count, 2)
        self.assertEqual(failures.call_args_list[0], call(network_error))
        parse_error, = failures.call_args_list[1].args
        self.assertIsInstance(parse_error, ValueError)
        self.assertIn("submission table", str(parse_error))

    def test_valid_empty_submission_table_counts_as_a_success(self):
        first, second = [f"{ROOT}case/ad{i:04d}" for i in range(1, 3)]
        root = _index([_case_row("AD0001"), _case_row("AD0002")])
        error = OSError("test download diagnostic")
        fake, calls = self._download({ROOT: root, first: error, second: _case_page()})
        failures = Mock()
        self.assertEqual(trade_uk.fetch(SOURCE, CFG, NOW, fake, on_failure=failures), [])
        self.assertEqual(calls, [ROOT, first, second])
        failures.assert_called_once_with(error)

    def test_all_selected_cases_fail_without_reporting_partial_failures(self):
        first, second = [f"{ROOT}case/ad{i:04d}" for i in range(1, 3)]
        root = _index([_case_row("AD0001"), _case_row("AD0002")])
        error = RuntimeError("test download diagnostic")
        fake, calls = self._download({ROOT: root, first: error, second: "<html>Maintenance</html>"})
        failures = Mock()
        with self.assertRaises(RuntimeError) as raised:
            trade_uk.fetch(SOURCE, CFG, NOW, fake, on_failure=failures)
        self.assertIs(raised.exception, error)
        self.assertEqual(calls, [ROOT, first, second])
        failures.assert_not_called()

    def test_root_failures_stop_before_case_requests(self):
        for root_page, error_type in ((TimeoutError("test timeout"), TimeoutError),
                                      ("<html>Maintenance</html>", ValueError)):
            with self.subTest(error_type=error_type):
                fake, calls = self._download({ROOT: root_page})
                failures = Mock()
                with self.assertRaises(error_type):
                    trade_uk.fetch(SOURCE, CFG, NOW, fake, on_failure=failures)
                self.assertEqual(calls, [ROOT])
                failures.assert_not_called()
        fake, calls = self._download({ROOT: _index()})
        failures = Mock()
        self.assertEqual(trade_uk.fetch(SOURCE, CFG, NOW, fake, on_failure=failures), [])
        self.assertEqual(calls, [ROOT])
        failures.assert_not_called()

    def test_programming_errors_are_not_treated_as_case_failures(self):
        first, second = [f"{ROOT}case/ad{i:04d}" for i in range(1, 3)]
        root = _index([_case_row("AD0001"), _case_row("AD0002")])
        fake, calls = self._download({ROOT: root, first: KeyError("test bug"), second: _case_page()})
        failures = Mock()
        with self.assertRaises(KeyError):
            trade_uk.fetch(SOURCE, CFG, NOW, fake, on_failure=failures)
        self.assertEqual(calls, [ROOT, first])
        failures.assert_not_called()

    def test_priority_uses_cst_dates_and_rotation_covers_consecutive_hours(self):
        active = [_case_row(f"AD{i:04d}", activity=f"0{i} Sep 2026") for i in range(1, 6)]
        # Renewed priority should come from Updated/Closed, not registration order or Initiated.
        active += [_case_row("AD0006", activity="", opened="07 Sep 2026")]
        old = [f"TD{i:04d}" for i in range(10, 22)]
        completed = [_case_row(n, activity="28 Aug 2025", completed=True) for n in old]
        completed += [_case_row("TD0090", activity="08 Sep 2026", completed=True)]
        root_page = _index(active, completed)
        numbers = [f"AD{i:04d}" for i in range(1, 7)] + old + ["TD0090"]
        pages = {ROOT: root_page, **{f"{ROOT}case/{number.lower()}": _case_page() for number in numbers}}
        expected_priority = ["TD0090", "AD0006", "AD0005", "AD0004"]
        visited = set()
        first, previous = None, None
        for delta in range(4):
            fake, calls = self._download(pages)
            self.assertEqual(trade_uk.fetch(SOURCE, CFG, NOW + timedelta(hours=delta), fake), [])
            self.assertLessEqual(len(calls), 9)
            self.assertEqual(len(calls), len(set(calls)))
            chosen = [url.rsplit("/", 1)[1].upper() for url in calls[1:]]
            self.assertEqual(chosen[:4], expected_priority)
            visited.update(chosen)
            self.assertNotEqual(previous, chosen[4:])
            previous = chosen[4:]
            if delta == 0:
                first = calls
        self.assertEqual(visited, set(numbers))
        for same_hour in (NOW.replace(tzinfo=None), NOW.astimezone(timezone.utc) + timedelta(minutes=30)):
            fake, calls = self._download(pages)
            trade_uk.fetch(SOURCE, CFG, same_hour, fake)
            self.assertEqual(calls, first)


if __name__ == "__main__":
    unittest.main()
