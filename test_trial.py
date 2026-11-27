import json
import tempfile
import unittest
from datetime import datetime, timedelta
from pathlib import Path
from unittest.mock import patch

import main
import trial
from sources import CST

NOW = datetime(2026, 11, 27, 9, tzinfo=CST)
CFG = {"fetch": {"window_hours": 48, "max_per_source": 8}, "budget": {"国内": 12, "国际": 6}}
EXCERPT = "The statistics bureau published updated quarterly figures for industrial output and company profits."


def item(title, slug, source="test", cohort="baseline", **overrides):
    base = {"id": f"{source}-{slug}", "title": title, "url": f"https://example.org/{slug}",
            "source_key": source, "source": source, "section": "国内", "weight": 6,
            "cohort": cohort, "topic": "economy", "role": "reporting", "publisher": source,
            "link_kind": "original", "first_seen_at": NOW.isoformat(),
            "published": NOW.isoformat(), "summary": EXCERPT}
    return {**base, **overrides}


class CaptureTest(unittest.TestCase):
    def test_60s_mirror_only_runs_on_failure_or_empty(self):
        names = ("每天60秒读懂世界", "每天60秒读懂世界(备用)")
        conf = {"sources": [{"name": name, "type": "60s", "section": "国内"} for name in names]}
        record = {"id": "1", "title": "线索", "url": "", "published": None}
        for primary in ([record], [], OSError("network failure")):
            with self.subTest(primary=primary), patch.dict(trial.trial_fetch.sources.FETCHERS) as fetchers:
                calls = []

                def fetch(source, cfg):
                    calls.append(source["name"])
                    if source["name"] == names[0]:
                        if isinstance(primary, Exception):
                            raise primary
                        return primary
                    return [record]

                fetchers["60s"] = fetch
                batch = trial.trial_fetch.capture(conf, NOW)
                self.assertEqual(len(batch["items"]), 1)
                self.assertEqual(batch["items"][0]["link_kind"], "missing")
                self.assertEqual(batch["items"][0]["first_seen_at"], NOW.isoformat())
                self.assertEqual(calls, [names[0]] if primary == [record] else list(names))
                self.assertEqual(batch["sources"][1]["status"], "standby" if len(calls) == 1 else "ok")

    def test_policy_json_resolves_relative_link_and_preserves_date_only(self):
        source = {"name": "政策发布", "type": "gov_policy_json", "section": "国内"}
        conf = {"trial": {"sources_extra": [source]}}
        data = [{"TITLE": "新政策", "URL": "/policy/1", "DOCRELPUBTIME": "2026-11-26"}]
        with patch("trial.trial_fetch._download_feed",
                   return_value=(json.dumps(data).encode(), "https://www.gov.cn/notice/data.json")):
            batch = trial.trial_fetch.capture(conf, NOW)
        [row] = batch["items"]
        self.assertEqual(row["url"], "https://www.gov.cn/policy/1")
        self.assertEqual(row["published"], "2026-11-26T00:00:00+08:00")
        self.assertEqual(row["published_precision"], "day")
        self.assertEqual(batch["sources"][0]["evidence"], 0)


class TrialTest(unittest.TestCase):
    def test_merge_before_quota_and_keep_sources(self):
        title = "Official bulletin about industrial production"
        raw = [item(title, str(i)) for i in range(8)]
        raw += [item("Unrelated supply chain announcement", "ninth"),
                item(title, "public", "bureau", "extra", role="primary", weight=7)]
        fresh, audit = trial._fresh_items(raw, NOW, 48, [])
        _, old_refs = trial._legacy(fresh, CFG)
        selected, _ = trial._select(fresh, CFG, audit)
        self.assertNotIn(9, old_refs)
        self.assertIn(9, {lead["ref"] for _, lead, _ in selected})
        self.assertEqual(len(selected), 2)
        self.assertEqual(selected[0][1]["source"], "bureau")
        self.assertEqual(len(trial._links(selected[0][2])), 4)
        self.assertEqual(sum(row["event"] == "merged" for row in audit), 8)

    def test_same_url_numeric_update_but_not_cosmetic_change(self):
        old = item("工业增速", "industry", summary="公报修订了样本地区的工业增加值增速：1.2%。",
                   published=(NOW - timedelta(days=3)).isoformat())
        changed = {**old, "url": old["url"] + "?utm_source=feed", "summary": old["summary"].replace("1.2", "2.3")}
        cosmetic = {**old, "summary": old["summary"] + "数据已经发布。"}
        fresh, audit = trial._fresh_items([changed, cosmetic], NOW, 48, [old])
        self.assertEqual(len(fresh), 1)
        self.assertTrue(fresh[0]["update"])
        self.assertEqual(audit[1]["event"], "outside_window")

    def test_undated_uses_first_observation_and_lead_cannot_be_depth(self):
        raw = [item("old", "old", published=None, first_seen_at=(NOW - timedelta(days=3)).isoformat()),
               item("current lead", "gnews", published=None, link_kind="aggregator", role="lead")]
        fresh, _ = trial._fresh_items(raw, NOW, 48, [])
        self.assertEqual([i["title"] for i in fresh], ["current lead"])
        self.assertIsNone(fresh[0]["published"])
        self.assertIsNone(trial._deep(fresh[0], fresh, None))

    def test_deep_notes_drop_unverifiable_source_ids(self):
        fresh, _ = trial._fresh_items([item("Original report", "a")], NOW, 48, [])
        with patch("trial.llm.chat_json", return_value={"notes": [
            {"kind": "影响判断", "text": "bad ref", "refs": [2]},
            {"kind": "待观察", "text": "check next release", "refs": [1]},
        ]}):
            result = trial._deep(fresh[0], fresh, {"api_key": "example"})
        self.assertNotIn("bad ref", str(result["details"]))
        self.assertIn("check next release [1]", str(result["details"]))

    def test_same_batch_replay_and_no_formal_state(self):
        batch = {"version": 1, "observed_at": NOW.isoformat(), "sources": [], "items": [
            item("现有来源文章", "a"), item("新增来源提供国际报导", "b", "second", "extra", section="国际")
        ]}
        with tempfile.TemporaryDirectory() as tmp, patch.object(trial, "BASE_DIR", Path(tmp)), \
                patch("main.config.load_config", return_value=CFG), \
                patch("main.state.acquire_lock") as lock, patch("main.setup_logging") as logs, \
                patch("main.pipeline.run_daily") as official, \
                patch("trial.trial_fetch.capture", return_value=batch) as capture:
            self.assertEqual(main.main(["--preview-trial"]), 0)
            folder = next(Path(tmp).iterdir())
            actual = json.loads((folder / "report.json").read_text(encoding="utf-8"))
            self.assertEqual(actual["baseline_fresh"]["items"], 1)
            self.assertEqual(actual["expanded_fresh"]["items"], 2)
            self.assertEqual(main.main(["--trial-replay", str(folder / "snapshot.json")]), 0)
            replay = next(Path(tmp).glob("replay-*"))
            for name in ("report.json", "baseline.html", "expanded.html", "layered.html"):
                self.assertEqual((folder / name).read_bytes(), (replay / name).read_bytes())
            capture.assert_called_once()
            lock.assert_not_called()
            logs.assert_not_called()
            official.assert_not_called()

    def test_history_counts_sample_days_and_skips_replays(self):
        ok = {"name": "旧源", "cohort": "baseline", "status": "ok", "fresh": 1}
        failed = {"name": "新源", "cohort": "extra", "status": "failed", "fresh": 0}
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)

            def write(name, stamp, sources, with_report=True):
                folder = root / name
                folder.mkdir()
                stamp = stamp.isoformat()
                data = {"version": 1, "observed_at": stamp, "items": [], "sources": sources}
                (folder / "snapshot.json").write_text(json.dumps(data), encoding="utf-8")
                if with_report:
                    report = {"observed_at": stamp, "baseline_fresh": {"items": 1, "evidence": 0},
                              "expanded_fresh": {"items": 3, "evidence": 2}}
                    (folder / "report.json").write_text(json.dumps(report), encoding="utf-8")

            write("20261127-a", NOW, [ok, failed])
            write("20261127-b", NOW - timedelta(hours=1), [ok], with_report=False)
            write("20261127-duplicate", NOW, [ok, failed])
            write("20261122-a", NOW - timedelta(days=5), [{**failed, "status": "ok", "fresh": 3}])
            write("20261120-outside", NOW - timedelta(days=7), [ok, failed])
            write("replay-20261125", NOW - timedelta(days=2), [ok, failed])
            write("20261128-future", NOW + timedelta(days=1), [ok])
            report = trial.history(now=NOW, base_dir=root)
        self.assertEqual(report["sampled_days"], 2)
        self.assertEqual(len(report["rounds"]), 3)
        self.assertEqual(report["rounds"][2]["metrics"]["expanded_fresh"]["evidence"], 2)
        self.assertIsNone(report["rounds"][1]["metrics"])
        counts = report["publishers"][("extra", "新源")]
        self.assertEqual((counts["present"], counts["ok"], counts["failed"], counts["fresh"]), (2, 1, 1, 1))

    def test_history_command_never_loads_config_or_starts_official_flow(self):
        with (patch("trial.show_history") as show, patch("main.config.load_config") as config,
              patch("main.setup_logging") as logging, patch("main.state.acquire_lock") as lock):
            self.assertEqual(main.main(["--trial-history"]), 0)
            show.assert_called_once_with()
            config.assert_not_called()
            logging.assert_not_called()
            lock.assert_not_called()

    def test_explicit_send_cannot_be_combined(self):
        with self.assertRaises(SystemExit) as exc:
            main.build_parser().parse_args(["--preview-trial", "--send"])
        self.assertEqual(exc.exception.code, 2)


if __name__ == "__main__":
    unittest.main()
