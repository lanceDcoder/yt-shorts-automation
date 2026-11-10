import argparse
import json
import os
import sys
from datetime import datetime, timezone
from pathlib import Path

from . import assemble, footage, quality, tts, upload

ROOT = Path(__file__).resolve().parent.parent
CONTENT = ROOT / "content"
OUTPUT = ROOT / "output"


def _load_json(path, default):
    if path.exists():
        with open(path, encoding="utf-8") as fh:
            return json.load(fh)
    return default


def _save_json(path, data):
    with open(path, "w", encoding="utf-8") as fh:
        json.dump(data, fh, indent=2)
        fh.write("\n")


def _require_env(names):
    missing = [n for n in names if not os.environ.get(n)]
    if missing:
        print(f"ERROR: missing required secrets: {', '.join(missing)}",
              file=sys.stderr)
        sys.exit(1)


def main():
    parser = argparse.ArgumentParser(description="Post a luxury YouTube Short.")
    parser.add_argument("--dry-run", action="store_true",
                        help="Assemble the video but do not upload or advance.")
    args = parser.parse_args()

    calendar = _load_json(CONTENT / "calendar.json", [])
    state = _load_json(CONTENT / "state.json", {"next_index": 0})
    index = state.get("next_index", 0)

    if not calendar:
        print("ERROR: content/calendar.json is empty.", file=sys.stderr)
        sys.exit(1)
    if index >= len(calendar):
        print(f"CALENDAR EXHAUSTED ({len(calendar)} scripts used). "
              "Add more scripts to content/calendar.json to keep posting.")
        return

    script = calendar[index]
    print(f"[{index + 1}/{len(calendar)}] {script['title']}")
    lines = [script["hook"]] + list(script["body"]) + [script["cta"]]
    footage.validate_scenes(script.get("scenes"), len(lines))
    _require_env(["PIXABAY_API_KEY", "GEMINI_API_KEY"])
    if not args.dry_run:
        _require_env(["YT_CLIENT_ID", "YT_CLIENT_SECRET", "YT_REFRESH_TOKEN"])

    run_dir = OUTPUT / datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%S%fZ")
    run_dir.mkdir(parents=True)
    voice = run_dir / "voice.mp3"
    words = tts.synthesize(lines, voice)
    duration = assemble.get_duration(voice)
    ranges = assemble.scene_ranges(words, duration, len(lines))
    print(f"Voiceover: {duration:.1f}s; {len(words)} timestamped words.")
    _save_json(run_dir / "word_timings.json", words)

    excluded_ids = {}
    for attempt in range(1, 3):
        workdir = run_dir / f"attempt-{attempt}"
        workdir.mkdir()
        scenes, sources = footage.fetch_scenes(
            script["scenes"], os.environ["PIXABAY_API_KEY"], workdir, excluded_ids=excluded_ids,
        )
        manifest = {
            "script_id": script["id"],
            "scenes": [dict(timing, narration=line) for timing, line in zip(ranges, lines)],
            "sources": sources,
        }
        _save_json(workdir / "footage_manifest.json", manifest)
        ass = assemble.build_ass(words, workdir / "captions.ass")
        assemble.build_srt(words, workdir / "captions.srt")
        video = assemble.assemble(scenes, words, voice, ass, workdir / "short.mp4")
        print(f"Assembled attempt {attempt}: {video}")
        report = quality.inspect(
            video, script, words, manifest, workdir / "inspection", os.environ["GEMINI_API_KEY"],
        )
        print(f"Quality decision: {report['decision']}; report: {workdir / 'inspection' / 'quality-report.json'}")
        if report["decision"] == "pass":
            break
        retry_shots = {(item["scene_index"], item["shot_index"]) for item in report["retry_shots"]}
        pinned = any(script["scenes"][i]["shots"][j].get("approved_video_id") for i, j in retry_shots)
        if attempt == 2 or not retry_shots or pinned:
            raise RuntimeError("Video held by quality inspection; no upload or content-state advance.")
        for source in sources:
            key = (source["scene_index"], source["shot_index"])
            if key in retry_shots:
                excluded_ids.setdefault(key, set()).add(source["video_id"])
        print("Replacing rejected footage and inspecting the entire new render once more.")

    quality.require_pass(report, video)

    description = script["description"]
    if "#Shorts" not in description:
        description += "\n\n#Shorts"

    if args.dry_run:
        print(f"DRY RUN passed inspection. Video saved to {video} (not uploaded).")
        return

    video_id = upload.upload(
        video, script["title"], description, script.get("tags", []),
        os.environ["YT_CLIENT_ID"], os.environ["YT_CLIENT_SECRET"],
        os.environ["YT_REFRESH_TOKEN"],
    )
    print(f"Uploaded: https://youtube.com/shorts/{video_id}")

    state["next_index"] = index + 1
    _save_json(CONTENT / "state.json", state)
    print(f"Advanced state to index {state['next_index']}.")


if __name__ == "__main__":
    try:
        main()
    except Exception as exc:  # surface failure without advancing state
        print(f"FAILED: {exc}", file=sys.stderr)
        sys.exit(1)