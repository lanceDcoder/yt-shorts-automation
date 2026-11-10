import hashlib
import json
import math
import re
import subprocess
from fractions import Fraction
from urllib.parse import urlsplit

from . import assemble, config, inspector, tts

MIN_CONFIDENCE = 0.9
REVIEW_CHECKS = ("captions", "audio", "continuity", "editorial")


def video_hash(video):
    digest = hashlib.sha256()
    with video.open("rb") as source:
        for chunk in iter(lambda: source.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def technical_checks(video, script, words, manifest, workdir):
    checks = []

    def record(name, passed, detail):
        checks.append({"name": name, "passed": bool(passed), "detail": detail})

    result = subprocess.run([
        "ffprobe", "-v", "error", "-show_streams", "-show_format", "-of", "json", str(video),
    ], capture_output=True, text=True, check=True, timeout=60)
    info = json.loads(result.stdout)
    videos = [stream for stream in info["streams"] if stream["codec_type"] == "video"]
    audios = [stream for stream in info["streams"] if stream["codec_type"] == "audio"]
    record("streams", len(videos) == len(audios) == 1, "Exactly one video and one audio stream required.")
    if not all(item["passed"] for item in checks):
        return checks
    visual, audio = videos[0], audios[0]
    duration = float(info["format"]["duration"])
    video_duration = float(visual.get("duration", "nan"))
    audio_duration = float(audio.get("duration", "nan"))
    record("duration", math.isfinite(duration) and 0 < duration <= config.MAX_DURATION,
           f"Final duration: {duration:.3f}s; limit: {config.MAX_DURATION:.0f}s.")
    record("portrait", (visual["width"], visual["height"]) == (config.WIDTH, config.HEIGHT),
           f"Resolution: {visual['width']}x{visual['height']}.")
    record("encoding", visual["codec_name"] == "h264" and visual.get("pix_fmt") == "yuv420p"
           and audio["codec_name"] == "aac" and visual.get("sample_aspect_ratio") == "1:1"
           and abs(float(Fraction(visual["avg_frame_rate"])) - config.FPS) < 0.01,
           "H.264, yuv420p, square pixels, 30fps and AAC required.")
    record("av_duration", math.isfinite(video_duration) and math.isfinite(audio_duration)
           and abs(video_duration - audio_duration) <= 0.12,
           f"Video/audio lengths: {video_duration:.3f}s / {audio_duration:.3f}s.")
    if not all(item["passed"] for item in checks):
        return checks

    lines = [script["hook"], *script["body"], script["cta"]]
    aligned = tts.align_words(lines, [{
        "text": word["text"], "offset": round(word["start"] * 10_000_000),
        "duration": round((word["end"] - word["start"]) * 10_000_000),
    } for word in words])
    ranges = assemble.scene_ranges(words, duration, len(lines))
    record("speech_timing", [word["line_index"] for word in aligned] == [word["line_index"] for word in words]
           and words[-1]["end"] <= min(video_duration, audio_duration) + 0.04,
           "Every scripted word needs ordered timestamps within the final audio and video.")
    expected_ass = assemble.build_ass(words, workdir / "expected-captions.ass")
    expected_srt = assemble.build_srt(words, workdir / "expected-captions.srt")
    record("caption_files", (video.parent / "captions.ass").read_bytes() == expected_ass.read_bytes()
           and (video.parent / "captions.srt").read_bytes() == expected_srt.read_bytes(),
           "Subtitle files must exactly match the speech timestamps; rendered readability is reviewed separately.")

    expected = {(i, j) for i, scene in enumerate(script["scenes"]) for j in range(len(scene["shots"]))}
    sources = manifest["sources"]
    actual = [(source["scene_index"], source["shot_index"]) for source in sources]
    traceable = len(actual) == len(expected) and set(actual) == expected
    for source in sources:
        url = urlsplit(source.get("source_url") or "")
        traceable = traceable and type(source.get("video_id")) is int and source["video_id"] > 0
        traceable = traceable and bool(source.get("creator")) and url.scheme == "https"
        traceable = traceable and (url.hostname == "pixabay.com" or (url.hostname or "").endswith(".pixabay.com"))
    for i in range(len(script["scenes"])):
        ids = [source["video_id"] for source in sources if source["scene_index"] == i]
        traceable = traceable and len(ids) == len(set(ids))
    record("source_traceability", traceable, "Each shot needs a distinct, attributable Pixabay source; this is not a legal license audit.")
    record("scene_manifest", manifest["script_id"] == script["id"] and len(manifest["scenes"]) == len(ranges)
           and all(abs(scene["start"] - timing["start"]) <= 0.04
                   and abs(scene["end"] - timing["end"]) <= 0.12 and scene["narration"] == line
                   for scene, timing, line in zip(manifest["scenes"], ranges, lines)),
           "Scene boundaries and narration must match the rendered timeline.")

    result = subprocess.run([
        "ffmpeg", "-hide_banner", "-nostdin", "-v", "info", "-xerror", "-i", str(video),
        "-map", "0:v:0", "-map", "0:a:0",
        "-vf", "blackdetect=d=0.25:pic_th=0.98:pix_th=0.10,freezedetect=n=-60dB:d=2",
        "-af", "silencedetect=n=-45dB:d=1.2,volumedetect", "-f", "null", "-",
    ], capture_output=True, text=True, timeout=180)
    log = result.stderr
    (workdir / "media-analysis.log").write_text(log, encoding="utf-8")
    record("decode", result.returncode == 0, "The complete video and audio must decode without errors.")
    record("black_frames", "black_start:" not in log, "No nearly black interval lasting at least 0.25s.")
    record("frozen_frames", "freeze_start:" not in log, "No frozen frame sequence lasting at least 2s.")
    record("silence", "silence_start:" not in log, "No audio gap below -45dB lasting at least 1.2s.")
    mean = re.search(r"mean_volume:\s*(-?[\d.]+|-[Ii]nf) dB", log)
    peak = re.search(r"max_volume:\s*(-?[\d.]+|-[Ii]nf) dB", log)
    levels_ok = bool(mean and peak and -35 <= float(mean[1]) <= -8 and -20 <= float(peak[1]) < -0.1)
    record("audio_levels", levels_ok, "Mean volume must be -35 to -8dB, with peak -20 to below -0.1dB.")
    return checks


def _validate_assessment(item, start, end):
    if item["status"] not in ("pass", "fail", "uncertain"):
        raise ValueError("Invalid inspection status.")
    confidence = item["confidence"]
    timestamp = item["timestamp"]
    if type(confidence) not in (int, float) or not math.isfinite(confidence) or not 0 <= confidence <= 1:
        raise ValueError("Invalid inspection confidence.")
    if type(timestamp) not in (int, float) or not math.isfinite(timestamp) or not start <= timestamp < end:
        raise ValueError("Inspection evidence is outside its scene.")
    if not isinstance(item["evidence"], str) or not item["evidence"].strip():
        raise ValueError("Inspection evidence is missing.")


def validate_review(review, script, manifest):
    if set(review) != {"shots", "checks"} or set(review["checks"]) != set(REVIEW_CHECKS):
        raise ValueError("Inspection did not cover every required category.")
    expected = {(i, j) for i, scene in enumerate(script["scenes"]) for j in range(len(scene["shots"]))}
    seen = set()
    for item in review["shots"]:
        if type(item["scene_index"]) is not int or type(item["shot_index"]) is not int:
            raise ValueError("Invalid inspection scene index.")
        key = (item["scene_index"], item["shot_index"])
        if key not in expected or key in seen:
            raise ValueError("Inspection duplicated or invented a shot.")
        seen.add(key)
        timing = manifest["scenes"][key[0]]
        _validate_assessment(item, timing["start"], timing["end"])
    if seen != expected:
        raise ValueError("Inspection skipped one or more shots.")
    for item in review["checks"].values():
        _validate_assessment(item, 0, manifest["scenes"][-1]["end"])


def _passed(item):
    return item["status"] == "pass" and item["confidence"] >= MIN_CONFIDENCE


def inspect(video, script, words, manifest, workdir, api_key):
    workdir.mkdir(parents=True, exist_ok=True)
    report_path = workdir / "quality-report.json"
    report = {
        "script_id": script["id"], "decision": "hold", "model": inspector.MODEL,
        "minimum_confidence": MIN_CONFIDENCE, "technical": [], "review": None, "retry_shots": [],
        "limitations": "AI review is fallible and samples video frames. Editorial screening is not independent fact-checking; source traceability is not a license audit.",
    }
    report_path.write_text(json.dumps(report, indent=2) + "\n", encoding="utf-8")
    try:
        report["video_sha256"] = video_hash(video)
        report["technical"] = technical_checks(video, script, words, manifest, workdir)
        if not report["technical"] or not all(check["passed"] for check in report["technical"]):
            report["reason"] = "Technical inspection failed. No external review or upload was attempted."
        elif not api_key:
            report["reason"] = "GEMINI_API_KEY is missing; semantic inspection is mandatory."
        else:
            review = inspector.review(video, script, words, manifest, api_key)
            validate_review(review, script, manifest)
            report["review"] = review
            global_pass = all(_passed(item) for item in review["checks"].values())
            shots_pass = all(_passed(item) for item in review["shots"])
            if global_pass and shots_pass:
                report["decision"] = "pass"
            else:
                report["reason"] = "The inspection agent rejected the video or could not confidently approve it."
                if global_pass:
                    report["retry_shots"] = [
                        {"scene_index": item["scene_index"], "shot_index": item["shot_index"]}
                        for item in review["shots"] if not _passed(item)
                    ]
    except inspector.InspectionUnavailable as exc:
        report["reason"] = str(exc)
    except Exception as exc:
        report["reason"] = f"Inspection could not be completed ({type(exc).__name__}); upload is blocked."
    report_path.write_text(json.dumps(report, indent=2, allow_nan=False) + "\n", encoding="utf-8")
    return report


def require_pass(report, video):
    if report["decision"] != "pass" or report.get("video_sha256") != video_hash(video):
        raise RuntimeError("Quality inspection did not approve this exact video; nothing was uploaded.")
