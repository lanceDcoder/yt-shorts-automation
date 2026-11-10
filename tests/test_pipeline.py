import asyncio
import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import requests

from pipeline import assemble, footage, run, tts


def boundary(text, start, duration):
    return {"text": text, "offset": round(start * 10_000_000), "duration": round(duration * 10_000_000)}


def word(text, start, end, line=0):
    return {"text": text, "start": start, "end": end, "line_index": line}


def shot(query="private jet"):
    return {"query": query, "required_tags": [["jet", "aircraft"], ["private", "business"]]}


def hit(video_id, tags="private jet, aircraft"):
    return {
        "id": video_id, "tags": tags, "pageURL": "https://pixabay.com/", "user": "test-creator",
        "videos": {"medium": {"width": 1920, "height": 1080, "url": "https://cdn.pixabay.com/video/test.mp4"}},
    }


class SpeechTests(unittest.TestCase):
    def test_word_times_and_scene_assignment(self):
        words = tts.align_words(
            ["Private-jet travel.", "Let's go!"],
            [boundary("Private", 0.1, 0.4), boundary("jet", 0.5, 0.2),
             boundary("travel", 0.7, 0.5), boundary("Let&#x27;s", 1.6, 0.3), boundary("go", 1.9, 0.2)],
        )
        self.assertEqual([item["line_index"] for item in words], [0, 0, 0, 1, 1])
        self.assertEqual(words[3]["text"], "Let's")
        self.assertAlmostEqual(words[3]["start"], 1.6)
        self.assertAlmostEqual(words[-1]["end"], 2.1)

    def test_missing_or_mismatched_timestamps_fail(self):
        for boundaries in ([], [boundary("house", 0, 1)], [boundary("private", 0, 1)]):
            with self.subTest(boundaries=boundaries), self.assertRaises(ValueError):
                tts.align_words(["private jet"], boundaries)

    def test_invalid_timing_fails(self):
        for boundaries in (
            [boundary("jet", 0, 0)],
            [boundary("private", 0, 1), boundary("jet", 0.5, 0.1)],
        ):
            with self.subTest(boundaries=boundaries), self.assertRaises(ValueError):
                tts.align_words(["jet"] if len(boundaries) == 1 else ["private jet"], boundaries)

    def test_stream_requests_word_boundaries_and_saves_audio(self):
        class Communication:
            async def stream(self):
                yield {"type": "audio", "data": b"audio"}
                yield {"type": "WordBoundary", **boundary("Jet", 0.1, 0.2)}

        with tempfile.TemporaryDirectory() as directory, patch(
            "pipeline.tts.edge_tts.Communicate", return_value=Communication()
        ) as communicate:
            path = Path(directory) / "voice.mp3"
            words = asyncio.run(tts._render(["Jet."], path))
            self.assertEqual(path.read_bytes(), b"audio")
            self.assertEqual(communicate.call_args.kwargs["boundary"], "WordBoundary")
            self.assertEqual(words[0]["line_index"], 0)


class CaptionTests(unittest.TestCase):
    def test_highlights_use_actual_unequal_word_durations(self):
        words = [word("PRIVATE", 0.1, 0.6), word("JET", 0.8, 1.0)]
        with tempfile.TemporaryDirectory() as directory:
            path = assemble.build_ass(words, Path(directory) / "captions.ass")
            text = path.read_text(encoding="utf-8")
            self.assertIn("0:00:00.10,0:00:00.60", text)
            self.assertIn(r"{\c&H00D7FF&}PRIVATE{\c&HFFFFFF&} JET", text)
            self.assertIn("0:00:00.60,0:00:00.80,Cap,,0,0,0,,PRIVATE JET", text)
            self.assertIn(r"PRIVATE {\c&H00D7FF&}JET{\c&HFFFFFF&}", text)
            self.assertIn("0:00:00.80,0:00:01.00", text)

    def test_groups_do_not_cross_scenes_and_limit_word_count(self):
        words = [word(str(index), index, index + 0.5, int(index >= 5)) for index in range(9)]
        groups = list(assemble.caption_groups(words))
        self.assertEqual([len(group) for group in groups], [4, 1, 4])
        self.assertTrue(all(len({item["line_index"] for item in group}) == 1 for group in groups))

    def test_time_rounding_and_caption_escaping(self):
        self.assertEqual(assemble._fmt_time(59.999), "0:01:00.00")
        self.assertEqual(assemble._clean("{\\pos(0,0)}\nJET"), "(/POS(0,0)) JET")
        with self.assertRaises(ValueError):
            assemble.build_ass([], Path("unused.ass"))

    def test_srt_uses_timestamps(self):
        with tempfile.TemporaryDirectory() as directory:
            text = assemble.build_srt(
                [word("Private", 0.13, 0.7), word("jet", 0.8, 1.234)],
                Path(directory) / "captions.srt",
            ).read_text(encoding="utf-8")
            self.assertIn("00:00:00,130 --> 00:00:01,234", text)
            self.assertIn("Private jet", text)


class SceneTests(unittest.TestCase):
    def test_scene_changes_follow_speech_not_equal_slices(self):
        words = [word("Jet", 0.1, 0.9), word("Cabin", 1.3, 1.8, 1), word("Islands", 4.5, 4.9, 2)]
        self.assertEqual(assemble.scene_ranges(words, 6.0, 3), [
            {"start": 0.0, "end": 1.3}, {"start": 1.3, "end": 4.5}, {"start": 4.5, "end": 6.0},
        ])

    def test_oversized_audio_is_rejected_not_truncated(self):
        for duration in (30.1, 34, float("nan"), 0):
            with self.subTest(duration=duration), self.assertRaises(ValueError):
                assemble.scene_ranges([word("Jet", 0, 1)], duration, 1)

    def test_missing_scene_timing_fails(self):
        with self.assertRaises(ValueError):
            assemble.scene_ranges([word("Jet", 0, 1)], 2, 2)

    def test_montage_filters_and_short_clip_looping(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            scenes = [[root / "jet.mp4"], [root / f"destination-{i}.mp4" for i in range(3)]]
            with patch("pipeline.assemble.get_duration", return_value=3), patch("pipeline.assemble.subprocess.run") as execute:
                assemble.assemble(
                    scenes, [word("Jet", 0, 0.8), word("Places", 1, 2.5, 1)],
                    root / "voice.mp3", root / "captions.ass", root / "short.mp4",
                )
            command = execute.call_args.args[0]
            filters = command[command.index("-filter_complex") + 1]
            self.assertIn("vstack=inputs=3", filters)
            self.assertIn("scale=1080:640", filters)
            self.assertIn("trim=end_frame=30", filters)
            self.assertIn("trim=end_frame=60", filters)
            self.assertEqual(command.count("-stream_loop"), 4)


class FootageTests(unittest.TestCase):
    def test_interior_needs_aircraft_and_cabin_tags(self):
        groups = [["jet", "aircraft"], ["interior", "cabin"]]
        self.assertFalse(footage._matches(hit(1, "luxury, house, interior"), groups))
        self.assertFalse(footage._matches(hit(1, "jet, runway"), groups))
        self.assertFalse(footage._matches(hit(1, "jetty, cabin"), groups))
        self.assertTrue(footage._matches(hit(1, "aircraft, cabin"), groups))

    def test_no_generic_fallback(self):
        with tempfile.TemporaryDirectory() as directory, patch(
            "pipeline.footage._search", return_value=[hit(1, "house, construction")]
        ) as search, patch("pipeline.footage._download") as download:
            with self.assertRaisesRegex(RuntimeError, "unrelated footage is not substituted"):
                footage.fetch_scenes([{"shots": [shot()]}], "test-key", Path(directory))
            self.assertEqual(search.call_count, 1)
            self.assertEqual(search.call_args.kwargs["q"], "private jet")
            download.assert_not_called()

    def test_reviewed_id_is_pinned_and_does_not_search_replacements(self):
        approved = dict(shot(), approved_video_id=7)
        with tempfile.TemporaryDirectory() as directory, patch(
            "pipeline.footage._search", return_value=[hit(99), hit(7, "manually reviewed")]
        ) as search, patch("pipeline.footage._download", side_effect=lambda url, path: path):
            _, manifest = footage.fetch_scenes([{"shots": [approved]}], "test-key", Path(directory))
            self.assertEqual(search.call_args.kwargs, {"id": 7})
            self.assertEqual(manifest[0]["video_id"], 7)
            self.assertTrue(manifest[0]["approved"])

    def test_scene_count_and_optional_pinned_id(self):
        scenes = [{"shots": [shot()]}]
        footage.validate_scenes(scenes, 1)
        with self.assertRaises(ValueError):
            footage.validate_scenes(scenes, 2)
        scenes[0]["shots"][0]["approved_video_id"] = 9
        footage.validate_scenes(scenes, 1)
        scenes[0]["shots"][0]["approved_video_id"] = -1
        with self.assertRaises(ValueError):
            footage.validate_scenes(scenes, 1)

    def test_missing_reviewed_video_does_not_get_replaced(self):
        with tempfile.TemporaryDirectory() as directory, patch(
            "pipeline.footage._search", return_value=[hit(99)]
        ) as search, patch("pipeline.footage._download") as download:
            with self.assertRaises(RuntimeError):
                footage.fetch_scenes(
                    [{"shots": [dict(shot(), approved_video_id=7)]}], "test-key", Path(directory)
                )
            self.assertEqual(search.call_count, 1)
            download.assert_not_called()

    def test_montage_uses_distinct_sources(self):
        with tempfile.TemporaryDirectory() as directory, patch(
            "pipeline.footage._search", return_value=[hit(2), hit(1), hit(3)]
        ) as search, patch("pipeline.footage._download", side_effect=lambda url, path: path):
            scenes, manifest = footage.fetch_scenes(
                [{"shots": [shot(), shot(), shot()]}], "test-key", Path(directory)
            )
            self.assertEqual(len(set(scenes[0])), 3)
            self.assertEqual([source["video_id"] for source in manifest], [1, 2, 3])
            self.assertEqual(search.call_count, 1)

    def test_request_failure_does_not_leak_key(self):
        with patch("pipeline.footage.requests.get", side_effect=requests.ConnectionError("url?key=SECRET")):
            with self.assertRaises(RuntimeError) as error:
                footage._search("SECRET", q="jet")
            self.assertNotIn("SECRET", str(error.exception))

    def test_download_rejects_untrusted_host(self):
        with self.assertRaises(ValueError):
            footage._download("http://localhost/private", Path("unused.mp4"))


class PipelineTests(unittest.TestCase):
    def test_all_scripts_have_one_scene_per_line(self):
        calendar = json.loads((run.CONTENT / "calendar.json").read_text(encoding="utf-8"))
        self.assertEqual(len(calendar), 20)
        for script in calendar:
            with self.subTest(script=script["id"]):
                footage.validate_scenes(script["scenes"], len(script["body"]) + 2)
                self.assertNotIn("footage_keywords", script)
        self.assertEqual(len(calendar[0]["scenes"][3]["shots"]), 3)

    def test_dry_run_never_uploads_or_advances_state(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            content = root / "content"
            content.mkdir()
            script = {
                "id": "test", "title": "Test", "description": "Test",
                "hook": "Jet", "body": [], "cta": "Travel", "scenes": [{"shots": [shot()]}] * 2,
            }
            (content / "calendar.json").write_text(json.dumps([script]), encoding="utf-8")
            state = content / "state.json"
            state.write_text('{"next_index": 0}', encoding="utf-8")
            original = state.read_bytes()
            words = [word("Jet", 0.1, 0.5), word("Travel", 1, 1.8, 1)]
            with patch.object(run, "CONTENT", content), patch.object(run, "OUTPUT", root / "output"), patch(
                "sys.argv", ["pipeline.run", "--dry-run"]
            ), patch.dict("os.environ", {"PIXABAY_API_KEY": "test-key", "GEMINI_API_KEY": "test-key"}), patch(
                "pipeline.run.tts.synthesize", return_value=words
            ), patch("pipeline.run.assemble.get_duration", return_value=2), patch(
                "pipeline.run.footage.fetch_scenes", return_value=([[root / "jet.mp4"]] * 2, [])
            ), patch("pipeline.run.assemble.assemble", return_value=root / "short.mp4"), patch(
                "pipeline.run.quality.inspect", return_value={"decision": "pass"}
            ), patch("pipeline.run.quality.require_pass"), patch("pipeline.run.upload.upload") as upload:
                run.main()
            upload.assert_not_called()
            self.assertEqual(state.read_bytes(), original)
            self.assertEqual(len(list((root / "output").glob("*/attempt-1/captions.srt"))), 1)
            self.assertEqual(len(list((root / "output").glob("*/attempt-1/footage_manifest.json"))), 1)


if __name__ == "__main__":
    unittest.main()
