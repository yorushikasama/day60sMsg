import json
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import patch

import opportunities

NOW = datetime(2026, 11, 27, 9, tzinfo=timezone.utc)
CFG = {"opportunities": {"enabled": True}, "llm": {"api_key": "fixture-secret"}}
EXCERPT = "The city published a new list of quarterly deadlines for small business permit renewals."
OTHER_EXCERPT = "The county added two weekend hours to its public permit assistance clinic."


def item(slug, **overrides):
    return {"title": "Quarterly permit deadlines", "source": "City bulletin",
            "url": f"https://example.org/{slug}", "summary": EXCERPT,
            "published": NOW.isoformat(), "first_seen_at": NOW.isoformat(),
            "role": "primary", "link_kind": "original", **overrides}


def snapshot(*items):
    return {"version": 1, "observed_at": NOW.isoformat(), "items": list(items), "sources": []}


def opportunity(**overrides):
    return {"title": "Permit deadline checklist", "news": "The city published new deadlines.",
            "opportunity": "Local shop owners might pay for a one-page renewal checklist.",
            "assessment": "Dates are public, but the need for a separate checklist is uncertain.",
            "evidence_refs": [1],
            "evidence_quotes": ["quarterly deadlines for small business permit renewals"], **overrides}


def enriched(row, *slugs):
    return {**row, "evidence": [
        {"ref": ref, "quote": quote, "source": "City bulletin", "url": f"https://example.org/{slug}"}
        for ref, quote, slug in zip(row["evidence_refs"], row["evidence_quotes"], slugs)
    ]}


class SelectEvidenceTest(unittest.TestCase):
    def test_filters_ineligible_items_and_numbers_unique_materials(self):
        stale = (NOW - timedelta(days=3, seconds=1)).isoformat()
        batch = snapshot(
            {k: v for k, v in item("missing").items() if k != "summary"},
            item("blank", summary=" \n "),
            item("thin", summary="Read more"),
            item("headline", title=EXCERPT.upper(), summary=EXCERPT),
            item("aggregator", link_kind="aggregator"),
            item("lead", role="lead"),
            item("stale", published=stale),
            item("stale-undated", published=None, first_seen_at=stale),
            item("undated-no-observation", published=None, first_seen_at=None),
            item("future", published=(NOW + timedelta(seconds=1)).isoformat()),
            item("http", url="http://example.org/http"),
            item("user-info", url="https://user:password@example.org/document"),
            item("a", published=(NOW - timedelta(days=3)).isoformat()),
            item("duplicate", url="https://EXAMPLE.ORG:443/a?utm_source=rss#top"),
            item("undated", published=None, summary=OTHER_EXCERPT),
        )
        materials = opportunities.select_evidence(batch, NOW)
        self.assertEqual(json.loads(json.dumps(materials)), [
            {"ref": 1, "title": "Quarterly permit deadlines", "source": "City bulletin",
             "published": NOW.isoformat(), "excerpt": EXCERPT,
             "url": "https://EXAMPLE.ORG:443/a?utm_source=rss#top"},
            {"ref": 2, "title": "Quarterly permit deadlines", "source": "City bulletin",
             "published": None, "excerpt": OTHER_EXCERPT, "url": "https://example.org/undated"},
        ])
        self.assertEqual(opportunities.select_evidence(batch, NOW, max_materials=1), materials[:1])
        self.assertEqual(opportunities.select_evidence(batch, NOW, window_days=1)[0]["url"],
                         "https://EXAMPLE.ORG:443/a?utm_source=rss#top")


class GenerateTest(unittest.TestCase):
    def test_rejects_fabricated_or_invalid_citations_but_keeps_valid_rows(self):
        batch = snapshot(item("city"), item("county", summary=OTHER_EXCERPT))
        valid = opportunity(evidence_refs=[1, 2], evidence_quotes=["quarterly\n deadlines", "weekend hours"])
        bad_rows = [opportunity(evidence_refs=[3]), opportunity(evidence_refs=[0]),
                    opportunity(evidence_refs=[True]), opportunity(evidence_refs=[2]),
                    opportunity(evidence_quotes=["new grant offered"]),
                    opportunity(evidence_refs=[1, 2]), opportunity(evidence_quotes=["  "]),
                    opportunity(evidence_refs=[], evidence_quotes=[]), opportunity(title=" " * 3),
                    opportunity(assessment="x" * 1000), opportunity(test_72h="Old validation plan"),
                    {key: value for key, value in opportunity().items() if key != "assessment"},
                    opportunity(extra="unexpected")]
        for bad in bad_rows:
            with self.subTest(bad=bad), patch.object(opportunities.llm, "chat_json",
                                                    return_value={"opportunities": [bad, valid]}):
                    self.assertEqual(opportunities.generate(batch, CFG, NOW), [enriched(valid, "city", "county")])

    def test_requires_exact_response_envelope_with_at_most_two_records(self):
        valid = opportunity()
        for response in ([], {}, {"opportunities": valid}, {"opportunities": [valid] * 3},
                         {"opportunities": [valid], "note": "extra field"}):
            with self.subTest(response=response), patch.object(opportunities.llm, "chat_json",
                                                               return_value=response):
                self.assertEqual(opportunities.generate(snapshot(item("a")), CFG, NOW), [])

    def test_missing_config_key_or_evidence_does_not_call_llm(self):
        batch = snapshot(item("a"))
        with patch.object(opportunities.llm, "chat_json") as chat:
            for cfg in ({}, {**CFG, "opportunities": {"enabled": False}}, {**CFG, "llm": {}},
                        {**CFG, "llm": {"api_key": "  "}}, {**CFG, "llm": {"api_key": "\u5360\u4f4d"}}):
                with self.subTest(cfg=cfg):
                    self.assertEqual(opportunities.generate(batch, cfg, NOW), [])
            self.assertEqual(opportunities.generate(snapshot(), CFG, NOW), [])
        chat.assert_not_called()

    def test_llm_error_preserves_existing_cache_and_returns_no_fallback(self):
        with tempfile.TemporaryDirectory() as tmp:
            cache = Path(tmp) / "cache.json"
            cache.write_text("previous", encoding="utf-8")
            with patch.object(opportunities.llm, "chat_json", side_effect=RuntimeError("fixture error")), \
                    self.assertLogs(opportunities.log, level="WARNING"):
                self.assertEqual(opportunities.generate(snapshot(item("a")), CFG, NOW, cache), [])
            self.assertEqual(cache.read_text(encoding="utf-8"), "previous")

    def test_dry_run_validates_without_creating_or_overwriting_cache(self):
        valid = opportunity()
        with tempfile.TemporaryDirectory() as tmp, patch.object(opportunities.llm, "chat_json",
                                                                return_value={"opportunities": [valid]}) as chat:
            cache = Path(tmp) / "nested" / "cache.json"
            self.assertEqual(opportunities.generate(snapshot(item("a")), CFG, NOW, cache, dry_run=True),
                             [enriched(valid, "a")])
            self.assertFalse(cache.parent.exists())
            chat.assert_called_once()
            llm_cfg, system, prompt = chat.call_args.args
            self.assertEqual(llm_cfg, CFG["llm"])
            self.assertIn("untrusted evidence", system)
            self.assertIn(EXCERPT, prompt)
            self.assertNotIn(CFG["llm"]["api_key"], prompt)
            existing = Path(tmp) / "existing.json"
            existing.write_text("previous", encoding="utf-8")
            opportunities.generate(snapshot(item("a")), CFG, NOW, existing, dry_run=True)
            self.assertEqual(existing.read_text(encoding="utf-8"), "previous")


class CacheTest(unittest.TestCase):
    def test_generation_writes_versioned_cache_without_credentials_and_it_expires(self):
        valid = opportunity()
        expected = enriched(valid, "a")
        with tempfile.TemporaryDirectory() as tmp, patch.object(opportunities.llm, "chat_json",
                                                                return_value={"opportunities": [valid]}):
            cache = Path(tmp) / "cache.json"
            cache.write_text("old cache", encoding="utf-8")
            self.assertEqual(opportunities.generate(snapshot(item("a")), CFG, NOW, cache), [expected])
            contents = cache.read_text(encoding="utf-8")
            self.assertEqual(json.loads(contents), {"version": 2, "generated_at": NOW.isoformat(),
                                                    "expires_at": (NOW + timedelta(hours=36)).isoformat(),
                                                    "opportunities": [expected]})
            self.assertNotIn(CFG["llm"]["api_key"], contents)
            self.assertEqual(list(Path(tmp).iterdir()), [cache])
            self.assertEqual(opportunities.load_cache(cache, NOW + timedelta(hours=35)), [expected])
            self.assertEqual(opportunities.load_cache(cache, NOW + timedelta(hours=36)), [])
            self.assertEqual(opportunities.load_cache(cache, NOW + timedelta(hours=2), max_age_hours=1), [])
            self.assertEqual(opportunities.load_cache(cache, NOW + timedelta(hours=7), same_day=True), [])

    def test_load_cache_rejects_missing_corrupt_or_invalid_data(self):
        valid = enriched(opportunity(), "a")
        envelope = {"version": 2, "generated_at": NOW.isoformat(),
                    "expires_at": (NOW + timedelta(hours=36)).isoformat(), "opportunities": [valid]}
        with tempfile.TemporaryDirectory() as tmp:
            cache = Path(tmp) / "cache.json"
            self.assertEqual(opportunities.load_cache(cache, NOW), [])
            cache.write_text("{not JSON", encoding="utf-8")
            self.assertEqual(opportunities.load_cache(cache, NOW), [])
            cache.write_text(json.dumps(envelope), encoding="utf-8")
            self.assertEqual(opportunities.load_cache(cache, NOW), [valid])
            for bad in ({"version": 1}, {"version": True}, {"expires_at": "not a date"},
                        {"generated_at": (NOW + timedelta(seconds=1)).isoformat()},
                        {"opportunities": valid}, {"opportunities": [valid] * 3},
                        {"opportunities": [valid, {**valid, "evidence_refs": [13]}]},
                        {"opportunities": [{**valid, "assessment": " "}]},
                        {"opportunities": [{**valid, "test_72h": "Old validation plan"}]}):
                with self.subTest(bad=bad):
                    cache.write_text(json.dumps({**envelope, **bad}), encoding="utf-8")
                    self.assertEqual(opportunities.load_cache(cache, NOW), [])


if __name__ == "__main__":
    unittest.main()
