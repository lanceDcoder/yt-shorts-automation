import os

WIDTH = 1080
HEIGHT = 1920
FPS = 30

# Voiceover (free edge-tts, no API key). Override via env to change voice/pace.
# Luxury-friendly alternatives: en-GB-RyanNeural, en-US-GuyNeural, en-US-AriaNeural.
VOICE_NAME = os.environ.get("TTS_VOICE", "en-US-ChristopherNeural")
SPEAKING_RATE = float(os.environ.get("TTS_RATE", "1.0"))

MAX_DURATION = 30.0

# YouTube metadata defaults.
CATEGORY_ID = os.environ.get("YT_CATEGORY", "22")  # People & Blogs
PRIVACY = os.environ.get("YT_PRIVACY", "public")

# Caption styling (ASS units, PlayRes 1080x1920).
CAPTION_FONT = os.environ.get("CAPTION_FONT", "Arial")
CAPTION_SIZE = int(os.environ.get("CAPTION_SIZE", "80"))
CAPTION_MARGIN_V = int(os.environ.get("CAPTION_MARGIN_V", "460"))
WORDS_PER_CAPTION = 4