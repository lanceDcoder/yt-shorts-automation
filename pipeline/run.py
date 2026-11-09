import argparse
import json
import os
import sys
from pathlib import Path

from . import assemble, config, footage, tts, upload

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

    _require_env(["PIXABAY_API_KEY"])
    if not args.dry_run:
        _require_env(["YT_CLIENT_ID", "YT_CLIENT_SECRET", "YT_REFRESH_TOKEN"])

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

    OUTPUT.mkdir(exist_ok=True)
    lines = [script["hook"]] + list(script["body"]) + [script["cta"]]
    full_text = " ".join(lines)

    voice = tts.synthesize(full_text, OUTPUT / "voice.mp3")
    duration = assemble.get_duration(voice)
    print(f"Voiceover: {duration:.1f}s")

    clips = footage.fetch_clips(script["footage_keywords"],
                                os.environ["PIXABAY_API_KEY"], OUTPUT)
    print(f"Fetched {len(clips)} clips.")

    ass = assemble.build_ass(lines, duration, OUTPUT / "captions.ass")
    video = assemble.assemble(clips, voice, ass, OUTPUT / "short.mp4")
    print(f"Assembled: {video}")

    description = script["description"]
    if "#Shorts" not in description:
        description += "\n\n#Shorts"

    if args.dry_run:
        print("DRY RUN complete. Video saved to output/short.mp4 (not uploaded).")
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