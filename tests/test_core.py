from __future__ import annotations

import csv
import importlib.util
import contextlib
import io
import json
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch


ROOT = Path(__file__).resolve().parents[1]


def load_module(name: str, relative_path: str):
    spec = importlib.util.spec_from_file_location(name, ROOT / relative_path)
    if spec is None or spec.loader is None:
        raise RuntimeError(f"cannot load {relative_path}")
    module = importlib.util.module_from_spec(spec)
    sys.modules[name] = module
    spec.loader.exec_module(module)
    return module


daily = load_module("daily_pipeline", "scripts/run_daily_pipeline.py")
asr = load_module("asr_compare", "scripts/asr_compare.py")
feedback = load_module("record_feedback", "scripts/record_feedback.py")


class DailyPipelineTests(unittest.TestCase):
    def setUp(self):
        self.config = {
            "keywords": {
                "ai_core": ["AI", "Agent"],
                "creator": ["video"],
                "ordinary_people": ["creator"],
                "conflict": ["risk"],
                "visual": ["report"],
            },
            "scoring": {
                "ai_relevance": 25,
                "audience_relevance": 20,
                "conflict": 15,
                "visual_evidence": 15,
                "format_fit": 15,
                "timeliness": 10,
            },
        }

    def test_parse_hot_value_understands_units(self):
        self.assertEqual(daily.parse_hot_value("1.5万"), 15000)
        self.assertEqual(daily.parse_hot_value("2,000"), 2000)
        self.assertEqual(daily.parse_hot_value(None), 0)

    def test_dedupe_keeps_the_first_normalized_title(self):
        first = daily.Topic("demo", 1, "same title", "https://example.com/a", 1)
        duplicate = daily.Topic("demo", 2, "Same   Title", "https://example.com/b", 9)
        items = daily.dedupe([first, duplicate])
        self.assertEqual(len(items), 1)
        self.assertEqual(items[0].url, "https://example.com/a")

    def test_scoring_rewards_relevant_evidence(self):
        topic = daily.Topic(
            "demo",
            1,
            "AI Agent risk report for video creator",
            "https://example.com/topic",
            100,
        )
        scored = daily.score_topic(topic, self.config)
        self.assertGreater(scored.score, 50)
        self.assertIn("AI", scored.tags)

    def test_no_source_topics_produce_no_signal_clusters(self):
        self.assertEqual(daily.build_synthetic_topics([]), [])


    def test_unrelated_nonempty_sources_produce_no_signal_clusters(self):
        for title, summary in [("今日气温回升", ""), ("Local weather report", "Clear skies")]:
            with self.subTest(title=title):
                topic = daily.Topic("synthetic", 1, title, summary=summary)
                self.assertEqual(daily.build_synthetic_topics([topic]), [])

    def test_signal_clusters_require_their_own_category_evidence(self):
        for title, summary, ranks in [
            ("Agent tools", "", [2]),
            ("A demonstration", "video rendering", [1, 3]),
            ("News briefing", "", [1, 4]),
            ("Content calendar", "", [1]),
        ]:
            with self.subTest(title=title):
                topics = daily.build_synthetic_topics([
                    daily.Topic("synthetic", 1, title, summary=summary)
                ])
                self.assertEqual([topic.rank for topic in topics], ranks)
                self.assertTrue(all(topic.hot_value > 0 for topic in topics))

    def test_mixed_evidence_keeps_all_supported_clusters(self):
        topics = daily.build_synthetic_topics([
            daily.Topic("synthetic", 1, "Agent tools"),
            daily.Topic("synthetic", 2, "Video content news"),
        ])
        self.assertEqual([topic.rank for topic in topics], [1, 2, 3, 4])
        self.assertEqual([topic.hot_value for topic in topics], [3, 1, 1, 1])

    def test_unrelated_source_run_does_not_promote_fixed_ai_topics(self):
        with tempfile.TemporaryDirectory() as folder, contextlib.ExitStack() as stack:
            base = Path(folder)
            config = json.loads((ROOT / "config/ai_niche.json").read_text(encoding="utf-8"))
            (base / "config").mkdir()
            (base / "config/ai_niche.json").write_text(json.dumps(config), encoding="utf-8")
            stack.enter_context(patch.object(daily, "__file__", str(base / "scripts/run_daily_pipeline.py")))
            stack.enter_context(patch.object(sys, "argv", ["pipeline", "--date", "2099-01-01"]))
            topic = daily.Topic("synthetic", 1, "今日气温回升", "https://example.invalid/weather", 1)
            stack.enter_context(patch.object(daily, "fetch_hotlists", return_value=([topic], [])))
            for name in ("fetch_github", "fetch_hackernews"):
                stack.enter_context(patch.object(daily, name, return_value=([], [])))
            stack.enter_context(contextlib.redirect_stdout(io.StringIO()))
            self.assertEqual(daily.main(), 0)
            run = base / "runs/2099-01-01"
            topics = json.loads((run / "topics.json").read_text(encoding="utf-8"))
            log = json.loads((run / "run_log.json").read_text(encoding="utf-8"))
            self.assertEqual(len(topics), 1)
            self.assertEqual(topics[0]["source"], "synthetic")
            self.assertEqual(log["primary_topic"], topic.title)

    def test_empty_run_removes_stale_pack_and_reports_actual_outputs(self):
        with tempfile.TemporaryDirectory() as folder:
            base = Path(folder)
            (base / "config").mkdir()
            config = json.loads((ROOT / "config/ai_niche.json").read_text(encoding="utf-8"))
            (base / "config/ai_niche.json").write_text(json.dumps(config), encoding="utf-8")
            run = base / "runs/2099-01-01"
            run.mkdir(parents=True)
            (run / "content_pack.md").write_text("old synthetic content", encoding="utf-8")
            for errors in ([], ["Synthetic source unavailable"]):
                with self.subTest(errors=errors), contextlib.ExitStack() as stack:
                    (run / "content_pack.md").write_text("old synthetic content", encoding="utf-8")
                    stack.enter_context(patch.object(daily, "__file__", str(base / "scripts/run_daily_pipeline.py")))
                    stack.enter_context(patch.object(sys, "argv", ["pipeline", "--date", "2099-01-01"]))
                    for name in ("fetch_hotlists", "fetch_github", "fetch_hackernews"):
                        stack.enter_context(patch.object(daily, name, return_value=([], errors)))
                    stack.enter_context(contextlib.redirect_stdout(io.StringIO()))
                    self.assertEqual(daily.main(), 0)
                    log = json.loads((run / "run_log.json").read_text(encoding="utf-8"))
                    self.assertEqual(json.loads((run / "topics.json").read_text(encoding="utf-8")), [])
                    self.assertEqual(log["candidate_count"], 0)
                    self.assertIsNone(log["primary_topic"])
                    self.assertEqual(log["errors"], errors * 3)
                    self.assertEqual(log["generated"], ["topics.json", "shortlist.md"])
                    self.assertFalse((run / "content_pack.md").exists())

    def test_successful_run_keeps_a_pack_in_generated_outputs(self):
        with tempfile.TemporaryDirectory() as folder, contextlib.ExitStack() as stack:
            base = Path(folder)
            config = json.loads((ROOT / "config/ai_niche.json").read_text(encoding="utf-8"))
            (base / "config").mkdir()
            (base / "config/ai_niche.json").write_text(json.dumps(config), encoding="utf-8")
            stack.enter_context(patch.object(daily, "__file__", str(base / "scripts/run_daily_pipeline.py")))
            stack.enter_context(patch.object(sys, "argv", ["pipeline", "--date", "2099-01-01"]))
            topic = daily.Topic("synthetic", 1, "AI Agent report", "https://example.invalid/topic", 1)
            stack.enter_context(patch.object(daily, "fetch_hotlists", return_value=([topic], [])))
            for name in ("fetch_github", "fetch_hackernews"):
                stack.enter_context(patch.object(daily, name, return_value=([], [])))
            stack.enter_context(contextlib.redirect_stdout(io.StringIO()))
            self.assertEqual(daily.main(), 0)
            run = base / "runs/2099-01-01"
            log = json.loads((run / "run_log.json").read_text(encoding="utf-8"))
            self.assertGreater(log["candidate_count"], 0)
            self.assertIsNotNone(log["primary_topic"])
            self.assertIn("content_pack.md", log["generated"])
            self.assertTrue((run / "content_pack.md").is_file())


class AsrGateTests(unittest.TestCase):
    def test_normalization_removes_layout_punctuation(self):
        self.assertEqual(asr.normalize_for_compare("你好， AI！"), "你好ai")

    def test_publish_gate_blocks_missing_or_added_text(self):
        clean = asr.edit_stats("abcdef", "abcdef")
        changed = asr.edit_stats("abcdef", "abcxef")
        self.assertEqual(asr.publish_gate(clean), "pass_exact")
        self.assertEqual(asr.publish_gate(changed), "review_typo_only")

    def test_unequal_replacements_count_surplus_as_insertions_or_deletions(self):
        for expected, actual, inserted, deleted in [
            ("abc", "axyc", 1, 0),
            ("axyc", "abc", 0, 1),
            ("甲乙丙", "甲丁戊丙", 1, 0),
        ]:
            with self.subTest(expected=expected, actual=actual):
                stats = asr.edit_stats(expected, actual)
                self.assertEqual((stats.inserted_chars, stats.deleted_chars), (inserted, deleted))
                self.assertEqual(stats.replaced_expected_chars, stats.replaced_actual_chars)
                self.assertEqual(asr.publish_gate(stats), "fail_extra_or_missing")

    def test_separate_replacement_surpluses_do_not_cancel_each_other(self):
        stats = asr.edit_stats("abMIDDLEyz", "axyMIDDLEw")
        self.assertEqual((stats.inserted_chars, stats.deleted_chars), (1, 1))
        self.assertEqual(asr.publish_gate(stats), "fail_extra_or_missing")

    def test_report_does_not_let_tolerant_aliases_override_strict_failure(self):
        expected, actual = "开始执行任务", "开始然后执行任务"
        strict = asr.edit_stats(asr.normalize_for_compare(expected), asr.normalize_for_compare(actual))
        tolerant = asr.edit_stats(asr.normalize_for_compare(expected, True), asr.normalize_for_compare(actual, True))
        self.assertEqual(asr.publish_gate(tolerant), "pass_exact")
        report = asr.render_report(Path("audio.wav"), Path("script.md"), actual, [], expected,
                                   0.9, 1.0, [], strict, tolerant, "synthetic", "none")
        self.assertIn("当前不通过发布硬门槛", report)
        self.assertNotIn("当前通过发布硬门槛", report)

    def test_cli_json_and_stdout_expose_strict_authoritative_gate(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            expected = root / "script.txt"
            expected.write_text("开始执行任务", encoding="utf-8")
            output = root / "output"
            argv = ["asr_compare", "--audio", str(root / "voice.wav"),
                    "--expected", str(expected), "--out-dir", str(output)]
            with patch.object(sys, "argv", argv), \
                 patch.object(asr, "transcribe_faster_whisper", return_value=("开始然后执行任务", [])), \
                 contextlib.redirect_stdout(io.StringIO()) as stdout:
                self.assertEqual(asr.main(), 0)
            report = json.loads((output / "voice.asr_compare.json").read_text(encoding="utf-8"))
            self.assertEqual(report["publish_gate"], "fail_extra_or_missing")
            self.assertEqual(report["publish_gate"], report["publish_gate_strict"])
            self.assertEqual(report["publish_gate_tolerant"], "pass_exact")
            self.assertIn("PUBLISH_GATE=fail_extra_or_missing", stdout.getvalue())


class FeedbackTests(unittest.TestCase):
    def record(self, base, topic):
        args = ["record_feedback.py", "--date", "2026-01-01", "--topic", topic]
        with patch.object(feedback, "__file__", str(base / "scripts/record_feedback.py")), \
                patch.object(sys, "argv", args), contextlib.redirect_stdout(io.StringIO()):
            return feedback.main()

    def test_first_record_survives_empty_or_bom_only_log(self):
        for initial in (None, b"", b"\xef\xbb\xbf", b"\r\n"):
            with self.subTest(initial=initial), tempfile.TemporaryDirectory() as tmp:
                base = Path(tmp)
                log = base / "runs/feedback_log.csv"
                if initial is not None:
                    log.parent.mkdir()
                    log.write_bytes(initial)
                self.assertEqual(self.record(base, "合成,样例"), 0)
                self.assertEqual(self.record(base, "第二条"), 0)
                with log.open(encoding="utf-8-sig", newline="") as stream:
                    reader = csv.DictReader(stream)
                    self.assertEqual(reader.fieldnames, feedback.FIELDS)
                    self.assertEqual([row["topic"] for row in reader], ["合成,样例", "第二条"])
                self.assertIn("Records: 2", (base / "runs/feedback_summary.md").read_text(encoding="utf-8"))

    def test_no_final_newline_does_not_merge_records(self):
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            self.record(base, "旧记录")
            log = base / "runs/feedback_log.csv"
            log.write_bytes(log.read_bytes().rstrip(b"\r\n"))
            self.record(base, "新记录")
            self.assertIn("Records: 2", feedback.render_summary(log))

    def test_foreign_header_or_truncated_row_preserves_both_files(self):
        for data in ("date,topic\n", ",".join(feedback.FIELDS) + "\nonly,three,columns\n",
                     ",".join(feedback.FIELDS) + '\n"unfinished'):
            with self.subTest(data=data), tempfile.TemporaryDirectory() as tmp:
                base = Path(tmp)
                log = base / "runs/feedback_log.csv"
                summary = base / "runs/feedback_summary.md"
                log.parent.mkdir()
                log.write_bytes(data.encode())
                summary.write_bytes(b"existing")
                with self.assertRaisesRegex(ValueError, "CSV"):
                    self.record(base, "示例")
                self.assertEqual(log.read_bytes(), data.encode())
                self.assertEqual(summary.read_bytes(), b"existing")

    def test_ratio_formats_decimal_percentages(self):
        self.assertEqual(feedback.ratio("0.38"), "0.38")
        self.assertEqual(feedback.ratio(""), "")


if __name__ == "__main__":
    unittest.main()
