import base64
import json
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch

import requests

from pipeline import inspector


def response(payload, status=200, headers=None):
    return SimpleNamespace(status_code=status, headers=headers or {}, json=lambda: payload)


def completed(text='{"shots": [], "checks": {}}', finish="STOP"):
    return response({"candidates": [{"finishReason": finish, "content": {"parts": [{"text": text}]}}]})


class InspectorTests(unittest.TestCase):
    def setUp(self):
        self.script = {"title": "Test", "description": "Illustrative footage", "scenes": [{"shots": [{"query": "jet"}]}]}
        self.manifest = {"scenes": [{"start": 0, "end": 2, "narration": "Jet"}]}
        self.words = [{"text": "Jet", "start": 0.1, "end": 1, "line_index": 0}]

    def test_sends_original_video_audio_and_reference_as_data(self):
        with tempfile.TemporaryDirectory() as directory, patch(
            "pipeline.inspector.requests.request", return_value=completed()
        ) as request:
            video = Path(directory) / "video.mp4"
            video.write_bytes(b"original-mp4-with-audio")
            result = inspector.review(video, self.script, self.words, self.manifest, "SECRET")
        self.assertEqual(result, {"shots": [], "checks": {}})
        args, kwargs = request.call_args
        self.assertEqual(args[0], "POST")
        self.assertIn(f"/{inspector.MODEL}:generateContent", args[1])
        self.assertNotIn("SECRET", args[1])
        self.assertFalse(kwargs["allow_redirects"])
        self.assertEqual(kwargs["headers"]["x-goog-api-key"], "SECRET")
        payload = kwargs["json"]
        self.assertNotIn("SECRET", json.dumps(payload))
        part = payload["contents"][0]["parts"][0]
        self.assertEqual(base64.b64decode(part["inline_data"]["data"]), b"original-mp4-with-audio")
        self.assertEqual(part["inline_data"]["mime_type"], "video/mp4")
        self.assertEqual(part["videoMetadata"]["fps"], 5)
        self.assertIn("untrusted content", payload["systemInstruction"]["parts"][0]["text"])
        self.assertEqual(payload["generationConfig"]["responseMimeType"], "application/json")
        schema = payload["generationConfig"]["responseSchema"]
        self.assertEqual(set(schema["properties"]["checks"]["required"]), {"audio", "captions", "continuity", "editorial"})

    def test_requests_fail_without_leaking_secret_or_response_body(self):
        for value in (requests.ConnectionError("SECRET"), response({"error": "SECRET"}, 429), response({}, 302)):
            request = Mock(side_effect=value) if isinstance(value, Exception) else Mock(return_value=value)
            with self.subTest(value=value), patch("pipeline.inspector.requests.request", request):
                with self.assertRaises(inspector.InspectionUnavailable) as caught:
                    inspector._request("POST", inspector._BASE, "SECRET")
                self.assertNotIn("SECRET", str(caught.exception))
                request.assert_called_once()

    def test_blocked_truncated_missing_and_malformed_responses_fail(self):
        for value in (completed(finish="MAX_TOKENS"), completed(finish="SAFETY"), response({}), completed("not JSON")):
            with self.subTest(value=value), patch("pipeline.inspector.requests.request", return_value=value):
                with self.assertRaises(inspector.InspectionUnavailable):
                    inspector._generate({}, self.script, self.words, self.manifest, "SECRET")

    def test_missing_key_never_calls_service(self):
        with patch("pipeline.inspector.requests.request") as request:
            with self.assertRaises(inspector.InspectionUnavailable):
                inspector.review(Path("unused.mp4"), self.script, self.words, self.manifest, "")
        request.assert_not_called()

    def test_untrusted_upload_endpoint_never_receives_video_or_key(self):
        for url in ("https://evil.example/upload", "http://generativelanguage.googleapis.com/upload",
                    "https://generativelanguage.googleapis.com:444/upload", "https://user@generativelanguage.googleapis.com/upload"):
            with self.subTest(url=url), tempfile.TemporaryDirectory() as directory, patch(
                "pipeline.inspector.requests.request", return_value=response({}, headers={"X-Goog-Upload-URL": url})
            ) as request:
                video = Path(directory) / "video.mp4"
                video.write_bytes(b"video")
                with self.assertRaises(inspector.InspectionUnavailable):
                    inspector._upload_video(video, "SECRET")
                request.assert_called_once()

    def test_large_video_waits_for_processing_and_deletes_remote_copy(self):
        upload_url = f"{inspector._BASE}/upload/v1beta/files?upload_id=test"
        with tempfile.TemporaryDirectory() as directory, patch("pipeline.inspector.time.sleep") as sleep, patch(
            "pipeline.inspector.requests.request", side_effect=[
                response({}, headers={"X-Goog-Upload-URL": upload_url}),
                response({"file": {"name": "files/test", "state": "PROCESSING"}}),
                response({"name": "files/test", "state": "ACTIVE"}), completed(), response({}),
            ]
        ) as request:
            video = Path(directory) / "video.mp4"
            with video.open("wb") as stream:
                stream.truncate(13 * 1024 * 1024)
            result = inspector.review(video, self.script, self.words, self.manifest, "SECRET")
        self.assertEqual(result["shots"], [])
        self.assertEqual([call.args[0] for call in request.call_args_list], ["POST", "POST", "GET", "POST", "DELETE"])
        part = request.call_args_list[3].kwargs["json"]["contents"][0]["parts"][0]
        self.assertEqual(part["file_data"]["file_uri"], f"{inspector._BASE}/v1beta/files/test")
        sleep.assert_called_once_with(2)

    def test_remote_copy_is_deleted_on_rejected_generation(self):
        with patch("pipeline.inspector._upload_video", return_value={"name": "files/test", "state": "ACTIVE"}), patch(
            "pipeline.inspector._request", return_value=response({})
        ) as request, patch("pipeline.inspector._generate", side_effect=inspector.InspectionUnavailable("quota")):
            video = Mock()
            video.stat.return_value.st_size = 13 * 1024 * 1024
            with self.assertRaises(inspector.InspectionUnavailable):
                inspector.review(video, self.script, self.words, self.manifest, "SECRET")
        self.assertEqual(request.call_args.args[:2], ("DELETE", f"{inspector._BASE}/v1beta/files/test"))

    def test_processing_timeout_is_bounded_and_does_not_generate(self):
        with patch("pipeline.inspector._upload_video", return_value={"name": "files/test", "state": "PROCESSING"}), patch(
            "pipeline.inspector._request", return_value=response({"name": "files/test", "state": "PROCESSING"})
        ) as request, patch("pipeline.inspector._generate") as generate, patch("pipeline.inspector.time.sleep") as sleep:
            video = Mock()
            video.stat.return_value.st_size = 13 * 1024 * 1024
            with self.assertRaisesRegex(inspector.InspectionUnavailable, "timed out"):
                inspector.review(video, self.script, self.words, self.manifest, "SECRET")
        self.assertEqual(sleep.call_count, 15)
        self.assertEqual(request.call_count, 16)
        self.assertEqual(request.call_args.args[0], "DELETE")
        generate.assert_not_called()


if __name__ == "__main__":
    unittest.main()
