import random
import time

import requests

_SEARCH = "https://pixabay.com/api/videos/"
_FALLBACK_QUERY = "luxury"


def _pick_file(hit):
    # Pixabay returns renditions keyed by size; take the highest quality present.
    videos = hit.get("videos", {})
    for size in ("large", "medium", "small", "tiny"):
        rendition = videos.get(size)
        if rendition and rendition.get("url"):
            return rendition
    return None


def _search(query, api_key, per_page):
    resp = requests.get(
        _SEARCH,
        params={"key": api_key, "q": query, "per_page": per_page},
        timeout=60,
    )
    resp.raise_for_status()
    return resp.json().get("hits", [])


def _download(url, dest):
    with requests.get(url, stream=True, timeout=120) as resp:
        resp.raise_for_status()
        with open(dest, "wb") as fh:
            for chunk in resp.iter_content(chunk_size=1 << 16):
                fh.write(chunk)
    return dest


def fetch_clips(keywords, api_key, workdir, per_page=8):
    """One clip per keyword. Falls back to a broad luxury query if empty."""
    clips = []
    for i, keyword in enumerate(keywords):
        hits = _search(keyword, api_key, per_page)
        if not hits:
            hits = _search(_FALLBACK_QUERY, api_key, per_page)
        if not hits:
            raise RuntimeError(f"No footage found for '{keyword}' or fallback.")

        chosen = None
        # Sample a few top results so repeated runs don't look identical.
        for hit in random.sample(hits, min(4, len(hits))):
            chosen = _pick_file(hit)
            if chosen:
                break
        if not chosen:
            raise RuntimeError(f"No downloadable video for '{keyword}'.")

        dest = workdir / f"clip_{i}.mp4"
        _download(chosen["url"], dest)
        clips.append(dest)
        time.sleep(0.3)  # stay well under the 100 req/min limit
    return clips