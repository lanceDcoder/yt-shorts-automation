import asyncio

import edge_tts

from . import config


def _rate_string():
    percent = round((config.SPEAKING_RATE - 1.0) * 100)
    return f"{percent:+d}%"


async def _render(text, out_path):
    communicate = edge_tts.Communicate(
        text, config.VOICE_NAME, rate=_rate_string()
    )
    await communicate.save(str(out_path))


def synthesize(text, out_path):
    """Render the script to an MP3 voiceover using free edge-tts (no key)."""
    asyncio.run(_render(text, out_path))
    return out_path