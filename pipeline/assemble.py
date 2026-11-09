import subprocess

from . import config


def get_duration(path):
    result = subprocess.run(
        [
            "ffprobe", "-v", "error",
            "-show_entries", "format=duration",
            "-of", "default=noprint_wrappers=1:nokey=1",
            str(path),
        ],
        capture_output=True, text=True, check=True,
    )
    return float(result.stdout.strip())


def _fmt_time(t):
    h = int(t // 3600)
    m = int((t % 3600) // 60)
    s = t % 60
    return f"{h}:{m:02d}:{s:05.2f}"


def _clean(text):
    return (
        text.replace("\\", "/").replace("{", "(").replace("}", ")").upper()
    )


def build_ass(lines, total_duration, out_path):
    """Word-group captions timed proportionally across the voiceover."""
    chunks = []
    for line in lines:
        words = line.split()
        for i in range(0, len(words), config.WORDS_PER_CAPTION):
            chunks.append(" ".join(words[i:i + config.WORDS_PER_CAPTION]))
    if not chunks:
        raise ValueError("No caption text produced.")

    total_words = sum(len(c.split()) for c in chunks)
    header = (
        "[Script Info]\n"
        "ScriptType: v4.00+\n"
        f"PlayResX: {config.WIDTH}\n"
        f"PlayResY: {config.HEIGHT}\n"
        "WrapStyle: 0\n\n"
        "[V4+ Styles]\n"
        "Format: Name, Fontname, Fontsize, PrimaryColour, SecondaryColour, "
        "OutlineColour, BackColour, Bold, Italic, Underline, StrikeOut, "
        "ScaleX, ScaleY, Spacing, Angle, BorderStyle, Outline, Shadow, "
        "Alignment, MarginL, MarginR, MarginV, Encoding\n"
        f"Style: Cap,{config.CAPTION_FONT},{config.CAPTION_SIZE},"
        "&H00FFFFFF,&H0000FFFF,&H00000000,&H80000000,"
        "-1,0,0,0,100,100,0,0,1,5,2,2,60,60,"
        f"{config.CAPTION_MARGIN_V},1\n\n"
        "[Events]\n"
        "Format: Layer, Start, End, Style, Name, MarginL, MarginR, MarginV, "
        "Effect, Text\n"
    )

    events = []
    cursor = 0.0
    for chunk in chunks:
        span = total_duration * len(chunk.split()) / total_words
        start, end = cursor, cursor + span
        events.append(
            f"Dialogue: 0,{_fmt_time(start)},{_fmt_time(end)},"
            f"Cap,,0,0,0,,{_clean(chunk)}"
        )
        cursor = end

    with open(out_path, "w", encoding="utf-8") as fh:
        fh.write(header + "\n".join(events) + "\n")
    return out_path


def assemble(clips, audio, ass, out_path):
    """Crop clips to portrait, concat, add voiceover, burn captions."""
    if not clips:
        raise ValueError("No clips to assemble.")
    total = min(get_duration(audio), config.MAX_DURATION)
    per = total / len(clips)
    n = len(clips)
    workdir = out_path.parent

    filters = []
    for i in range(n):
        filters.append(
            f"[{i}:v]scale={config.WIDTH}:{config.HEIGHT}:"
            "force_original_aspect_ratio=increase,"
            f"crop={config.WIDTH}:{config.HEIGHT},setsar=1,"
            f"fps={config.FPS},trim=duration={per:.3f},setpts=PTS-STARTPTS[v{i}]"
        )
    concat_in = "".join(f"[v{i}]" for i in range(n))
    filters.append(f"{concat_in}concat=n={n}:v=1:a=0[vc]")
    filters.append(f"[vc]subtitles={ass.name}[vout]")

    cmd = ["ffmpeg", "-y"]
    for clip in clips:
        cmd += ["-i", clip.name]
    cmd += ["-i", audio.name]
    cmd += [
        "-filter_complex", ";".join(filters),
        "-map", "[vout]", "-map", f"{n}:a",
        "-c:v", "libx264", "-preset", "veryfast", "-crf", "20",
        "-c:a", "aac", "-b:a", "128k",
        "-pix_fmt", "yuv420p", "-movflags", "+faststart",
        "-t", f"{total:.3f}", "-r", str(config.FPS),
        out_path.name,
    ]
    subprocess.run(cmd, check=True, cwd=workdir)
    return out_path