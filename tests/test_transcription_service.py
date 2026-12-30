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
from yt_dlp.utils import DownloadError


os.environ["GROQ_API_KEY"] = "test-key"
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

    @patch("app.transcription_service.YoutubeDL")
    def test_explains_youtube_bot_check_and_safe_alternative(self, youtube_dl):
        downloader = youtube_dl.return_value.__enter__.return_value
        downloader.extract_info.side_effect = DownloadError(
            "Sign in to confirm you’re not a bot."
        )

        with tempfile.TemporaryDirectory() as directory:
            with self.assertRaises(HTTPException) as error:
                _download_youtube_audio(
                    "https://www.youtube.com/watch?v=aJJYFotzqB4",
                    Path(directory),
                )

        self.assertEqual(error.exception.status_code, 422)
        self.assertIn("YOUTUBE_COOKIES_FILE", error.exception.detail)
        self.assertIn("albo wgraj MP4/MP3", error.exception.detail)

    @patch("app.transcription_service.YoutubeDL")
    def test_reports_when_youtube_rejects_configured_cookies(self, youtube_dl):
        with tempfile.TemporaryDirectory() as directory:
            working_dir = Path(directory)
            cookie_path = working_dir / "youtube-cookies.txt"
            cookie_path.write_text("# Netscape HTTP Cookie File\n")
            downloader = youtube_dl.return_value.__enter__.return_value
            downloader.extract_info.side_effect = DownloadError(
                "Sign in to confirm you’re not a bot."
            )

            with patch(
                "app.transcription_service.YOUTUBE_COOKIES_FILE",
                str(cookie_path),
            ):
                with self.assertRaises(HTTPException) as error:
                    _download_youtube_audio(
                        "https://www.youtube.com/watch?v=aJJYFotzqB4",
                        working_dir,
                    )

        self.assertEqual(error.exception.status_code, 422)
        self.assertIn("mimo przekazania pliku cookies", error.exception.detail)
        self.assertNotIn("YOUTUBE_COOKIES_FILE", error.exception.detail)

    @patch("app.transcription_service.YoutubeDL")
    def test_passes_configured_cookie_file_to_ytdlp(self, youtube_dl):
        with tempfile.TemporaryDirectory() as directory:
            working_dir = Path(directory)
            cookie_path = working_dir / "youtube-cookies.txt"
            cookie_path.write_text("# Netscape HTTP Cookie File\n")
            source_path = working_dir / "youtube.m4a"
            source_path.write_bytes(b"audio")
            downloader = youtube_dl.return_value.__enter__.return_value
            downloader.extract_info.return_value = {"id": "aJJYFotzqB4"}
            downloader.prepare_filename.return_value = str(source_path)

            with patch(
                "app.transcription_service.YOUTUBE_COOKIES_FILE",
                str(cookie_path),
            ):
                _download_youtube_audio(
                    "https://www.youtube.com/watch?v=aJJYFotzqB4",
                    working_dir,
                )

        self.assertEqual(
            youtube_dl.call_args.args[0]["cookiefile"],
            str(cookie_path),
        )

    @patch("app.transcription_service.client.audio.transcriptions.create")
    @patch("app.transcription_service._extract_audio_chunks")
    @patch("app.transcription_service.YoutubeDL")
    def test_downloads_youtube_audio_and_transcribes_it_with_groq(
        self,
        youtube_dl,
        extract_audio_chunks,
        transcribe,
    ):
        youtube_url = "https://www.youtube.com/watch?v=aJJYFotzqB4"
        transcribe.return_value = SimpleNamespace(text="Transkrypt z Groqa.")

        with tempfile.TemporaryDirectory() as directory:
            working_dir = Path(directory)
            source_path = working_dir / "youtube.m4a"
            source_path.write_bytes(b"video audio")
            audio_path = working_dir / "audio-000.wav"
            audio_path.write_bytes(b"audio")
            downloader = youtube_dl.return_value.__enter__.return_value
            downloader.extract_info.return_value = {"id": "aJJYFotzqB4"}
            downloader.prepare_filename.return_value = str(source_path)
            extract_audio_chunks.return_value = [
                AudioChunk(audio_path, start=0, duration=1),
            ]

            result = transcribe_media_file(None, working_dir, youtube_url)

        self.assertEqual(result, "Transkrypt z Groqa.")
        downloader.extract_info.assert_called_once_with(youtube_url, download=True)
        extract_audio_chunks.assert_called_once_with(source_path, working_dir)
        transcribe.assert_called_once()
        self.assertEqual(transcribe.call_args.kwargs["model"], "whisper-large-v3")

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
