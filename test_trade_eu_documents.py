import json
import unittest
from datetime import datetime, timedelta, timezone
from unittest.mock import patch

import trade_eu_documents as eu


CST = timezone(timedelta(hours=8))
NOW = datetime(2026, 12, 4, 9, 7, tzinfo=timezone.utc)
OJ = "https://eur-lex.europa.eu/legal-content"


def detail_url(case_id):
    return f"https://{eu.EU_HOST}/investigations/api/eucase/details/{case_id}"


def listing(case_id, started=0, **overrides):
    return {"id": case_id, "hasDetailPage": True, "initDate": started, **overrides}


def detail(case_id, *publications, **overrides):
    return {"id": case_id, "caseNumber": "AS689", "shortName": "New battery electric vehicles for passengers",
            "publications": list(publications), **overrides}


def publication(**overrides):
    # Selected fields from the live AS689 TRON detail, with shortened contents.
    return {"casePublicationId": 4838, "caseId": 2684, "typeOfPublication": "Initiation",
            "url": f"{OJ}/EN/TXT/PDF/?uri=OJ:C_202300160",
            "urlTransformed": f"{OJ}/EN/TXT/?uri=OJ:C_202300160",
            "datePublication": 1696370400000, "creaDate": 1696435200000,
            "contents": "Notice of initiation of an anti-subsidy proceeding\nconcerning imports of electric vehicles",
            "fileExtension": None, "publicationOfTypeGuide": False, **overrides}


class TestTronDocuments(unittest.TestCase):
    def run_fetch(self, root, details=None, *, now=NOW, source_overrides=None, final_urls=None, failures=None,
                  revisit_ids=()):
        source = {"url": eu.EU_URL, **(source_overrides or {})}
        cfg = {"fetch": {"timeout": 8}}
        by_url = {eu.EU_URL: root, **{detail_url(i): record for i, record in (details or {}).items()}}
        calls = []
        final_urls = final_urls or {}
        failures = [] if failures is None else failures

        def download(request, options, *, official_host):
            self.assertIs(options, cfg)
            self.assertEqual(official_host, eu.EU_HOST)
            url = request["url"]
            calls.append(url)
            body = by_url[url]
            if isinstance(body, Exception):
                raise body
            return json.dumps(body).encode(), final_urls.get(url, url)

        items = eu.fetch(source, cfg, now, download, on_failure=failures.append, revisit_ids=revisit_ids)
        self.assertEqual(source, {"url": eu.EU_URL, **(source_overrides or {})})
        return items, calls, failures

    def test_original_url_allowlist(self):
        for path in ("/DE/TXT/?uri=OJ:C_202390013", "/FR/TXT/PDF/?uri=OJ:L_202490239"):
            with self.subTest(path=path):
                self.assertEqual(eu.sanitize_document_url(OJ.upper().replace("LEGAL-CONTENT", "legal-content") + path),
                                 OJ + path)
        original = publication()["url"]
        for url in (None, 2684, "N/A", " " + original, original + "\n", original + "#section",
                    original + "&uri=OJ:L_202400785", original + "&download=1", original + ";x=1",
                    original.replace("OJ:", "OJ%3A"), original.replace("C_", "A_"), original + "0",
                    original[:-1], original.replace("202300160", "２０２３００１６０"),
                    original.replace("/EN/", "/XX/"), original.replace("/EN/", "/en/"),
                    original.replace("/TXT/PDF/", "/TXT/../TXT/"), original.replace("/TXT/PDF/", "/TXT/HTML/"),
                    original.replace("https://", "http://"), original[6:],
                    original.replace("eur-lex.europa.eu", "eur-lex.europa.eu:443"),
                    original.replace("eur-lex.europa.eu", "eur-lex.europa.eu.evil.test"),
                    original.replace("eur-lex.europa.eu", "evil.test@eur-lex.europa.eu"),
                    original.replace("eur-lex.europa.eu", "eur-lex.europa.eu\\@evil.test"),
                    "https://eur-lex.europa.eu/eli/reg_impl/2024/785/oj/eng"):
            with self.subTest(url=url):
                self.assertIsNone(eu.sanitize_document_url(url))

    def test_archive_dates_languages_and_case_node_identity(self):
        initiation = publication()
        corrigendum = publication(casePublicationId=4897, typeOfPublication="Corrigendum",
                                 url=f"{OJ}/DE/TXT/PDF/?uri=OJ:C_202390013", datePublication=1698620400000)
        registration = publication(casePublicationId=5171, typeOfPublication="Registration of imports",
                                   url=f"{OJ}/EN/TXT/PDF/?uri=OJ:L_202400785", datePublication=1709679600000)
        details = {
            2684: detail(2684, initiation, corrigendum, registration,
                         publication(casePublicationId=9999, url=initiation["urlTransformed"]),
                         publication(url=initiation["url"].replace("/EN/", "/FI/"))),
            2685: detail(2685, publication(caseId=2685), initiation, caseIdInitiation=2684),
        }
        # Exercise the same Windows fallback used by the list when IANA data is absent.
        with patch("trade_notices._BRUSSELS", None):
            items, calls, failures = self.run_fetch([listing(2685)], details,
                                                    source_overrides={"archive_case_ids": [2684]})
        self.assertEqual(calls, [eu.EU_URL, detail_url(2685), detail_url(2684)])
        self.assertEqual(failures, [])
        self.assertEqual(len({item["id"] for item in items}), 5)
        self.assertEqual([item["published"] for item in items], [
            datetime(2024, 3, 6, tzinfo=CST), datetime(2023, 10, 30, tzinfo=CST),
            *([datetime(2023, 10, 4, tzinfo=CST)] * 3),
        ])
        self.assertEqual([item["case_id"] for item in items if item["url"] == initiation["url"]], [2684, 2685])
        self.assertIn(corrigendum["url"], [item["url"] for item in items])
        self.assertIn(initiation["url"].replace("/EN/", "/FI/"), [item["url"] for item in items])
        self.assertTrue(all(item["published_precision"] == "day" and "\n" not in item["title"] for item in items))
        alternate = publication(url=initiation["urlTransformed"], casePublicationId=9999, contents="Updated title")
        other_items, _, _ = self.run_fetch([listing(2684)], {2684: detail(2684, alternate)})
        self.assertEqual(other_items[0]["id"], next(i["id"] for i in items if i["url"] == initiation["url"]))

    def test_ignores_attachments_transformed_urls_and_invalid_publication_dates(self):
        bad_rows = [None, publication(url="N/A"), publication(url="/investigations/api/eucase/pubs/doc/4838"),
                    publication(url="https://elsewhere.test/"), publication(datePublication=None),
                    publication(datePublication=1696370400001), publication(datePublication=True),
                    publication(caseId=2685), publication(contents=""), publication(fileExtension="pdf"),
                    publication(publicationOfTypeGuide=True), publication(typeOfPublication="Questionnaire for users"),
                    publication(typeOfPublication="Information about Complaint/Request")]
        items, calls, failures = self.run_fetch([listing(2684)], {2684: detail(2684, *bad_rows, publication())})
        self.assertEqual([item["url"] for item in items], [publication()["url"]])
        self.assertEqual(calls, [eu.EU_URL, detail_url(2684)])
        self.assertEqual(failures, [])

    def test_latest_and_hourly_rotation_are_bounded_and_deterministic(self):
        root = [listing(i, i // 2) for i in range(1, 18)]
        root += [listing(18, 100, hasDetailPage=False), listing(2, -1), listing(19, None), listing(True)]
        details = {i: detail(i) for i in (*range(1, 20), 98, 99)}
        source = {"archive_case_ids": ["98", 17, 99, 98]}
        batches = []
        for h in range(4):
            now = NOW + timedelta(hours=h)
            _, calls, _ = self.run_fetch(root, details, now=now, source_overrides=source)
            self.assertLessEqual(len(calls), eu.MAX_DOWNLOADS)
            self.assertEqual(calls[:7], [eu.EU_URL, *map(detail_url, (17, 16, 15, 14, 98, 99))])
            _, again, _ = self.run_fetch(list(reversed(root)), details, now=now.astimezone(CST),
                                        source_overrides=source)
            self.assertEqual(again, calls)
            batches.append(calls[7:])
        self.assertCountEqual([url for batch in batches for url in batch],
                              [detail_url(i) for i in (*range(1, 14), 19)])

    def test_recent_departures_rotate_without_consuming_extra_requests(self):
        root = [listing(i, i, hasDetailPage=i != 10) for i in range(1, 11)]
        archive = [11, 12, 13, 14]
        revisit = [10, 14, 15, 16, 17, 18, 19, 19, True, -1, "20"]
        details = {i: detail(i) for i in range(1, 20)}
        revisited, ongoing = set(), set()
        for hour in range(6):
            _, calls, failures = self.run_fetch(root, details, now=NOW + timedelta(hours=hour),
                                                source_overrides={"archive_case_ids": archive},
                                                revisit_ids=revisit)
            ids = {int(url.rsplit("/", 1)[1]) for url in calls[1:]}
            self.assertEqual(len(calls), 1 + len(ids))
            self.assertLessEqual(len(calls), eu.MAX_DOWNLOADS)
            self.assertNotIn(10, ids)  # Still listed, but has no public details.
            self.assertTrue(set(archive) <= ids)
            self.assertLessEqual(len(ids.intersection(range(15, 20))), 2)
            self.assertEqual(failures, [])
            revisited.update(ids.intersection(range(15, 20)))
            ongoing.update(ids.intersection(range(1, 10)))
        self.assertEqual(revisited, set(range(15, 20)))
        self.assertEqual(ongoing, set(range(1, 10)))

    def test_failed_ongoing_list_does_not_trigger_departure_revisits(self):
        with self.assertRaisesRegex(TimeoutError, "ongoing list"):
            self.run_fetch(TimeoutError("ongoing list"), revisit_ids=[2684])

    def test_report_partial_failures_but_raise_if_all_attempts_fail(self):
        first = TimeoutError("detail timed out")
        other = detail(999)
        items, calls, failures = self.run_fetch([listing(2684), listing(2685), listing(2686)],
                                                {2684: detail(2684), 2685: other, 2686: first})
        self.assertEqual(calls, [eu.EU_URL, detail_url(2686), detail_url(2685), detail_url(2684)])
        self.assertEqual(items, [])
        self.assertIs(failures[0], first)
        self.assertIsInstance(failures[1], ValueError)
        failures.clear()
        with self.assertRaises(TimeoutError) as raised:
            self.run_fetch([listing(2685), listing(2686)], {2685: other, 2686: first}, failures=failures)
        self.assertIs(raised.exception, first)
        self.assertEqual(failures, [])

    def test_partial_failure_returns_other_documents_without_cap(self):
        error = RuntimeError("unexpected official feed status")
        publications = [publication(url=f"{OJ}/EN/TXT/?uri=OJ:C_{202300100 + i}") for i in range(40)]
        root = [listing(2684), listing(2685)]
        items, _, failures = self.run_fetch(root, {2685: error, 2684: detail(2684, *publications)})
        self.assertEqual(len(items), len(publications))
        self.assertEqual(failures, [error])
        with self.assertRaises(KeyError):
            self.run_fetch(root, {2685: KeyError("bug"), 2684: detail(2684)})

    def test_unexpected_response_url_is_rejected(self):
        root = [listing(2684)]
        details = {2684: detail(2684, publication())}
        for url in (detail_url(2684) + "?redirect=1", detail_url(2685), "https://other.test/detail"):
            with self.subTest(url=url), self.assertRaisesRegex(ValueError, "Unexpected official listing URL"):
                self.run_fetch(root, details, final_urls={detail_url(2684): url})
        with self.assertRaisesRegex(ValueError, "Unexpected official listing URL"):
            self.run_fetch(root, details, final_urls={eu.EU_URL: eu.EU_URL + "?"})

    def test_configuration_is_bounded_and_cannot_supply_urls(self):
        for source in ({"url": detail_url(2684)}, {"url": eu.EU_URL, "archive_case_ids": [detail_url(2684)]},
                       {"url": eu.EU_URL, "archive_case_ids": [True]},
                       {"url": eu.EU_URL, "archive_case_ids": list(range(1, eu.MAX_ARCHIVE_CASES + 2))}):
            with self.subTest(source=source), self.assertRaises(ValueError):
                eu.fetch(source, {}, NOW, lambda *a, **kw: self.fail("unexpected request"), on_failure=self.fail)
        self.assertEqual(self.run_fetch([]), ([], [eu.EU_URL], []))


if __name__ == "__main__":
    unittest.main()
