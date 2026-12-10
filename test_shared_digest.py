import io
import json
import sys
import unittest
from contextlib import ExitStack, closing, redirect_stdout
from datetime import datetime, timedelta, timezone
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

import yaml

import main
import news_feed as news
import pipeline
import sources
import state
import store
from sources import CST


NOW = datetime(2026, 12, 8, 9, tzinfo=CST)
CUTOFF = NOW - timedelta(minutes=10) + timedelta(microseconds=123456)
START = NOW - timedelta(hours=48)
PREVIOUS = NOW - timedelta(days=1, minutes=10)


def iso(stamp):
    return stamp.astimezone(timezone.utc).isoformat().replace("+00:00", "Z")


def article(slug, *, title=None, first_seen=CUTOFF, published=None, **extra):
    return {"id": slug, "catalog_id": f"stable-{slug}", "source_key": "Registry-only feed",
            "source": "Displayed publisher", "section": "国际", "title": title or slug,
            "summary": "Article synopsis", "url": f"https://example.test/{slug}",
            "first_seen": iso(first_seen) if isinstance(first_seen, datetime) else first_seen,
            "published": iso(published) if published else None,
            **extra}


class SharedSourceRegistryTest(unittest.TestCase):
    # 邮件与共享清单的有意端点差异（含理由），其余启用源必须逐字段一致。
    ENDPOINT_CHANGES = {
        # BBC 邮件侧仍是 HTTP 旧地址；共享采集统一走 HTTPS。
        "BBC World": ("http://feeds.bbci.co.uk/news/world/rss.xml", "https://feeds.bbci.co.uk/news/world/rss.xml"),
        # OpenAI 迁移到 /news/rss.xml；旧 blog 地址在共享库中已实测可用。
        "OpenAI 官方博客": ("https://openai.com/blog/rss.xml", "https://openai.com/news/rss.xml"),
    }
    # 部署主机被上游持续 403（2026-11-24 起），重新加入前必须先实测可用。
    BLOCKED_ON_SERVER = {"The Guardian World"}

    def test_default_public_mail_sources_are_present_in_the_shared_registry(self):
        registry = news.load_registry(news.ROOT / "news_sources.yaml")
        mail = yaml.safe_load((news.ROOT / "config.yaml").read_text(encoding="utf-8"))
        for source in mail["sources"]:
            name = source["name"]
            if not source.get("enabled", True):
                continue
            self.assertNotIn(name, self.BLOCKED_ON_SERVER)
            with self.subTest(source=name):
                self.assertIn(name, registry)
                shared = registry[name]
                self.assertEqual(source["type"], shared["type"])
                self.assertEqual(source.get("query"), shared.get("query"))
                self.assertEqual(source["section"], shared["section"])
                if name in self.ENDPOINT_CHANGES:
                    self.assertEqual((source["url"], shared["url"]), self.ENDPOINT_CHANGES[name])
                else:
                    self.assertEqual(source["url"], shared["url"])
                if source["type"] == "rss":
                    self.assertIs(shared.get("legacy_rss_id"), True)
        self.assertNotIn("X·OpenAI", registry)


class SharedDigestTest(unittest.TestCase):
    def setUp(self):
        stack = ExitStack()
        self.addCleanup(stack.close)
        self.root = Path(stack.enter_context(TemporaryDirectory()))
        self.snapshot = self.root / "shared.json"
        self.marker = self.root / "data" / "last_sent.json"
        self.seen = self.root / "data" / "seen.json"
        self.pool = self.root / "data" / "pool.json"
        self.cfg = {"catalog": {"candidates_path": "shared.json"},
                    "budget": {"国际": 10, "国内": 10},
                    "fetch": {"window_hours": 48, "max_per_source": 8}, "sources": []}
        for module in (pipeline, state):
            stack.enter_context(patch.object(module, "BASE_DIR", str(self.root)))
        self.clocks = [stack.enter_context(patch.object(m, "datetime", wraps=datetime))
                       for m in (pipeline, state, sources, store)]
        self.set_clock(NOW)
        self.fetch = stack.enter_context(patch.object(sources, "fetch_all", side_effect=AssertionError("fetch")))
        self.send = stack.enter_context(patch.object(pipeline, "send_email"))
        self.archive = stack.enter_context(patch.object(pipeline.archive, "save_archive"))
        self.feed = stack.enter_context(patch.object(pipeline.archive, "write_feed"))
        self.push = stack.enter_context(patch.object(pipeline.push, "push_digest"))


    def set_clock(self, now):
        for clock in self.clocks:
            clock.now.side_effect = lambda tz=None: now.astimezone(tz) if tz else now.replace(tzinfo=None)

    def write_json(self, path, data):
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps(data), encoding="utf-8")

    def write_snapshot(self, *items, cutoff=CUTOFF, coverage=START, **extra):
        self.write_json(self.snapshot, {"version": 1, "cutoff": iso(cutoff), "coverage_start": iso(coverage),
                                        "items": items, **extra})

    def prior_marker(self):
        return {"date": "2026-12-07", "at": PREVIOUS.isoformat(), "catalog_cutoff": iso(PREVIOUS)}

    def test_preview_and_test_send_read_same_snapshot_without_writes_or_fetch(self):
        self.cfg["llm"] = {"api_key": "unused-fixture-key"}
        self.write_snapshot(article("Registry-only article"), tip="Collector footer")
        self.write_json(self.marker, self.prior_marker())
        self.write_json(self.seen, {"old-legacy-id": PREVIOUS.isoformat()})
        self.write_json(self.pool, {"sentinel": True})
        watched = (self.snapshot, self.marker, self.seen, self.pool)
        before = [p.read_bytes() for p in watched]
        with patch.object(pipeline.llm, "_chat", side_effect=AssertionError("model")) as chat:
            pipeline.run_daily(self.cfg, preview=True)
            self.send.assert_not_called()
            pipeline.run_daily(self.cfg, send_test=True, no_llm=True)
            chat.assert_not_called()
        preview = (self.root / "preview" / "preview.html").read_text(encoding="utf-8")
        self.assertIn("Registry-only article", preview)
        self.assertIn("Collector footer", preview)
        self.assertEqual(preview, self.send.call_args.args[2])
        self.assertEqual(before, [p.read_bytes() for p in watched])
        for mock in (self.fetch, self.archive, self.feed, self.push):
            mock.assert_not_called()

    def test_first_run_includes_upper_boundary_and_preserves_freshness_and_dedup(self):
        self.write_json(self.marker, {"date": "2026-12-07", "at": PREVIOUS.isoformat()})
        self.write_json(self.seen, {"records": {"legacy-seen": PREVIOUS.isoformat()}, "titles": {
            "alreadycovered": {"date": "2026-12-07", "raw": "Already covered"}}})
        self.cfg["fetch"]["max_per_source"] = 2
        self.write_snapshot(
            article("lower", first_seen=START),
            article("upper", title="Upper edge", published=CUTOFF),
            article("future", first_seen=CUTOFF + timedelta(microseconds=1)),
            article("stale", published=START - timedelta(microseconds=1)),
            article("legacy-seen"), article("near-dupe", title="Already covered!", source_key="Other"),
            article("freshness-boundary", published=START, source_key="Other"),
            article("second", published=CUTOFF - timedelta(minutes=1)),
            article("over-source-cap"),
            article("hidden-mirror", catalog_id="stable-upper", source_key="Mirror"),
            article("new-story", title="New undated story", source_key="Mirror"),
        )
        pipeline.run_daily(self.cfg, no_llm=True)
        archived = self.archive.call_args.args[1]
        self.assertEqual({it["id"] for s in archived for it in s["items"]},
                         {"upper", "second", "freshness-boundary", "new-story"})
        self.assertEqual(state.catalog_cutoff(), CUTOFF)
        self.assertTrue(state.sent_today())
        records = json.loads(self.seen.read_text(encoding="utf-8"))["records"]
        self.assertTrue({"upper", "catalog:stable-upper", "legacy-seen"} <= records.keys())
        self.fetch.assert_not_called()

    def test_prior_success_bound_failure_retry_and_same_day_protection(self):
        self.write_json(self.marker, self.prior_marker())
        self.write_snapshot(article("lower", first_seen=PREVIOUS),
                            article("after-lower", first_seen=PREVIOUS + timedelta(microseconds=1)),
                            article("upper"), coverage=PREVIOUS)
        self.send.side_effect = OSError("fixture SMTP failure")
        with self.assertRaisesRegex(OSError, "SMTP failure"):
            pipeline.run_daily(self.cfg, no_llm=True)
        self.assertEqual(json.loads(self.marker.read_text(encoding="utf-8")), self.prior_marker())
        self.assertFalse(self.seen.exists())
        self.archive.assert_not_called()
        self.send.side_effect = None
        pipeline.run_daily(self.cfg, no_llm=True)
        self.assertEqual(state.catalog_cutoff(), CUTOFF)
        self.assertEqual([it["id"] for it in self.archive.call_args.args[1][0]["items"]],
                         ["after-lower", "upper"])
        self.snapshot.unlink()
        pipeline.run_daily(self.cfg, no_llm=True)
        self.assertEqual(self.send.call_count, 2)

    def test_post_send_failure_does_not_allow_same_day_resend(self):
        self.write_snapshot(article("post-send failure"))
        self.archive.side_effect = OSError("archive unavailable")
        with self.assertRaisesRegex(OSError, "archive unavailable"):
            pipeline.run_daily(self.cfg, no_llm=True)
        self.assertEqual(state.catalog_cutoff(), CUTOFF)
        pipeline.run_daily(self.cfg, no_llm=True)
        self.send.assert_called_once()

    def test_invalid_missing_regressive_and_uncovered_snapshots_fail_closed(self):
        with self.assertRaises(FileNotFoundError):
            pipeline.run_daily(self.cfg, no_llm=True)
        self.write_snapshot(article("news"), coverage=START + timedelta(microseconds=1))
        with self.assertRaisesRegex(RuntimeError, "没有覆盖"):
            pipeline.run_daily(self.cfg, no_llm=True)
        self.write_json(self.marker, self.prior_marker())
        for cutoff in (PREVIOUS, PREVIOUS - timedelta(microseconds=1)):
            with self.subTest(cutoff=cutoff), self.assertRaisesRegex(RuntimeError, "没有推进"):
                self.write_snapshot(article("news"), cutoff=cutoff)
                pipeline.run_daily(self.cfg, no_llm=True)
        self.write_snapshot(article("news"), coverage=PREVIOUS + timedelta(microseconds=1))
        with self.assertRaisesRegex(RuntimeError, "没有覆盖"):
            pipeline.run_daily(self.cfg, no_llm=True)
        for item, kwargs in ((article("news", first_seen="2026-12-08T08:50:00"), {}),
                             (article("news"), {"version": True}),
                             (article("news"), {"cutoff": NOW + timedelta(seconds=1)})):
            with self.subTest(kwargs=kwargs), self.assertRaises(ValueError):
                self.write_snapshot(item, **kwargs)
                pipeline.run_daily(self.cfg, no_llm=True)
        self.send.assert_not_called()
        self.fetch.assert_not_called()

    def test_mail_overrides_are_not_allowlist_and_do_not_leak_weights(self):
        self.cfg.update(budget={"国际": 1, "国内": 2}, sources=[
            {"name": "Managed feed", "section": "国内", "weight": 43210, "enabled": False}])
        self.write_snapshot(article("other", section="Unmapped registry category"),
                            article("managed", source_key="Managed feed", url="javascript:alert(1)"),
                            article("web-only", weight=987654))
        before = self.snapshot.read_bytes()
        with patch.object(pipeline.llm, "_llm_curate", side_effect=RuntimeError("fixture LLM failure")):
            self.cfg["llm"] = {"api_key": "fixture-key"}
            pipeline.run_daily(self.cfg)
        sections = self.archive.call_args.args[1]
        self.assertEqual([(s["name"], [it["id"] for it in s["items"]]) for s in sections],
                         [("国际", ["web-only"]), ("国内", ["managed", "other"])])
        for output in (sections, self.feed.call_args.args[1], self.push.call_args.args[1]):
            self.assertTrue(all("weight" not in it for s in output for it in s["items"]))
        self.assertEqual(before, self.snapshot.read_bytes())
        rendered = "".join(self.send.call_args.args[1:])
        for text in ("43210", "987654", "javascript:"):
            self.assertNotIn(text, rendered)

    def test_legacy_marker_and_disabled_opt_in_are_compatible(self):
        self.write_json(self.marker, self.prior_marker())
        state.mark_sent()
        self.assertTrue(state.sent_today())
        self.assertEqual(state.catalog_cutoff(), PREVIOUS)
        pipeline.run_daily(self.cfg, no_llm=True)  # Legacy send also guards same-day shared send.
        self.send.assert_not_called()
        self.fetch.side_effect = None
        self.fetch.return_value = []
        for opt_in in ({}, {"catalog": {"candidates_path": None}}):
            pipeline.dry_run({**self.cfg, "catalog": None, **opt_in})
        self.assertEqual(self.fetch.call_count, 2)

    def test_empty_or_seen_snapshot_does_not_advance_the_cutoff(self):
        self.write_json(self.marker, self.prior_marker())
        self.write_json(self.seen, {"catalog:stable-article": PREVIOUS.isoformat()})
        for items in ([], [article("changed-legacy-id", catalog_id="stable-article")]):
            with self.subTest(items=items), self.assertRaisesRegex(RuntimeError, "没有新内容"):
                self.write_snapshot(*items)
                pipeline.run_daily(self.cfg, no_llm=True)
        self.assertEqual(state.catalog_cutoff(), PREVIOUS)
        self.send.assert_not_called()

    def test_cli_shared_crawl_rejects_and_dry_run_and_status_read_without_fetch(self):
        self.write_snapshot(article("CLI snapshot"))
        with patch.object(main.config, "load_config", return_value=self.cfg), \
                patch.object(main, "setup_logging"), patch.object(state, "check_timezone", return_value=True), \
                patch.object(main.alerting, "maybe_alert") as alert, redirect_stdout(io.StringIO()) as out, \
                self.assertLogs("day60s", level="INFO") as logged:
            self.assertEqual(main.main(["--crawl"]), 1)
            self.assertEqual(main.main(["--dry-run"]), 0)
            self.assertEqual(main.main(["--status"]), 0)
            alert.assert_not_called()
        self.assertIn("dry-run", "\n".join(logged.output))
        self.assertIn(CUTOFF.isoformat(), out.getvalue())
        self.fetch.assert_not_called()
        self.send.assert_not_called()
        self.assertFalse(self.marker.exists())
        self.assertFalse(self.seen.exists())
        self.assertFalse(self.pool.exists())

    def test_collector_and_mail_select_from_the_same_database(self):
        key = "Registry-only feed"
        registry = {key: {"name": key, "section": "国际", "topic": "贸易", "type": "rss",
                          "url": "https://example.test/rss", "hosts": {"example.test"}, "legacy_rss_id": True}}
        db = self.root / "catalog.sqlite3"
        payload = b'''<rss version="2.0"><channel><title>Fixture feed</title>
          <item><title>Steel duties revised</title><link>/steel?campaign=fixture</link>
          <description>Private excerpt for digest selection</description></item>
          <item><title>Port reopens after storm</title><link>/ports</link></item>
        </channel></rss>'''
        args = ["news_feed.py", "--db", str(db), "collect", "--export-digest", str(self.snapshot)]
        with patch.object(sys, "argv", args), patch.object(news, "load_registry", return_value=registry), \
                patch.object(news, "datetime", wraps=datetime) as clock, redirect_stdout(io.StringIO()), \
                patch.object(news.trial_fetch, "_download_feed", return_value=(payload, registry[key]["url"])) as download:
            clock.now.return_value = CUTOFF
            news.main()
            download.assert_called_once()
            original = self.snapshot.read_bytes()
            clock.now.return_value = NOW
            download.side_effect = TimeoutError("fixture upstream timeout")
            news.main()
            self.assertEqual(self.snapshot.read_bytes(), original)

        exported = {row["title"]: row for row in json.loads(original)["items"]}
        self.assertEqual(exported["Steel duties revised"]["id"],
                         sources._item_id("/steel?campaign=fixture", "Steel duties revised"))
        self.assertEqual(exported["Steel duties revised"]["url"], "https://example.test/steel")
        self.assertEqual(exported["Steel duties revised"]["summary"], "Private excerpt for digest selection")
        self.cfg["budget"] = {"国际": 1}
        pipeline.run_daily(self.cfg, no_llm=True)
        selected = self.archive.call_args.args[1][0]["items"]
        self.assertEqual(len(selected), 1)
        self.assertIn(selected[0]["catalog_id"], {row["catalog_id"] for row in exported.values()})
        self.assertEqual(state.catalog_cutoff(), CUTOFF)
        self.fetch.assert_not_called()
        with closing(news.reader(db)) as conn:
            public = news.list_items(conn, registry, {})["items"]
        self.assertEqual({row["id"] for row in public}, {row["catalog_id"] for row in exported.values()})
        self.assertTrue(all(row["summary"] == "" and "legacy_id" not in row for row in public))
        recovered = self.root / "recovered.json"
        report = news.export_digest(db, registry, recovered)
        self.assertEqual(report["items"], 2)
        self.assertEqual(recovered.read_bytes(), original)

    def test_shared_fallback_spreads_picks_without_dropping_section_quota(self):
        self.cfg.update(budget={"国际": 4}, sources=[{"name": "Priority", "weight": 9}])
        self.write_snapshot(article("steel", title="Steel tariff decision", source_key="Priority"),
                            article("ports", title="Ports reopen after floods", source_key="Priority"),
                            article("budget", title="Local budget announced", source_key="Priority"),
                            article("polls", title="New election date", source_key="Second"),
                            article("power", title="Power supply restored", source_key="Third"))
        pipeline.run_daily(self.cfg, no_llm=True)
        selected = self.archive.call_args.args[1][0]["items"]
        self.assertEqual([it["id"] for it in selected], ["steel", "polls", "power", "ports"])

    def test_model_cannot_exceed_budget_or_select_outside_its_section(self):
        self.cfg.update(budget={"国际": 1, "国内": 1}, llm={"api_key": "fixture-key"})
        self.write_snapshot(article("steel", title="Steel tariff decision"),
                            article("ports", title="Ports reopen after floods"),
                            article("budget", title="Local budget announced", section="国内"))
        response = {"intro": "Fixture digest", "sections": [
            {"name": "其他", "items": [{"id": "steel"}]},
            {"name": "国际", "items": [{"id": "budget"}, {"id": "steel"}, {"id": "ports"}]},
            {"name": "国际", "items": [{"id": "ports"}]},
            {"name": "国内", "items": [{"id": "ports"}, {"id": "budget"}]},
        ]}
        with patch.object(pipeline.llm, "_call_and_parse", return_value=response) as model:
            pipeline.run_daily(self.cfg)
        model.assert_called_once()
        sections = self.archive.call_args.args[1]
        self.assertEqual([(s["name"], [it["id"] for it in s["items"]]) for s in sections],
                         [("国际", ["steel"]), ("国内", ["budget"])])

    def test_first_observation_is_used_for_freshness_after_missed_issues(self):
        previous = NOW - timedelta(days=3)
        self.write_json(self.marker, {"date": "2026-12-05", "catalog_cutoff": iso(previous)})
        self.write_snapshot(article("stale-undated", first_seen=START - timedelta(seconds=1)),
                            article("fresh-undated", first_seen=START), coverage=previous)
        pipeline.run_daily(self.cfg, no_llm=True)
        self.assertEqual([it["id"] for it in self.archive.call_args.args[1][0]["items"]], ["fresh-undated"])


class CheckCatalogSourcesTest(unittest.TestCase):
    def setUp(self):
        stack = ExitStack()
        self.addCleanup(stack.close)
        self.root = Path(stack.enter_context(TemporaryDirectory()))
        self.registry = self.root / "registry.yaml"
        self.registry.write_text(yaml.safe_dump({"sources": [
            ["BBC World", "rss", "https://feeds.bbci.co.uk/news/world/rss.xml", "国际", "全球事务", ["www.bbc.com"]],
            ["私有内网源", "rss", "https://127.0.0.1:1200/twitter/user/OpenAI", "AI前沿", "AI前沿", ["127.0.0.1"]],
            ["端点不同源", "rss", "https://new.example.test/feed", "国内", "科技产业", ["new.example.test"]],
            ["仅清单源", "rss", "https://extra.example.test/feed", "国内", "财经", ["extra.example.test"]],
        ]}, allow_unicode=True), encoding="utf-8")
        self.lock = self.root / "data" / "lock"
        self.mail_cfg = {"sources": [
            {"name": "BBC World", "type": "rss",
             "url": "http://feeds.bbci.co.uk/news/world/rss.xml", "section": "国际"},
            {"name": "私有内网源", "type": "rss", "url": "https://127.0.0.1:1200/twitter/user/OpenAI",
             "section": "AI前沿", "enabled": False},
            {"name": "端点不同源", "type": "rss", "url": "https://old.example.test/feed", "section": "国内"},
            {"name": "邮件新源", "type": "rss", "url": "https://secret-token@example.test/feed?key=abc",
             "section": "国内"},
            {"name": "仅清单源", "type": "rss", "url": "https://extra.example.test/feed",
             "section": "国内", "enabled": False},
        ]}

    def run_check(self, *extra):
        out = io.StringIO()
        with redirect_stdout(out), patch.object(main.config, "load_config",
                                                return_value=dict(self.mail_cfg)), \
                patch.object(main, "setup_logging"), \
                patch.object(state, "acquire_lock", side_effect=AssertionError("lock")) as lock:
            code = main.main(["--check-catalog-sources", str(self.registry), *extra])
        return code, out.getvalue(), lock

    def test_reports_names_and_categories_without_endpoints_or_credentials(self):
        code, out, lock = self.run_check()
        self.assertEqual(code, 1)
        self.assertEqual(lock.call_args_list, [])
        # 各差异类别按名称报告
        self.assertIn("[缺失] 邮件新源", out)
        self.assertIn("[http] BBC World", out)
        self.assertIn("[端点] 端点不同源", out)
        self.assertIn("[停用] 私有内网源", out)
        self.assertIn("[停用] 仅清单源", out)
        # 凭据、URL、主机名一律不出现
        for secret in ("example.test", "bbc.co.uk", "127.0.0.1", "secret-token", "key=abc",
                       "http://", "https://"):
            self.assertNotIn(secret, out)

    def test_consistent_sources_exit_zero_and_log_only_names(self):
        self.mail_cfg = {"sources": [
            {"name": "BBC World", "type": "rss",
             "url": "https://feeds.bbci.co.uk/news/world/rss.xml", "section": "国际"},
        ]}
        code, out, lock = self.run_check()
        self.assertEqual(code, 0)
        self.assertEqual(lock.call_args_list, [])
        self.assertNotIn("http://", out)
        self.assertNotIn("https://", out)

    def test_rejects_combination_with_other_modes(self):
        with self.assertRaises(SystemExit) as ctx:
            main.main(["--check-catalog-sources", str(self.registry), "--dry-run"])
        self.assertNotEqual(ctx.exception.code, 0)

    def test_uses_effective_config_with_local_overrides(self):
        # 与 load_config 相同的叠加顺序：local 覆盖 base
        base = {"sources": [{"name": "BBC World", "type": "rss",
                             "url": "https://feeds.bbci.co.uk/news/world/rss.xml", "section": "国际"}]}
        local = {"sources": [{"name": "邮件新源", "type": "rss", "url": "https://x.example/feed"}]}
        with patch.object(main.config, "load_config", side_effect=lambda: main.config._deep_merge(base, local)), \
                redirect_stdout(io.StringIO()) as out:
            code = main.main(["--check-catalog-sources", str(self.registry)])
        self.assertEqual(code, 1)
        self.assertIn("[缺失] 邮件新源", out.getvalue())

    def test_diff_function_reports_private_hosts(self):
        cfg = {"sources": [{"name": "私有内网源", "type": "rss", "section": "AI前沿",
                            "url": "https://127.0.0.1:1200/twitter/user/OpenAI", "enabled": False}]}
        missing, disabled, diffs = main._diff_registry_sources(cfg, self.registry)
        self.assertEqual((missing, disabled, diffs), ([], ["私有内网源"], []))
        enabled = dict(self.mail_cfg)
        enabled["sources"] = [{"name": "私有内网源", "type": "rss", "section": "AI前沿",
                               "url": "https://127.0.0.1:1200/twitter/user/OpenAI"}]
        missing, disabled, diffs = main._diff_registry_sources(enabled, self.registry)
        self.assertEqual(missing, [])
        self.assertEqual(diffs, [("私有内网源", "私网")])


if __name__ == "__main__":
    unittest.main()
