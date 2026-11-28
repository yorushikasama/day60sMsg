import io
import json
import unittest
from contextlib import ExitStack, redirect_stderr
from datetime import datetime, timedelta
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import Mock, patch

import email_builder
import main
import opportunities
import pipeline
import trial_fetch
from sources import CST


NOW = datetime(2026, 11, 28, 9, tzinfo=CST)
SECTION = [{"name": "国际", "items": [{"id": "news-1", "title": "Daily news",
                                        "source": "News desk", "summary": "News summary"}]}]
OPPORTUNITY = {
    "title": 'Permit checklist <pilot> & "notes"',
    "news": "The city released its quarterly permit renewal calendar.",
    "opportunity": "Independent shop owners might pay for a one-page checklist.",
    "assessment": "The dates are public; willingness to pay is unknown.",
    "evidence_refs": [1],
    "evidence_quotes": ["published new deadlines & reminders"],
}
SOURCE = "City bulletin <official>"


def with_evidence(record, url):
    return {**record, "evidence": [{"ref": 1, "quote": record["evidence_quotes"][0],
                                     "source": SOURCE, "url": url}]}


def write_json(path, value):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(value), encoding="utf-8")


def write_snapshot(path, stamp, slug):
    write_json(path, {"version": 1, "observed_at": stamp.isoformat(), "sources": [], "items": [{
        "title": "New permit deadlines", "source": SOURCE,
        "url": f"https://example.org/{slug}", "role": "primary", "link_kind": "original",
        "summary": "The city published new deadlines & reminders for shop permit renewals.",
        "published": stamp.isoformat(), "first_seen_at": stamp.isoformat(),
    }]})


class DailyOpportunityTest(unittest.TestCase):
    def setUp(self):
        stack = ExitStack()
        self.addCleanup(stack.close)
        self.root = Path(stack.enter_context(TemporaryDirectory()))
        self.cache = self.root / "data" / "opportunities.json"
        self.cfg = {"opportunities": {"enabled": True}}
        stack.enter_context(patch.object(pipeline, "BASE_DIR", str(self.root)))
        stack.enter_context(patch.object(pipeline, "datetime", wraps=datetime)).now.return_value = NOW
        self.pool = Mock()
        stack.enter_context(patch.object(pipeline, "curate_from_pool",
                                         return_value=("Intro", SECTION, "Footer tip", self.pool)))
        self.send = stack.enter_context(patch.object(pipeline, "send_email"))
        self.load = stack.enter_context(patch.object(opportunities, "load_cache", wraps=opportunities.load_cache))
        for module, name in ((opportunities, "generate"), (opportunities.llm, "chat_json"),
                             (pipeline.sources, "fetch_all"), (trial_fetch, "capture")):
            stack.enter_context(patch.object(module, name, side_effect=AssertionError(name)))

    def write_cache(self, *records, age=1):
        generated = NOW - timedelta(hours=age)
        write_json(self.cache, {"version": opportunities._CACHE_VERSION, "generated_at": generated.isoformat(),
                                "expires_at": (generated + timedelta(hours=36)).isoformat(),
                                "opportunities": [with_evidence(record, "https://example.org/article")
                                                  for record in records]})

    def assert_news_only(self, cfg):
        pipeline.run_daily(cfg, send_test=True)
        _, _, html_text, plain_text = self.send.call_args.args
        self.assertEqual(html_text, email_builder.build_html(NOW, "Intro", SECTION, "Footer tip"))
        self.assertEqual(plain_text, email_builder.build_plain("Intro", SECTION))

    def test_disabled_ignores_existing_cache_and_leaves_output_unchanged(self):
        self.write_cache(OPPORTUNITY)
        for cfg in ({}, {"opportunities": {"enabled": False}}):
            with self.subTest(cfg=cfg):
                self.assert_news_only(cfg)
        self.load.assert_not_called()

    def test_missing_invalid_and_old_cache_leave_output_unchanged(self):
        self.assert_news_only(self.cfg)
        self.load.assert_called_once_with(self.cache, NOW, max_age_hours=36, same_day=False)
        write_json(self.cache, {"version": 1})
        self.assert_news_only(self.cfg)
        self.write_cache(OPPORTUNITY, age=37)
        self.assert_news_only(self.cfg)
        self.write_cache(OPPORTUNITY, age=2)
        self.assert_news_only({"opportunities": {"enabled": True, "max_age_hours": 1}})

    def test_formal_send_renders_cache_but_downstream_data_is_news_only(self):
        self.write_cache(OPPORTUNITY)
        archive_dir = self.root / "archive"
        archive_dir.mkdir()
        seen = Mock()
        with patch.object(pipeline, "_seen", return_value=seen), \
                patch.object(pipeline.state, "mark_sent"), \
                patch.object(pipeline.archive, "_archive_dir", return_value=archive_dir), \
                patch.object(pipeline.archive, "write_feed") as feed, \
                patch.object(pipeline.push, "push_digest") as push:
            pipeline.run_daily(self.cfg)
        _, _, html_text, plain_text = self.send.call_args.args
        for key, value in OPPORTUNITY.items():
            if isinstance(value, str):
                self.assertIn(value, plain_text, key)
                self.assertIn(email_builder.html.escape(value), html_text, key)
        self.assertNotIn("<pilot>", html_text)
        self.assertIn("[1] City bulletin &lt;official&gt;", html_text)
        self.assertIn("[1] City bulletin <official>", plain_text)
        self.assertIn('href="https://example.org/article"', html_text)
        self.assertIn("https://example.org/article", plain_text)
        for contents in (html_text, plain_text):
            self.assertLess(contents.index("Daily news"), contents.index("消息："))
            self.assertLess(contents.index("消息："), contents.index("机会："))
            self.assertLess(contents.index("机会："), contents.index("初判："))
            self.assertLess(contents.index("初判："), contents.index("由 day60sMsg 自动生成"))
            for old_label in ("机会实验", "72 小时测试", "停止条件"):
                self.assertNotIn(old_label, contents)
        self.assertEqual((archive_dir / "2026-11-28.html").read_text(encoding="utf-8"), html_text)
        archived = json.loads((archive_dir / "2026-11-28.json").read_text(encoding="utf-8"))
        self.assertEqual(archived, {"date": "2026-11-28", "sections": SECTION})
        feed.assert_called_once_with(NOW, SECTION)
        push.assert_called_once_with(self.cfg, SECTION)
        seen.mark_seen.assert_called_once_with(SECTION[0]["items"])
        self.pool.clear.assert_called_once()
        self.load.assert_called_once_with(self.cache, NOW, max_age_hours=36, same_day=True)

    def test_formal_send_skips_a_yesterday_cache_even_within_age_limit(self):
        self.write_cache(OPPORTUNITY, age=10)
        with patch.object(pipeline, "_seen"), patch.object(pipeline.state, "mark_sent"), \
                patch.object(pipeline.archive, "save_archive"), patch.object(pipeline.archive, "write_feed"), \
                patch.object(pipeline.push, "push_digest"):
            pipeline.run_daily(self.cfg)
        self.assertNotIn("消息：", self.send.call_args.args[2])
        self.load.assert_called_once_with(self.cache, NOW, max_age_hours=36, same_day=True)

    def test_preview_reads_configured_cache_and_honors_item_limit_without_sending(self):
        self.cache = self.root / "custom.json"
        self.write_cache(OPPORTUNITY, {**OPPORTUNITY, "title": "Second proposal"}, age=10)
        pipeline.run_daily({"opportunities": {"enabled": True, "cache_path": "custom.json", "max_items": 1}},
                           preview=True)
        rendered = (self.root / "preview" / "preview.html").read_text(encoding="utf-8")
        self.assertIn("Permit checklist", rendered)
        self.assertNotIn("Second proposal", rendered)
        self.send.assert_not_called()

    def test_renderers_include_available_links_and_reject_unsafe_schemes(self):
        url = 'https://example.org/article?first=1&second="value"'
        record = {**OPPORTUNITY, "evidence": [{"ref": 1, "quote": "Quote <one>", "source": SOURCE, "url": url},
                                               {"ref": 2, "quote": "Quote <two>", "source": SOURCE,
                                                "url": "javascript:alert(1)"}]}
        html_text = email_builder.build_html(NOW, "", [], opportunities=[record])
        plain_text = email_builder.build_plain("", [], opportunities=[record])
        self.assertIn(f'href="{email_builder.html.escape(url)}"', html_text)
        self.assertIn(url, plain_text)
        self.assertIn("Quote &lt;two&gt;", html_text)
        self.assertIn("Quote <two>", plain_text)
        self.assertNotIn("javascript:", html_text + plain_text)


class PrepareOpportunityTest(unittest.TestCase):
    def setUp(self):
        stack = ExitStack()
        self.addCleanup(stack.close)
        self.root = Path(stack.enter_context(TemporaryDirectory()))
        self.cache = self.root / "data" / "opportunities.json"
        self.trial_dir = self.root / "preview" / "trial"
        self.now = datetime.now(CST)
        self.cfg = {"opportunities": {"enabled": False}, "llm": {"api_key": "fixture-key"}}
        for module in (pipeline, main.state):
            stack.enter_context(patch.object(module, "BASE_DIR", str(self.root)))
        stack.enter_context(patch.object(main.config, "load_config", return_value=self.cfg))
        self.chat = stack.enter_context(patch.object(opportunities.llm, "chat_json",
                                                     return_value={"opportunities": [OPPORTUNITY]}))
        for module, name in ((trial_fetch, "capture"), (pipeline, "run_daily"), (main.state, "acquire_lock"),
                             (main, "setup_logging"), (main.alerting, "maybe_alert")):
            stack.enter_context(patch.object(module, name, side_effect=AssertionError(name)))

    def test_prepare_uses_latest_real_snapshot_and_writes_cache_while_disabled(self):
        for minutes, prefix, slug in ((15, "", "previous-real"), (10, "", "latest-real"),
                                      (5, "replay-", "replay-fixture")):
            stamp = self.now - timedelta(minutes=minutes)
            write_snapshot(self.trial_dir / f"{prefix}{stamp:%Y%m%d-%H%M%S-%f}" / "snapshot.json", stamp, slug)
        self.assertEqual(main.main(["--prepare-opportunities"]), 0)
        payload = json.loads(self.cache.read_text(encoding="utf-8"))
        self.assertEqual(payload["opportunities"], [with_evidence(OPPORTUNITY, "https://example.org/latest-real")])
        self.assertFalse(self.cfg["opportunities"]["enabled"])
        self.chat.assert_called_once()
        prompt = self.chat.call_args.args[2]
        self.assertIn("https://example.org/latest-real", prompt)
        self.assertNotIn("previous-real", prompt)
        self.assertNotIn("replay-fixture", prompt)

    def test_explicit_snapshot_preview_writes_only_html(self):
        snapshot = self.root / "fixture.json"
        write_snapshot(snapshot, self.now - timedelta(minutes=1), "explicit-fixture")
        args = ["--prepare-opportunities", "--opportunity-snapshot", str(snapshot), "--preview"]
        for cache_exists in (False, True):
            with self.subTest(cache_exists=cache_exists):
                if cache_exists:
                    write_json(self.cache, {"existing": True})
                self.assertEqual(main.main(args), 0)
                preview = self.root / "preview" / "opportunities.html"
                html_text = preview.read_text(encoding="utf-8")
                self.assertIn(email_builder.html.escape(OPPORTUNITY["title"]), html_text)
                self.assertIn('href="https://example.org/explicit-fixture"', html_text)
                self.assertFalse((preview.parent / "preview.html").exists())
                self.assertEqual(self.cache.exists(), cache_exists)
                if cache_exists:
                    self.assertEqual(json.loads(self.cache.read_text(encoding="utf-8")), {"existing": True})
        self.assertEqual(self.chat.call_count, 2)
        self.assertIn("https://example.org/explicit-fixture", self.chat.call_args.args[2])

    def test_prepare_mode_is_exclusive_and_snapshot_requires_it(self):
        incompatible = ("--send", "--send-if-needed", "--send-test", "--crawl", "--weekly", "--status",
                        "--dry-run", "--no-llm", "--preview-trial", "--trial-with-llm")
        cases = [["--prepare-opportunities", flag] for flag in incompatible]
        cases.append(["--opportunity-snapshot", "fixture.json"])
        for args in cases:
            with self.subTest(args=args), redirect_stderr(io.StringIO()), self.assertRaises(SystemExit) as error:
                main.main(args)
            self.assertEqual(error.exception.code, 2)
        self.chat.assert_not_called()


if __name__ == "__main__":
    unittest.main()
