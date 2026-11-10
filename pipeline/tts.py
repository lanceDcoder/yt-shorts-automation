import asyncio
import html
import re

import edge_tts

from . import config


def _normalize(text):
    return re.sub(r"[\W_]+", "", html.unescape(text).casefold())


def align_words(lines, boundaries):
    remaining = [_normalize(line) for line in lines]
    if not remaining or not all(remaining):
        raise ValueError("Each narration line must contain spoken words.")

    words = []
    line_index = 0
    previous_end = 0.0
    for boundary in boundaries:
        text = html.unescape(boundary["text"])
        normalized = _normalize(text)
        if not normalized:
            continue
        if line_index >= len(lines) or not remaining[line_index].startswith(normalized):
            raise ValueError("Speech timestamps do not match the narration; refusing estimated captions.")
        start = boundary["offset"] / 10_000_000
        end = start + boundary["duration"] / 10_000_000
        if start < previous_end - 0.001 or end <= start:
            raise ValueError("Speech returned invalid word timestamps.")
        words.append({"text": text, "start": start, "end": end, "line_index": line_index})
        previous_end = end
        remaining[line_index] = remaining[line_index][len(normalized):]
        if not remaining[line_index]:
            line_index += 1

    if line_index != len(lines):
        raise ValueError("Speech returned incomplete word timestamps; captions were not generated.")
    return words


async def _render(lines, out_path):
    rate = round((config.SPEAKING_RATE - 1.0) * 100)
    communicate = edge_tts.Communicate(
        " ".join(lines), config.VOICE_NAME, rate=f"{rate:+d}%", boundary="WordBoundary"
    )
    boundaries = []
    with open(out_path, "wb") as audio:
        async for chunk in communicate.stream():
            if chunk["type"] == "audio":
                audio.write(chunk["data"])
            elif chunk["type"] == "WordBoundary":
                boundaries.append(chunk)
    if out_path.stat().st_size == 0:
        raise RuntimeError("Speech service returned no audio.")
    return align_words(lines, boundaries)


def synthesize(lines, out_path):
    return asyncio.run(_render(lines, out_path))
