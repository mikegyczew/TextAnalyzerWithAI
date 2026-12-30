import json
import os
import unittest
from types import SimpleNamespace
from unittest.mock import patch

os.environ["GEMINI_API_KEY"] = "test-gemini-key"
os.environ["GROQ_API_KEY"] = "test-groq-key"
os.environ["AUTH_USERNAME"] = "TestUser"
os.environ["AUTH_PASSWORD"] = "test-only-account-password"
os.environ["AUTH_SECRET"] = "test-only-session-signing-key-not-a-real-secret"

from fastapi import HTTPException
from fastapi.testclient import TestClient

from app.ai_service import ask_gemini, transcribe_youtube_video
from app.auth import COOKIE_NAME, create_session
from app.config import GEMINI_MODEL, GEMINI_VIDEO_MODEL
from app.main import app


class GeminiAnalysisTests(unittest.TestCase):
    @patch("app.ai_service.client", None)
    def test_reports_missing_gemini_configuration(self):
        with self.assertRaises(HTTPException) as error:
            ask_gemini(["Question"], "Context")

        self.assertEqual(error.exception.status_code, 503)
        self.assertIn("GEMINI_API_KEY", error.exception.detail)

    @patch("app.ai_service.client", None)
    def test_reports_missing_key_for_youtube_transcription(self):
        with self.assertRaises(HTTPException) as error:
            transcribe_youtube_video("https://www.youtube.com/watch?v=aJJYFotzqB4")

        self.assertEqual(error.exception.status_code, 503)
        self.assertIn("GEMINI_API_KEY", error.exception.detail)

    @patch("app.ai_service.client")
    def test_asks_gemini_video_model_for_a_transcript(self, gemini_client):
        youtube_url = "https://www.youtube.com/watch?v=aJJYFotzqB4"
        gemini_client.interactions.create.return_value = SimpleNamespace(
            output_text="Transkrypcja wypowiedzi z filmu."
        )

        transcript = transcribe_youtube_video(youtube_url)

        self.assertEqual(transcript, "Transkrypcja wypowiedzi z filmu.")
        call = gemini_client.interactions.create.call_args
        self.assertEqual(call.kwargs["model"], GEMINI_VIDEO_MODEL)
        self.assertEqual(
            call.kwargs["input"][1],
            {"type": "video", "uri": youtube_url},
        )
        self.assertIn("transkrypcję całej słyszalnej mowy", call.kwargs["input"][0]["text"])

    @patch("app.ai_service.client")
    def test_sends_question_and_transcript_context_to_gemini(self, gemini_client):
        expected_result = {
            "answers": [
                {
                    "question": "Co obejmuje transkrypt?",
                    "answer": "Opisuje zakres zamówienia.",
                }
            ]
        }
        gemini_client.interactions.create.return_value = SimpleNamespace(
            output_text=json.dumps(expected_result, ensure_ascii=False)
        )

        result = ask_gemini(
            ["Co obejmuje transkrypt?"],
            "Treść transkryptu z YouTube.",
        )

        self.assertEqual(result, expected_result)
        call = gemini_client.interactions.create.call_args
        self.assertIn("Treść transkryptu z YouTube.", call.kwargs["input"])
        self.assertEqual(call.kwargs["model"], GEMINI_MODEL)

    @patch("app.routes.ask_gemini", return_value={"answers": []})
    def test_analysis_route_passes_document_text_to_gemini(self, ask_gemini_mock):
        client = TestClient(app)
        client.cookies.set(COOKIE_NAME, create_session())
        transcript = "Transkrypt zawiera opis przedmiotu zamówienia."

        response = client.post(
            "/analyze",
            data={
                "questions": "Co zawiera transkrypt?",
                "document_text": transcript,
            },
        )

        self.assertEqual(response.status_code, 200)
        ask_gemini_mock.assert_called_once()
        self.assertIn(transcript, ask_gemini_mock.call_args.args[1])


if __name__ == "__main__":
    unittest.main()
