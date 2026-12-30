import json
import os
import unittest
from types import SimpleNamespace
from unittest.mock import patch

os.environ["GROQ_API_KEY"] = "test-groq-key"
os.environ["GEMINI_API_KEY"] = "test-gemini-key"
os.environ["AUTH_USERNAME"] = "TestUser"
os.environ["AUTH_PASSWORD"] = "test-only-account-password"
os.environ["AUTH_SECRET"] = "test-only-session-signing-key-not-a-real-secret"

from fastapi import HTTPException
from fastapi.testclient import TestClient
import httpx
from google.genai._gaos.lib.compat_errors import APIError as InteractionsAPIError

from app.ai_service import ask_groq, transcribe_youtube_video
from app.auth import COOKIE_NAME, create_session
from app.config import AI_MODEL, GEMINI_VIDEO_MODEL
from app.main import app


class GroqAnalysisTests(unittest.TestCase):
    @patch("app.ai_service.client", None)
    def test_reports_missing_groq_configuration(self):
        with self.assertRaises(HTTPException) as error:
            ask_groq(["Question"], "Context")

        self.assertEqual(error.exception.status_code, 503)
        self.assertIn("GROQ_API_KEY", error.exception.detail)

    @patch("app.ai_service.client")
    def test_sends_question_and_transcript_context_to_groq(self, groq_client):
        expected_result = {
            "answers": [
                {
                    "question": "Co obejmuje transkrypt?",
                    "answer": "Opisuje zakres zamówienia.",
                }
            ]
        }
        groq_client.chat.completions.create.return_value = SimpleNamespace(
            choices=[
                SimpleNamespace(
                    message=SimpleNamespace(
                        content=json.dumps(expected_result, ensure_ascii=False)
                    )
                )
            ]
        )

        result = ask_groq(
            ["Co obejmuje transkrypt?"],
            "Treść transkryptu z YouTube.",
        )

        self.assertEqual(result, expected_result)
        call = groq_client.chat.completions.create.call_args
        self.assertIn(
            "Treść transkryptu z YouTube.",
            call.kwargs["messages"][1]["content"],
        )
        self.assertEqual(call.kwargs["model"], AI_MODEL)

    @patch("app.routes.ask_groq", return_value={"answers": []})
    def test_analysis_route_passes_document_text_to_groq(self, ask_groq_mock):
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
        ask_groq_mock.assert_called_once()
        self.assertIn(transcript, ask_groq_mock.call_args.args[1])


class GeminiYouTubeTranscriptionTests(unittest.TestCase):
    @patch("app.ai_service.gemini_client", None)
    def test_requires_gemini_key_for_youtube_url(self):
        with self.assertRaises(HTTPException) as error:
            transcribe_youtube_video(
                "https://www.youtube.com/watch?v=aJJYFotzqB4"
            )

        self.assertEqual(error.exception.status_code, 503)
        self.assertIn("GEMINI_API_KEY", error.exception.detail)

    @patch("app.ai_service.gemini_client")
    def test_sends_only_youtube_transcription_request_to_gemini(self, gemini_client):
        youtube_url = "https://www.youtube.com/watch?v=aJJYFotzqB4"
        gemini_client.interactions.create.return_value = SimpleNamespace(
            output_text="Transkrypcja filmu."
        )

        transcript = transcribe_youtube_video(youtube_url)

        self.assertEqual(transcript, "Transkrypcja filmu.")
        call = gemini_client.interactions.create.call_args.kwargs
        self.assertEqual(call["model"], GEMINI_VIDEO_MODEL)
        self.assertEqual(call["input"][1], {"type": "video", "uri": youtube_url})
        self.assertEqual(
            call["generation_config"],
            {"max_output_tokens": 65536},
        )

    @patch("app.ai_service.gemini_client")
    def test_maps_interactions_model_not_found_to_actionable_error(self, gemini_client):
        error = InteractionsAPIError(
            "Model was not found",
            httpx.Request(
                "POST",
                "https://generativelanguage.googleapis.com/v1beta/interactions",
            ),
            body={"message": "Model was not found"},
        )
        error.status_code = 404
        gemini_client.interactions.create.side_effect = error

        with self.assertRaises(HTTPException) as raised:
            transcribe_youtube_video("https://www.youtube.com/watch?v=aJJYFotzqB4")

        self.assertEqual(raised.exception.status_code, 502)
        self.assertIn("GEMINI_VIDEO_MODEL", raised.exception.detail)


if __name__ == "__main__":
    unittest.main()
