import json
import os
import shutil
import subprocess
import tempfile
import unittest
from pathlib import Path

from pipeline import assemble, quality


@unittest.skipUnless(shutil.which("ffmpeg") and shutil.which("ffprobe"), "Full FFmpeg and ffprobe are required")
class RenderTests(unittest.TestCase):
    def test_blank_frozen_and_silent_video_is_rejected(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            video = root / "short.mp4"
            subprocess.run([
                "ffmpeg", "-y", "-loglevel", "error", "-f", "lavfi", "-i",
                "color=c=black:s=1080x1920:r=30", "-f", "lavfi", "-i",
                "anullsrc=r=44100:cl=mono", "-t", "3", "-c:v", "libx264",
                "-preset", "ultrafast", "-pix_fmt", "yuv420p", "-c:a", "aac", str(video),
            ], check=True)
            words = [
                {"text": "Jet", "start": 0.1, "end": 0.4, "line_index": 0},
                {"text": "Travel", "start": 1, "end": 1.4, "line_index": 1},
            ]
            script = {"id": "bad", "hook": "Jet", "body": [], "cta": "Travel", "scenes": [{"shots": [{}]}] * 2}
            manifest = {
                "script_id": "bad", "scenes": [dict(timing, narration=line) for timing, line in zip(
                    assemble.scene_ranges(words, 3, 2), ["Jet", "Travel"],
                )],
                "sources": [{"scene_index": i, "shot_index": 0, "video_id": i + 1,
                             "source_url": "https://pixabay.com/", "creator": "test"} for i in range(2)],
            }
            assemble.build_ass(words, root / "captions.ass")
            assemble.build_srt(words, root / "captions.srt")
            checks = quality.technical_checks(video, script, words, manifest, root)
            results = {item["name"]: item["passed"] for item in checks}
            self.assertTrue(results["decode"])
            for name in ("black_frames", "frozen_frames", "silence", "audio_levels"):
                self.assertFalse(results[name], name)

    def test_portrait_montage_captions_scene_cuts_and_audio(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            clips = []
            for color in ("red", "green", "blue", "yellow"):
                clip = root / f"{color}.mp4"
                subprocess.run([
                    "ffmpeg", "-y", "-loglevel", "error", "-f", "lavfi", "-i",
                    f"color=c={color}:s=640x360:r=30", "-t", "0.3",
                    "-c:v", "libx264", "-pix_fmt", "yuv420p", str(clip),
                ], check=True)
                clips.append(clip)
            audio = root / "voice.m4a"
            subprocess.run([
                "ffmpeg", "-y", "-loglevel", "error", "-f", "lavfi", "-i",
                "sine=frequency=440:sample_rate=44100", "-t", "3.2", str(audio),
            ], check=True)
            words = [
                {"text": "PRIVATE", "start": 0.1, "end": 0.4, "line_index": 0},
                {"text": "JET", "start": 0.5, "end": 0.7, "line_index": 0},
                {"text": "THREE", "start": 0.9, "end": 1.4, "line_index": 1},
                {"text": "DESTINATIONS", "start": 1.5, "end": 2.1, "line_index": 1},
                {"text": "TOGETHER", "start": 2.4, "end": 2.9, "line_index": 2},
            ]
            ass = assemble.build_ass(words, root / "captions.ass")
            video = assemble.assemble(
                [[clips[0]], clips[1:], [clips[0]]], words, audio, ass, root / "short.mp4"
            )
            result = subprocess.run([
                "ffprobe", "-v", "error", "-show_streams", "-show_format", "-of", "json", str(video),
            ], check=True, capture_output=True, text=True)
            info = json.loads(result.stdout)
            video_stream = next(stream for stream in info["streams"] if stream["codec_type"] == "video")
            self.assertEqual((video_stream["width"], video_stream["height"]), (1080, 1920))
            self.assertTrue(any(stream["codec_type"] == "audio" for stream in info["streams"]))
            self.assertAlmostEqual(float(info["format"]["duration"]), 3.2, delta=0.08)

            def pixel(time, y):
                result = subprocess.run([
                    "ffmpeg", "-v", "error", "-ss", str(time), "-i", str(video),
                    "-vf", f"crop=2:2:10:{y},format=rgb24", "-frames:v", "1",
                    "-f", "rawvideo", "pipe:1",
                ], check=True, capture_output=True)
                return tuple(result.stdout[:3])

            self.assertGreater(pixel(0.75, 100)[0], 200)
            self.assertGreater(pixel(1.1, 100)[1], 90)
            self.assertGreater(pixel(1.1, 900)[2], 200)
            bottom = pixel(1.1, 1700)
            self.assertGreater(bottom[0], 200)
            self.assertGreater(bottom[1], 200)
            self.assertGreater(pixel(2.6, 100)[0], 200)

            script = {
                "id": "render-test", "hook": "PRIVATE JET", "body": ["THREE DESTINATIONS"],
                "cta": "TOGETHER", "scenes": [{"shots": [{}] * count} for count in (1, 3, 1)],
            }
            manifest = {
                "script_id": script["id"],
                "scenes": [dict(timing, narration=line) for timing, line in zip(
                    assemble.scene_ranges(words, 3.2, 3), [script["hook"], *script["body"], script["cta"]],
                )],
                "sources": [{
                    "scene_index": i, "shot_index": j, "video_id": i * 3 + j + 1,
                    "source_url": "https://pixabay.com/", "creator": "test",
                } for i, scene in enumerate(script["scenes"]) for j in range(len(scene["shots"]))],
            }
            assemble.build_srt(words, root / "captions.srt")
            inspection = root / "inspection"
            inspection.mkdir()
            checks = quality.technical_checks(video, script, words, manifest, inspection)
            self.assertTrue(all(item["passed"] for item in checks), checks)
            (root / "captions.srt").write_text("WRONG CAPTIONS", encoding="utf-8")
            checks = quality.technical_checks(video, script, words, manifest, inspection)
            self.assertFalse(next(item["passed"] for item in checks if item["name"] == "caption_files"))

            if os.environ.get("RENDER_PREVIEW_DIR"):
                destination = Path(os.environ["RENDER_PREVIEW_DIR"])
                destination.mkdir(parents=True, exist_ok=True)
                shutil.copy2(video, destination / "layout-test.mp4")
                subprocess.run([
                    "ffmpeg", "-y", "-v", "error", "-ss", "1.1", "-i", str(video),
                    "-frames:v", "1", str(destination / "layout-test.png"),
                ], check=True)


if __name__ == "__main__":
    unittest.main()
