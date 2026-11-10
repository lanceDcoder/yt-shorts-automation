import math
import subprocess

from . import config


def get_duration(path):
    result = subprocess.run(
        [
            "ffprobe", "-v", "error", "-show_entries", "format=duration",
            "-of", "default=noprint_wrappers=1:nokey=1", str(path),
        ],
        capture_output=True, text=True, check=True,
    )
    return float(result.stdout.strip())


def _fmt_time(seconds):
    centiseconds = round(seconds * 100)
    hours, remainder = divmod(centiseconds, 360_000)
    minutes, remainder = divmod(remainder, 6000)
    seconds, fraction = divmod(remainder, 100)
    return f"{hours}:{minutes:02d}:{seconds:02d}.{fraction:02d}"


def _clean(text):
    return text.replace("\\", "/").replace("{", "(").replace("}", ")").replace("\n", " ").replace("\r", " ").upper()


def caption_groups(words):
    group = []
    for word in words:
        if group and (
            word["line_index"] != group[0]["line_index"]
            or len(group) >= config.WORDS_PER_CAPTION
            or len(" ".join(item["text"] for item in group + [word])) > 28
        ):
            yield group
            group = []
        group.append(word)
    if group:
        yield group


def build_ass(words, out_path):
    if not words:
        raise ValueError("Word timestamps are required for captions.")
    header = (
        "[Script Info]\n"
        "ScriptType: v4.00+\n"
        f"PlayResX: {config.WIDTH}\nPlayResY: {config.HEIGHT}\n"
        "WrapStyle: 0\n\n"
        "[V4+ Styles]\n"
        "Format: Name, Fontname, Fontsize, PrimaryColour, SecondaryColour, "
        "OutlineColour, BackColour, Bold, Italic, Underline, StrikeOut, "
        "ScaleX, ScaleY, Spacing, Angle, BorderStyle, Outline, Shadow, "
        "Alignment, MarginL, MarginR, MarginV, Encoding\n"
        f"Style: Cap,{config.CAPTION_FONT},{config.CAPTION_SIZE},"
        "&H00FFFFFF,&H0000D7FF,&H00000000,&H80000000,"
        "-1,0,0,0,100,100,0,0,1,5,2,2,80,180,"
        f"{config.CAPTION_MARGIN_V},1\n\n"
        "[Events]\n"
        "Format: Layer, Start, End, Style, Name, MarginL, MarginR, MarginV, Effect, Text\n"
    )
    events = []

    def add_event(start, end, text):
        if round(end * 100) > round(start * 100):
            events.append(f"Dialogue: 0,{_fmt_time(start)},{_fmt_time(end)},Cap,,0,0,0,,{text}")

    for group in caption_groups(words):
        neutral = " ".join(_clean(word["text"]) for word in group)
        for index, word in enumerate(group):
            text = " ".join(
                (r"{\c&H00D7FF&}" + _clean(item["text"]) + r"{\c&HFFFFFF&}")
                if position == index else _clean(item["text"])
                for position, item in enumerate(group)
            )
            add_event(word["start"], word["end"], text)
            if index + 1 < len(group):
                add_event(word["end"], group[index + 1]["start"], neutral)
    out_path.write_text(header + "\n".join(events) + "\n", encoding="utf-8")
    return out_path


def build_srt(words, out_path):
    def timestamp(seconds):
        milliseconds = round(seconds * 1000)
        hours, remainder = divmod(milliseconds, 3_600_000)
        minutes, remainder = divmod(remainder, 60_000)
        seconds, fraction = divmod(remainder, 1000)
        return f"{hours:02d}:{minutes:02d}:{seconds:02d},{fraction:03d}"

    entries = []
    for index, group in enumerate(caption_groups(words), start=1):
        entries.append(
            f"{index}\n{timestamp(group[0]['start'])} --> {timestamp(group[-1]['end'])}\n"
            + " ".join(word["text"] for word in group)
        )
    out_path.write_text("\n\n".join(entries) + "\n", encoding="utf-8")
    return out_path


def scene_ranges(words, duration, scene_count):
    if not math.isfinite(duration) or not 0 < duration <= config.MAX_DURATION:
        raise ValueError(f"Voiceover must be at most {config.MAX_DURATION:.0f}s; shorten the script instead of cutting speech.")
    first_words = {}
    for word in words:
        first_words.setdefault(word["line_index"], word["start"])
    if set(first_words) != set(range(scene_count)):
        raise ValueError("Every visual scene must have matching speech timestamps.")
    if words[-1]["end"] > duration + 0.1:
        raise ValueError("Speech timestamps extend beyond the audio.")
    starts = [0.0] + [first_words[index] for index in range(1, scene_count)]
    ends = starts[1:] + [duration]
    if any(end <= start for start, end in zip(starts, ends)):
        raise ValueError("Scene timestamps must be in narration order.")
    return [{"start": start, "end": end} for start, end in zip(starts, ends)]


def assemble(scenes, words, audio, ass, out_path):
    duration = get_duration(audio)
    ranges = scene_ranges(words, duration, len(scenes))
    filters = []
    clips = []
    for scene_index, (shots, timing) in enumerate(zip(scenes, ranges)):
        if len(shots) not in (1, 3):
            raise ValueError("A scene must contain one shot or a three-panel montage.")
        start_frame = round(timing["start"] * config.FPS)
        end_frame = round(timing["end"] * config.FPS)
        frames = end_frame - start_frame
        if frames <= 0:
            raise ValueError("A scene must last at least one video frame.")
        panel_height = config.HEIGHT // len(shots)
        labels = []
        for shot_index, clip in enumerate(shots):
            input_index = len(clips)
            clips.append(clip)
            label = f"s{scene_index}p{shot_index}"
            labels.append(f"[{label}]")
            filters.append(
                f"[{input_index}:v]setpts=PTS-STARTPTS,fps={config.FPS},"
                f"scale={config.WIDTH}:{panel_height}:force_original_aspect_ratio=increase,"
                f"crop={config.WIDTH}:{panel_height},setsar=1,"
                f"trim=end_frame={frames},setpts=PTS-STARTPTS[{label}]"
            )
        if len(shots) == 3:
            filters.append("".join(labels) + f"vstack=inputs=3[v{scene_index}]")
        else:
            filters.append(f"{labels[0]}null[v{scene_index}]")
    concat_inputs = "".join(f"[v{index}]" for index in range(len(scenes)))
    filters.append(f"{concat_inputs}concat=n={len(scenes)}:v=1:a=0[vc]")
    # Keep the filter filename relative to avoid Windows drive-colon escaping.
    filters.append("[vc]subtitles=captions.ass[vout]")
    if ass.resolve() != (out_path.parent / "captions.ass").resolve():
        raise ValueError("Captions must be named captions.ass beside the output video.")

    cmd = ["ffmpeg", "-y", "-hide_banner", "-loglevel", "error", "-filter_complex_threads", "1"]
    for clip in clips:
        cmd += ["-stream_loop", "-1", "-i", str(clip.resolve())]
    cmd += ["-i", str(audio.resolve()), "-filter_complex", ";".join(filters)]
    cmd += [
        "-map", "[vout]", "-map", f"{len(clips)}:a",
        "-c:v", "libx264", "-preset", "veryfast", "-crf", "20",
        "-c:a", "aac", "-b:a", "128k", "-pix_fmt", "yuv420p",
        "-movflags", "+faststart", "-t", f"{duration:.3f}", out_path.name,
    ]
    subprocess.run(cmd, check=True, cwd=out_path.parent)
    return out_path
