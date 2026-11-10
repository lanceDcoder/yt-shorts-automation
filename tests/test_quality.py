import hashlib
import io
import json
import tempfile
import unittest
from contextlib import ExitStack
from copy import deepcopy
from pathlib import Path
from unittest.mock import patch

import requests

from pipeline import footage, inspector, quality, run


CHECKS = ("captions", "audio", "continuity", "editorial")
TECHNICAL_PASS = [{"name": "decode", "passed": True, "detail": "Test media decoded."}]
SECRET = "mock-secret-never-persist"


def sample_script():
    shot = {"query": "private jet", "required_tags": [["jet"], ["private"]]}
    return {
        "id": "quality-test", "title": "Test", "description": "Test", "tags": ["travel"],
        "hook": "Jet", "body": [], "cta": "Travel",
        "scenes": [{"shots": [deepcopy(shot) for _ in range(count)]} for count in (1, 3)],
    }


def sample_words():
    return [
        {"text": "Jet", "start": 0.1, "end": 0.5, "line_index": 0},
        {"text": "Travel", "start": 1.0, "end": 1.8, "line_index": 1},
    ]


def assessment(timestamp=0.5):
    return {"status": "pass", "confidence": 0.9, "evidence": "Visible and audible match.", "timestamp": timestamp}


def sample_review(script):
    return {
        "shots": [dict(assessment(i + 0.5), scene_index=i, shot_index=j)
                  for i, scene in enumerate(script["scenes"]) for j in range(len(scene["shots"]))],
        "checks": {name: assessment() for name in CHECKS},
    }


def malformed_reviews(script):
    valid = sample_review(script)
    for field in ("shots", "checks"):
        review = deepcopy(valid)
        del review[field]
        yield "missing " + field, review
    for name in CHECKS:
        review = deepcopy(valid)
        del review["checks"][name]
        yield "missing " + name, review
    for name, operation in (
        ("missing shot", lambda review: review["shots"].pop()),
        ("duplicate shot", lambda review: review["shots"].append(deepcopy(review["shots"][0]))),
        ("extra category", lambda review: review["checks"].update(extra=assessment())),
    ):
        review = deepcopy(valid)
        operation(review)
        yield name, review
    for field, values in (
        ("scene_index", (-1, 2, True, 1.0, float("nan"))),
        ("shot_index", (-1, 3, False, 2.0, float("nan"))),
    ):
        for value in values:
            review = deepcopy(valid)
            index = 1 if field == "shot_index" and type(value) is bool else -1
            review["shots"][index][field] = value
            yield f"{field}={value!r}", review
        review = deepcopy(valid)
        del review["shots"][-1][field]
        yield "missing " + field, review
    for target in ("shot", "check"):
        for field, values in (
            ("status", ("unknown", None)),
            ("confidence", (-0.1, 1.1, float("nan"), float("inf"), True, False, "0.99")),
            ("timestamp", (-0.1, 2, float("nan"), float("inf"), True, "1.5")),
            ("evidence", ("", " \n\t", None, 123)),
        ):
            for value in values:
                review = deepcopy(valid)
                item = review["shots"][-1] if target == "shot" else review["checks"]["audio"]
                item[field] = value
                yield f"{target} {field}={value!r}", review
            review = deepcopy(valid)
            item = review["shots"][-1] if target == "shot" else review["checks"]["audio"]
            del item[field]
            yield f"{target} missing {field}", review
    review = deepcopy(valid)
    review["shots"][-1]["timestamp"] = 0.5
    yield "shot evidence in wrong scene", review


class QualityTests(unittest.TestCase):
    def setUp(self):
        self.stack = ExitStack()
        self.addCleanup(self.stack.close)
        self.root = Path(self.stack.enter_context(tempfile.TemporaryDirectory()))
        self.video = self.root / "short.mp4"
        self.video.write_bytes(b"test rendered video")
        self.script = sample_script()
        self.words = sample_words()
        self.manifest = {"script_id": self.script["id"], "sources": [], "scenes": [
            {"start": 0, "end": 1, "narration": "Jet"},
            {"start": 1, "end": 2, "narration": "Travel"},
        ]}
        self.technical = self.stack.enter_context(patch.object(quality, "technical_checks", return_value=TECHNICAL_PASS))
        self.review = self.stack.enter_context(patch.object(inspector, "review", return_value=sample_review(self.script)))
        self.report_path = self.root / "inspection" / "quality-report.json"

    def inspect(self, key=SECRET):
        report = quality.inspect(self.video, self.script, self.words, self.manifest, self.report_path.parent, key)
        persisted = self.report_path.read_text(encoding="utf-8")
        self.assertEqual(json.loads(persisted), report)
        self.assertEqual(report["video_sha256"], hashlib.sha256(self.video.read_bytes()).hexdigest())
        self.assertNotIn(SECRET, persisted)
        return report

    def test_validate_review_accepts_complete_review_and_scene_start(self):
        review = sample_review(self.script)
        for item in review["shots"]:
            item["timestamp"] = self.manifest["scenes"][item["scene_index"]]["start"]
        quality.validate_review(review, self.script, self.manifest)

    def test_validate_review_rejects_missing_malformed_or_invented_evidence(self):
        for name, review in malformed_reviews(self.script):
            with self.subTest(case=name), self.assertRaises((ValueError, KeyError, TypeError)):
                quality.validate_review(review, self.script, self.manifest)

    def test_inspect_passes_at_threshold_and_persists_exact_video_hash(self):
        report = self.inspect()
        self.assertEqual(report["decision"], "pass")
        self.assertEqual(report["script_id"], self.script["id"])
        self.assertEqual(report["model"], inspector.MODEL)
        self.assertEqual(report["minimum_confidence"], 0.9)
        self.assertEqual(report["technical"], TECHNICAL_PASS)
        self.assertEqual(report["review"], sample_review(self.script))
        self.assertEqual(report["retry_shots"], [])
        self.review.assert_called_once_with(self.video, self.script, self.words, self.manifest, SECRET)
        quality.require_pass(report, self.video)
        self.video.write_bytes(b"modified after approval")
        with self.assertRaises(RuntimeError):
            quality.require_pass(report, self.video)

    def test_only_shot_failures_uncertainty_or_low_confidence_allow_retry(self):
        for field, value in (("status", "fail"), ("status", "uncertain"), ("confidence", 0.899)):
            with self.subTest(field=field, value=value):
                review = sample_review(self.script)
                review["shots"][2][field] = value
                self.review.return_value = review
                report = self.inspect()
                self.assertEqual(report["decision"], "hold")
                self.assertEqual(report["review"], review)
                self.assertEqual(report["retry_shots"], [{"scene_index": 1, "shot_index": 1}])
                with self.assertRaises(RuntimeError):
                    quality.require_pass(report, self.video)

    def test_global_rejection_never_retries_even_with_failed_shots(self):
        for name in CHECKS:
            for field, value in (("status", "fail"), ("status", "uncertain"), ("confidence", 0.899)):
                with self.subTest(check=name, field=field, value=value):
                    review = sample_review(self.script)
                    review["shots"][0]["status"] = "fail"
                    review["checks"][name][field] = value
                    self.review.return_value = review
                    report = self.inspect()
                    self.assertEqual(report["decision"], "hold")
                    self.assertEqual(report["retry_shots"], [])

    def test_malformed_reviews_are_persisted_as_holds_without_retry(self):
        for name, review in malformed_reviews(self.script):
            with self.subTest(case=name):
                self.review.return_value = review
                report = self.inspect()
                self.assertEqual(report["decision"], "hold")
                self.assertIsNone(report["review"])
                self.assertEqual(report["retry_shots"], [])
                self.assertTrue(report["reason"])

    def test_missing_key_or_missing_technical_pass_never_requests_review(self):
        for checks, key in ((TECHNICAL_PASS, ""), ([], SECRET),
                            ([{"name": "decode", "passed": False, "detail": "Bad media."}], SECRET)):
            with self.subTest(checks=checks, key_present=bool(key)):
                self.technical.return_value = checks
                report = self.inspect(key)
                self.assertEqual(report["decision"], "hold")
                self.assertEqual(report["technical"], checks)
                self.assertIsNone(report["review"])
                self.assertEqual(report["retry_shots"], [])
                self.review.assert_not_called()

    def test_request_exception_starts_with_persisted_hold_and_does_not_leak_secret(self):
        initial_reports = []

        def fail_request(*args):
            initial_reports.append(json.loads(self.report_path.read_text(encoding="utf-8")))
            raise requests.ConnectionError("https://example.invalid/?key=" + SECRET)

        self.review.side_effect = fail_request
        report = self.inspect()
        self.assertEqual(len(initial_reports), 1)
        self.assertEqual(initial_reports[0]["decision"], "hold")
        self.assertEqual(initial_reports[0]["retry_shots"], [])
        self.assertEqual(report["decision"], "hold")
        self.assertEqual(report["retry_shots"], [])
        self.assertIsNone(report["review"])
        self.review.assert_called_once()

    def test_technical_exception_blocks_external_review_and_hides_exception_text(self):
        self.technical.side_effect = RuntimeError(SECRET)
        report = self.inspect()
        self.assertEqual(report["decision"], "hold")
        self.assertEqual(report["retry_shots"], [])
        self.review.assert_not_called()

    def test_unavailable_inspector_holds_without_retry(self):
        self.review.side_effect = inspector.InspectionUnavailable("Inspection service unavailable.")
        report = self.inspect()
        self.assertEqual(report["decision"], "hold")
        self.assertEqual(report["retry_shots"], [])
        self.assertIsNone(report["review"])


class PipelineQualityTests(unittest.TestCase):
    def setUp(self):
        self.stack = ExitStack()
        self.addCleanup(self.stack.close)
        self.root = Path(self.stack.enter_context(tempfile.TemporaryDirectory()))
        self.content = self.root / "content"
        self.content.mkdir()
        self.script = sample_script()
        self.calendar = self.content / "calendar.json"
        self.calendar.write_text(json.dumps([self.script]), encoding="utf-8")
        self.state = self.content / "state.json"
        self.original_state = b'{"next_index": 0, "preserved": true}\n'
        self.state.write_bytes(self.original_state)
        self.argv = ["pipeline.run"]
        self.exclusions = []
        self.output = io.StringIO()
        for context in (
            patch.object(run, "CONTENT", self.content), patch.object(run, "OUTPUT", self.root / "output"),
            patch("sys.argv", self.argv), patch("sys.stdout", self.output), patch("sys.stderr", self.output),
            patch.dict("os.environ", {name: SECRET for name in (
                "PIXABAY_API_KEY", "GEMINI_API_KEY", "YT_CLIENT_ID", "YT_CLIENT_SECRET", "YT_REFRESH_TOKEN",
            )}, clear=True),
            patch.object(run.assemble, "get_duration", return_value=2),
        ):
            self.stack.enter_context(context)
        self.speech = self.stack.enter_context(patch.object(run.tts, "synthesize", return_value=sample_words()))
        self.sources = self.stack.enter_context(patch.object(run.footage, "fetch_scenes", side_effect=self.fetch))
        self.render = self.stack.enter_context(patch.object(run.assemble, "assemble", side_effect=self.render_video))
        self.technical = self.stack.enter_context(patch.object(quality, "technical_checks", return_value=TECHNICAL_PASS))
        self.review = self.stack.enter_context(patch.object(inspector, "review", return_value=sample_review(self.script)))
        self.upload = self.stack.enter_context(patch.object(run.upload, "upload", side_effect=self.upload_approved))

    def fetch(self, scenes, api_key, workdir, excluded_ids=None):
        self.exclusions.append(deepcopy(excluded_ids))
        paths, sources = [], []
        for i, scene in enumerate(scenes):
            paths.append([])
            for j, shot in enumerate(scene["shots"]):
                video_id = shot.get("approved_video_id", 10 * (i + 1) + j)
                if video_id in excluded_ids.get((i, j), set()):
                    video_id += 100
                paths[-1].append(workdir / f"source-{video_id}.mp4")
                sources.append({"scene_index": i, "shot_index": j, "video_id": video_id,
                                "source_url": f"https://pixabay.com/videos/{video_id}/", "creator": "test-creator"})
        return paths, sources

    def render_video(self, scenes, words, voice, ass, video):
        video.write_bytes(video.parent.name.encode("ascii"))
        return video

    def upload_approved(self, video, *args):
        report = json.loads((video.parent / "inspection" / "quality-report.json").read_text(encoding="utf-8"))
        self.assertEqual(report["decision"], "pass")
        self.assertEqual(report["video_sha256"], hashlib.sha256(video.read_bytes()).hexdigest())
        self.assertEqual(self.state.read_bytes(), self.original_state)
        return "mock-video-id"

    def reports(self):
        return [json.loads(path.read_text(encoding="utf-8")) for path in sorted(
            (self.root / "output").glob("*/attempt-*/inspection/quality-report.json")
        )]

    def fail_shot(self):
        review = sample_review(self.script)
        review["shots"][2]["status"] = "fail"
        return review

    def assert_held(self, attempts):
        with self.assertRaises(RuntimeError):
            run.main()
        self.upload.assert_not_called()
        self.assertEqual(self.state.read_bytes(), self.original_state)
        self.assertEqual(self.render.call_count, attempts)
        self.assertEqual(self.sources.call_count, attempts)
        self.assertEqual([report["decision"] for report in self.reports()], ["hold"] * attempts)
        self.assertNotIn(SECRET, self.output.getvalue())

    def test_real_gate_pass_uploads_once_then_advances_state(self):
        run.main()
        self.upload.assert_called_once()
        self.review.assert_called_once()
        self.technical.assert_called_once()
        self.render.assert_called_once()
        self.assertEqual(json.loads(self.state.read_text(encoding="utf-8")), {"next_index": 1, "preserved": True})
        self.assertEqual(self.reports()[0]["review"], sample_review(self.script))

    def test_dry_run_executes_real_gate_and_persists_approval_without_upload(self):
        self.argv.append("--dry-run")
        with patch.dict("os.environ", {"PIXABAY_API_KEY": SECRET, "GEMINI_API_KEY": SECRET}, clear=True):
            run.main()
        self.upload.assert_not_called()
        self.review.assert_called_once()
        self.technical.assert_called_once()
        self.assertEqual(self.reports()[0]["decision"], "pass")
        self.assertEqual(self.state.read_bytes(), self.original_state)

    def test_global_failure_blocks_upload_state_and_visual_retry(self):
        review = self.fail_shot()
        review["checks"]["editorial"]["status"] = "uncertain"
        self.review.return_value = review
        self.assert_held(1)
        self.review.assert_called_once()
        self.assertEqual(self.reports()[0]["retry_shots"], [])

    def test_technical_failure_blocks_review_upload_state_and_retry(self):
        self.technical.return_value = [{"name": "decode", "passed": False, "detail": "Bad media."}]
        self.assert_held(1)
        self.review.assert_not_called()
        self.assertEqual(self.reports()[0]["retry_shots"], [])

    def test_visual_failure_excludes_only_rejected_source_then_reinspects_new_render(self):
        self.review.side_effect = [self.fail_shot(), sample_review(self.script)]
        run.main()
        self.assertEqual(self.exclusions, [{}, {(1, 1): {21}}])
        self.assertEqual(self.render.call_count, 2)
        self.assertEqual(self.technical.call_count, 2)
        self.assertEqual(self.review.call_count, 2)
        self.speech.assert_called_once()
        self.upload.assert_called_once()
        self.assertEqual(json.loads(self.state.read_text(encoding="utf-8"))["next_index"], 1)
        self.assertEqual([report["decision"] for report in self.reports()], ["hold", "pass"])
        first, second = self.review.call_args_list
        self.assertNotEqual(first.args[0], second.args[0])
        self.assertEqual(self.upload.call_args.args[0], second.args[0])
        self.assertEqual([item["video_id"] for item in first.args[3]["sources"]], [10, 20, 21, 22])
        self.assertEqual([item["video_id"] for item in second.args[3]["sources"]], [10, 20, 121, 22])

    def test_repeated_visual_failure_stops_after_two_renders_without_upload_or_state(self):
        self.review.return_value = self.fail_shot()
        self.assert_held(2)
        self.assertEqual(self.review.call_count, 2)
        self.assertEqual(self.exclusions, [{}, {(1, 1): {21}}])

    def test_rejected_pinned_footage_is_not_replaced(self):
        self.script["scenes"][1]["shots"][1]["approved_video_id"] = 21
        self.calendar.write_text(json.dumps([self.script]), encoding="utf-8")
        self.review.return_value = self.fail_shot()
        self.assert_held(1)
        self.assertEqual(self.exclusions, [{}])

    def test_modified_render_cannot_reach_upload_even_with_passing_review(self):
        def modify_video(video, *args):
            video.write_bytes(b"modified during review")
            return sample_review(self.script)

        self.review.side_effect = modify_video
        with self.assertRaisesRegex(RuntimeError, "exact video"):
            run.main()
        self.assertEqual(self.reports()[0]["decision"], "pass")
        self.upload.assert_not_called()
        self.assertEqual(self.state.read_bytes(), self.original_state)
        self.render.assert_called_once()


class FootageExclusionTests(unittest.TestCase):
    def test_excluded_candidate_is_skipped_only_for_its_shot(self):
        hits = [{"id": i, "tags": "private jet", "pageURL": "https://pixabay.com/", "user": "test-creator",
                 "videos": {"medium": {"width": 1920, "url": f"https://cdn.pixabay.com/{i}.mp4"}}}
                for i in (1, 2)]
        shot = sample_script()["scenes"][0]
        exclusions = {(0, 0): {1}}
        with tempfile.TemporaryDirectory() as directory, patch.object(footage, "_search", return_value=hits) as search, patch.object(
            footage, "_download", side_effect=lambda url, path: path
        ) as download:
            scenes, sources = footage.fetch_scenes([deepcopy(shot), deepcopy(shot)], SECRET, Path(directory), exclusions)
        self.assertEqual([source["video_id"] for source in sources], [2, 1])
        self.assertEqual([paths[0].name for paths in scenes], ["pixabay_2.mp4", "pixabay_1.mp4"])
        self.assertEqual(download.call_count, 2)
        self.assertEqual(download.call_args_list[0].args[0], "https://cdn.pixabay.com/2.mp4")
        search.assert_called_once()
        self.assertEqual(exclusions, {(0, 0): {1}})

    def test_excluded_pinned_or_all_candidates_never_fall_back(self):
        hits = [{"id": i, "tags": "private jet",
                 "videos": {"medium": {"width": 1920, "url": f"https://cdn.pixabay.com/{i}.mp4"}}}
                for i in (1, 2)]
        for pinned in (False, True):
            with self.subTest(pinned=pinned), tempfile.TemporaryDirectory() as directory, patch.object(
                footage, "_search", return_value=hits
            ), patch.object(footage, "_download") as download:
                scene = sample_script()["scenes"][0]
                if pinned:
                    scene["shots"][0]["approved_video_id"] = 1
                with self.assertRaises(RuntimeError):
                    footage.fetch_scenes([scene], SECRET, Path(directory), {(0, 0): {1} if pinned else {1, 2}})
                download.assert_not_called()


if __name__ == "__main__":
    unittest.main()
