import logging
import os
import shutil
import subprocess
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from fastapi import HTTPException
from fastapi.testclient import TestClient
from requests import HTTPError
from yt_dlp.utils import DownloadError
from youtube_transcript_api import (
    NoTranscriptFound,
    RequestBlocked,
    YouTubeRequestFailed,
)


os.environ["GROQ_API_KEY"] = "test-key"
os.environ["GEMINI_API_KEY"] = "test-gemini-key"
os.environ["AUTH_USERNAME"] = "TestUser"
os.environ["AUTH_PASSWORD"] = "test-only-account-password"
os.environ["AUTH_SECRET"] = "test-only-session-signing-key-not-a-real-secret"

from app.auth import COOKIE_NAME, create_session
from app.main import app
from app.transcription_service import (
    AudioChunk,
    _download_youtube_audio,
    _get_audio_duration,
    _youtube_video_id,
    is_youtube_url,
    transcribe_media_file,
)


class FetchedTranscriptStub(list):
    language_code = "pl"
    is_generated = True


class YouTubeUrlValidationTests(unittest.TestCase):
    def test_extracts_video_id_from_supported_url_shapes(self):
        urls = (
            "https://www.youtube.com/watch?v=aJJYFotzqB4&t=12",
            "https://youtu.be/aJJYFotzqB4?t=12",
            "https://www.youtube.com/shorts/aJJYFotzqB4",
            "https://www.youtube.com/embed/aJJYFotzqB4",
            "https://www.youtube.com/live/aJJYFotzqB4",
        )

        for url in urls:
            with self.subTest(url=url):
                self.assertEqual(_youtube_video_id(url), "aJJYFotzqB4")

    def test_rejects_youtube_urls_without_a_valid_video_id(self):
        with self.assertRaises(HTTPException) as error:
            _youtube_video_id("https://www.youtube.com/watch?v=abc")

        self.assertEqual(error.exception.status_code, 400)

    def test_uses_configured_proxy_for_caption_requests(self):
        with (
            patch(
                "app.transcription_service.YOUTUBE_PROXY_URL",
                "http://proxy.example:8080",
            ),
            patch("app.transcription_service.GenericProxyConfig") as proxy_config,
            patch("app.transcription_service.YouTubeTranscriptApi") as transcript_api,
        ):
            transcript_api.return_value.fetch.return_value = FetchedTranscriptStub(
                [SimpleNamespace(text="Napisy z proxy.")]
            )

            result = transcribe_media_file(
                None,
                Path("/tmp"),
                "https://www.youtube.com/watch?v=aJJYFotzqB4",
            )

        self.assertEqual(result, "Napisy z proxy.")
        proxy_config.assert_called_once_with(
            http_url="http://proxy.example:8080",
            https_url="http://proxy.example:8080",
        )
        transcript_api.assert_called_once_with(
            proxy_config=proxy_config.return_value
        )

    @patch("app.transcription_service.SUPADATA_API_KEY", "test-supadata-key")
    @patch("app.transcription_service.requests.get")
    @patch("app.transcription_service.YouTubeTranscriptApi")
    def test_prefers_supadata_native_transcript_when_configured(
        self,
        youtube_transcript_api,
        get,
    ):
        get.return_value.status_code = 200
        get.return_value.json.return_value = {
            "content": "Napisy z Supadata.",
            "lang": "pl",
            "availableLangs": ["pl"],
        }

        result = transcribe_media_file(
            None,
            Path("/tmp"),
            "https://www.youtube.com/watch?v=aJJYFotzqB4",
        )

        self.assertEqual(result, "Napisy z Supadata.")
        get.assert_called_once()
        self.assertEqual(
            get.call_args.kwargs["params"],
            {
                "url": "https://www.youtube.com/watch?v=aJJYFotzqB4",
                "lang": "pl",
                "text": "true",
                "mode": "native",
            },
        )
        youtube_transcript_api.assert_not_called()

    @patch("app.transcription_service.SUPADATA_API_KEY", "test-supadata-key")
    @patch("app.transcription_service.requests.get")
    def test_reports_supadata_authentication_errors(self, get):
        get.return_value.status_code = 401
        get.return_value.json.return_value = {"error": "unauthorized"}

        with self.assertRaises(HTTPException) as error:
            transcribe_media_file(
                None,
                Path("/tmp"),
                "https://www.youtube.com/watch?v=aJJYFotzqB4",
            )

        self.assertEqual(error.exception.status_code, 422)
        self.assertIn("SUPADATA_API_KEY", error.exception.detail)

    @patch("app.transcription_service._download_youtube_audio")
    @patch("app.transcription_service.YouTubeTranscriptApi")
    def test_exposes_http_reason_without_leaking_request_url(
        self,
        youtube_transcript_api,
        download_audio,
    ):
        youtube_transcript_api.return_value.fetch.side_effect = YouTubeRequestFailed(
            "aJJYFotzqB4",
            HTTPError(
                "403 Client Error: Forbidden for url: "
                "https://youtube.com/api?token=private-value"
            ),
        )

        with self.assertRaises(HTTPException) as error:
            transcribe_media_file(
                None,
                Path("/tmp"),
                "https://www.youtube.com/watch?v=aJJYFotzqB4",
            )

        self.assertEqual(error.exception.status_code, 422)
        self.assertIn("403 Client Error: Forbidden", error.exception.detail)
        self.assertIn("[URL]", error.exception.detail)
        self.assertNotIn("private-value", error.exception.detail)
        download_audio.assert_not_called()

    def test_accepts_supported_youtube_hosts(self):
        self.assertTrue(is_youtube_url("https://www.youtube.com/watch?v=abc"))
        self.assertTrue(is_youtube_url("https://youtu.be/abc"))

    def test_rejects_other_hosts_and_unsafe_url_forms(self):
        self.assertFalse(is_youtube_url("https://youtube.com.evil.example/watch?v=abc"))
        self.assertFalse(is_youtube_url("https://example.com/watch?v=abc"))
        self.assertFalse(is_youtube_url("https://user@youtube.com/watch?v=abc"))
        self.assertFalse(is_youtube_url("https://youtube.com:8080/watch?v=abc"))
        self.assertFalse(is_youtube_url("https://youtube.com:invalid/watch?v=abc"))
        self.assertFalse(is_youtube_url("file:///etc/passwd"))

    @patch("app.transcription_service._download_youtube_audio")
    @patch("app.transcription_service.YouTubeTranscriptApi")
    def test_uses_available_captions_without_downloading_audio(
        self,
        youtube_transcript_api,
        download_audio,
    ):
        transcript_api = youtube_transcript_api.return_value
        transcript_api.fetch.return_value = FetchedTranscriptStub([
            SimpleNamespace(text="Pierwsza część."),
            SimpleNamespace(text="Druga część."),
        ])

        result = transcribe_media_file(
            None,
            Path("/tmp"),
            "https://www.youtube.com/watch?v=aJJYFotzqB4",
        )

        self.assertEqual(result, "Pierwsza część. Druga część.")
        transcript_api.fetch.assert_called_once_with(
            "aJJYFotzqB4",
            languages=["pl", "en"],
        )
        download_audio.assert_not_called()

    @patch("app.transcription_service._download_youtube_audio")
    @patch("app.transcription_service.YouTubeTranscriptApi")
    def test_falls_back_to_audio_when_captions_are_unavailable(
        self,
        youtube_transcript_api,
        download_audio,
    ):
        transcript_api = youtube_transcript_api.return_value
        transcript_api.fetch.side_effect = NoTranscriptFound(
            "aJJYFotzqB4",
            ["pl", "en"],
            None,
        )
        download_audio.return_value = Path("/tmp/youtube.m4a")
        with tempfile.TemporaryDirectory() as directory:
            working_dir = Path(directory)
            chunk_path = working_dir / "chunk.wav"
            chunk_path.write_bytes(b"audio")
            audio_chunk = AudioChunk(chunk_path, 0, 2)

            with (
                patch(
                    "app.transcription_service._extract_audio_chunks",
                    return_value=[audio_chunk],
                ),
                patch(
                    "app.transcription_service.client.audio.transcriptions.create",
                    return_value=SimpleNamespace(text="Transkrypcja z audio."),
                ) as transcribe,
            ):
                result = transcribe_media_file(
                    None,
                    working_dir,
                    "https://www.youtube.com/watch?v=aJJYFotzqB4",
                )

        self.assertEqual(result, "Transkrypcja z audio.")
        download_audio.assert_called_once()
        transcribe.assert_called_once()

    @patch("app.transcription_service._download_youtube_audio")
    @patch("app.transcription_service.YouTubeTranscriptApi")
    def test_reports_when_youtube_blocks_the_server_ip(
        self,
        youtube_transcript_api,
        download_audio,
    ):
        youtube_transcript_api.return_value.fetch.side_effect = RequestBlocked(
            "aJJYFotzqB4"
        )

        with self.assertRaises(HTTPException) as error:
            transcribe_media_file(
                None,
                Path("/tmp"),
                "https://www.youtube.com/watch?v=aJJYFotzqB4",
            )

        self.assertEqual(error.exception.status_code, 422)
        self.assertIn("YOUTUBE_PROXY_URL", error.exception.detail)
        download_audio.assert_not_called()

    @patch("app.transcription_service.YoutubeDL")
    def test_exposes_download_reason_without_signed_urls(self, youtube_dl):
        downloader = youtube_dl.return_value.__enter__.return_value
        downloader.extract_info.side_effect = DownloadError(
            "HTTP Error 403: https://googlevideo.example/file?sig=secret"
        )

        with self.assertLogs(
            "textanalyzerwithai.transcription",
            level=logging.WARNING,
        ) as logs:
            with self.assertRaises(HTTPException) as error:
                _download_youtube_audio(
                    "https://www.youtube.com/watch?v=abc",
                    Path("/tmp"),
                )

        self.assertEqual(error.exception.status_code, 422)
        log_message = "\n".join(logs.output)
        self.assertIn("HTTP Error 403", log_message)
        self.assertNotIn("sig=secret", log_message)
        self.assertIn("HTTP Error 403", error.exception.detail)
        self.assertNotIn("sig=secret", error.exception.detail)

    @unittest.skipUnless(shutil.which("ffmpeg"), "ffmpeg is required")
    def test_extracts_audio_and_transcribes_segments(self):
        with tempfile.TemporaryDirectory() as directory:
            working_dir = Path(directory)
            source_path = working_dir / "sample.mp4"
            subprocess.run(
                [
                    "ffmpeg",
                    "-nostdin",
                    "-y",
                    "-f",
                    "lavfi",
                    "-i",
                    "sine=frequency=1000:duration=1",
                    "-c:a",
                    "aac",
                    str(source_path),
                ],
                check=True,
                capture_output=True,
            )
            with patch(
                "app.transcription_service.client.audio.transcriptions.create",
                return_value=SimpleNamespace(text="Przykładowy tekst."),
            ) as transcribe:
                result = transcribe_media_file(source_path, working_dir)

        self.assertEqual(result, "Przykładowy tekst.")
        transcribe.assert_called_once()

    @unittest.skipUnless(
        shutil.which("ffmpeg") and shutil.which("ffprobe"),
        "ffmpeg and ffprobe are required",
    )
    def test_reads_webm_duration_from_container_when_stream_duration_is_missing(self):
        with tempfile.TemporaryDirectory() as directory:
            source_path = Path(directory) / "sample.webm"
            subprocess.run(
                [
                    "ffmpeg",
                    "-nostdin",
                    "-y",
                    "-f",
                    "lavfi",
                    "-i",
                    "sine=frequency=440:duration=5",
                    "-c:a",
                    "libopus",
                    str(source_path),
                ],
                check=True,
                capture_output=True,
            )

            duration = _get_audio_duration(source_path)

        self.assertAlmostEqual(duration, 5, delta=0.1)

    @unittest.skipUnless(
        shutil.which("ffmpeg") and shutil.which("ffprobe"),
        "ffmpeg and ffprobe are required",
    )
    def test_overlapping_chunks_preserve_words_at_boundaries(self):
        with tempfile.TemporaryDirectory() as directory:
            working_dir = Path(directory)
            source_path = working_dir / "sample.mp4"
            subprocess.run(
                [
                    "ffmpeg",
                    "-nostdin",
                    "-y",
                    "-f",
                    "lavfi",
                    "-i",
                    "sine=frequency=440:duration=601",
                    "-c:a",
                    "aac",
                    str(source_path),
                ],
                check=True,
                capture_output=True,
            )
            transcriptions = [
                SimpleNamespace(
                    text="ignored",
                    model_dump=lambda: {
                        "words": [
                            {"word": "Na ", "start": 298.1},
                            {"word": "granicy ", "start": 299.3},
                        ]
                    },
                ),
                SimpleNamespace(
                    text="ignored",
                    model_dump=lambda: {
                        "words": [
                            {"word": "granicy ", "start": 1.3},
                            {"word": "zdania ", "start": 2.0},
                            {"word": "drugiego ", "start": 299.3},
                        ]
                    },
                ),
                SimpleNamespace(
                    text="ignored",
                    model_dump=lambda: {
                        "words": [
                            {"word": "drugiego ", "start": 1.3},
                            {"word": "koniec.", "start": 2.0},
                        ]
                    },
                ),
            ]
            with patch(
                "app.transcription_service.client.audio.transcriptions.create",
                side_effect=transcriptions,
            ) as transcribe:
                result = transcribe_media_file(source_path, working_dir)

        self.assertEqual(result, "Na granicy zdania drugiego koniec.")
        self.assertEqual(transcribe.call_count, 3)
        self.assertEqual(transcribe.call_args.kwargs["language"], "pl")
        self.assertEqual(
            transcribe.call_args.kwargs["model"],
            "whisper-large-v3",
        )


class TranscribeEndpointTests(unittest.TestCase):
    def setUp(self):
        self.client = TestClient(app)
        self.client.cookies.set(COOKIE_NAME, create_session())

    @patch("app.routes.transcribe_media_file", return_value="Transkrypcja testowa.")
    def test_accepts_mp4_upload(self, transcribe):
        response = self.client.post(
            "/transcribe",
            files={"file": ("nagranie.mp4", b"test video", "video/mp4")},
        )

        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json()["transcript"], "Transkrypcja testowa.")
        transcribe.assert_called_once()

    @patch("app.routes.transcribe_media_file", return_value="Transkrypcja testowa.")
    def test_accepts_mp3_upload(self, transcribe):
        response = self.client.post(
            "/transcribe",
            files={"file": ("nagranie.mp3", b"test audio", "audio/mpeg")},
        )

        self.assertEqual(response.status_code, 200)
        transcribe.assert_called_once()

    @patch("app.routes.transcribe_media_file", return_value="Transkrypcja testowa.")
    def test_rejects_non_youtube_url(self, transcribe):
        response = self.client.post(
            "/transcribe",
            data={"youtube_url": "https://example.com/video"},
        )

        self.assertEqual(response.status_code, 400)
        transcribe.assert_not_called()


if __name__ == "__main__":
    unittest.main()
