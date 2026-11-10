import re
from urllib.parse import urlsplit

import requests

_SEARCH = "https://pixabay.com/api/videos/"


def validate_scenes(scenes, line_count):
    if not scenes or len(scenes) != line_count:
        raise ValueError("Provide one visual scene for every narration line.")
    for index, scene in enumerate(scenes):
        shots = scene.get("shots", [])
        if len(shots) not in (1, 3):
            raise ValueError(f"Scene {index + 1} needs one shot or three simultaneous destination shots.")
        for shot in shots:
            if not shot.get("query") or not shot.get("required_tags") or not all(
                group and all(isinstance(tag, str) and tag.strip() for tag in group)
                for group in shot["required_tags"]
            ):
                raise ValueError(f"Scene {index + 1} needs a specific query and required subject tags.")
            approved_id = shot.get("approved_video_id")
            if approved_id is not None and (type(approved_id) is not int or approved_id <= 0):
                raise ValueError(f"Scene {index + 1} has an invalid approved video ID.")


def _pick_file(hit):
    files = [
        video for video in hit.get("videos", {}).values()
        if video.get("url") and video.get("width", 0) >= 1080
    ]
    return min(files, key=lambda video: abs(video["width"] - 1920)) if files else None


def _search(api_key, **params):
    try:
        response = requests.get(_SEARCH, params={"key": api_key, **params}, timeout=60)
        response.raise_for_status()
    except requests.RequestException:
        # Request exception URLs include the API key.
        raise RuntimeError("Pixabay request failed; check the key, quota, and connection.") from None
    return response.json().get("hits", [])


def _matches(hit, groups):
    tags = hit.get("tags", "").casefold()
    return all(
        any(re.search(r"(?<!\w)" + re.escape(tag.casefold()) + r"(?!\w)", tags) for tag in group)
        for group in groups
    )


def _download(url, dest):
    parsed = urlsplit(url)
    if parsed.scheme != "https" or not (
        parsed.hostname == "pixabay.com" or (parsed.hostname or "").endswith(".pixabay.com")
    ):
        raise ValueError("Footage must come from a secure Pixabay download URL.")
    with requests.get(url, stream=True, timeout=120) as response:
        response.raise_for_status()
        with open(dest, "wb") as output:
            for chunk in response.iter_content(chunk_size=1 << 16):
                output.write(chunk)
    return dest


def fetch_scenes(scenes, api_key, workdir, excluded_ids=None):
    excluded_ids = excluded_ids or {}
    rendered_scenes = []
    manifest = []
    searches = {}
    downloads = {}
    for scene_index, scene in enumerate(scenes):
        paths = []
        selected_ids = set()
        for shot_index, shot in enumerate(scene["shots"]):
            approved_id = shot.get("approved_video_id")
            search_key = (approved_id, shot["query"] if not approved_id else None)
            if search_key not in searches:
                params = {"id": approved_id} if approved_id else {
                    "q": shot["query"], "per_page": 50, "safesearch": "true"
                }
                searches[search_key] = _search(api_key, **params)
            hits = searches[search_key]
            candidates = [
                hit for hit in hits
                if hit.get("id") not in selected_ids and _pick_file(hit)
                and hit.get("id") not in excluded_ids.get((scene_index, shot_index), set())
                and (hit.get("id") == approved_id if approved_id else _matches(hit, shot["required_tags"]))
            ]
            if not candidates:
                raise RuntimeError(
                    f"Scene {scene_index + 1}: no matching footage for '{shot['query']}'. "
                    "Choose a reviewed Pixabay video or revise this narration; unrelated footage is not substituted."
                )
            chosen = sorted(candidates, key=lambda hit: hit["id"])[0]
            video_id = chosen["id"]
            selected_ids.add(video_id)
            if video_id not in downloads:
                downloads[video_id] = _download(
                    _pick_file(chosen)["url"], workdir / f"pixabay_{video_id}.mp4"
                )
            paths.append(downloads[video_id])
            manifest.append({
                "scene_index": scene_index, "shot_index": shot_index,
                "query": shot["query"], "video_id": video_id,
                "source_url": chosen.get("pageURL"), "creator": chosen.get("user"),
                "tags": chosen.get("tags"), "approved": bool(approved_id),
            })
        rendered_scenes.append(paths)
    return rendered_scenes, manifest
