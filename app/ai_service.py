import json
import logging

from fastapi import HTTPException
from groq import APIConnectionError, APIStatusError, Groq

from .config import AI_MODEL, GROQ_API_KEY


logger = logging.getLogger("textanalyzerwithai.ai")
client = Groq(api_key=GROQ_API_KEY) if GROQ_API_KEY else None


def ask_groq(questions: list[str], context: str) -> dict:
    groq_client = client
    if groq_client is None:
        raise HTTPException(
            status_code=503,
            detail="Analiza AI jest niedostępna. Skonfiguruj GROQ_API_KEY.",
        )

    questions_text = "\n".join(
        f"{index}. {question}"
        for index, question in enumerate(questions, start=1)
    )
    prompt = f"""
Jesteś ekspertem analizującym dokumenty przetargowe.

Odpowiadaj WYŁĄCZNIE na podstawie dostarczonych
fragmentów dokumentu.

Jeżeli informacji potrzebnej do odpowiedzi nie ma
w dostarczonych fragmentach, napisz:

"Brak informacji w dostarczonych fragmentach dokumentu."

Nie wymyślaj informacji.

Odpowiedzi powinny być konkretne i możliwie krótkie.

PYTANIA:

{questions_text}

FRAGMENTY DOKUMENTU:

{context}

Zwróć WYŁĄCZNIE poprawny JSON:

{{
  "answers": [
    {{
      "question": "oryginalne pytanie",
      "answer": "odpowiedź"
    }}
  ]
}}

Zachowaj dokładną kolejność pytań.
"""

    logger.info(
        "Wysyłanie zapytania do modelu %s dla %d pytań",
        AI_MODEL,
        len(questions),
    )
    try:
        response = groq_client.chat.completions.create(
            model=AI_MODEL,
            messages=[
                {
                    "role": "system",
                    "content": (
                        "Jesteś dokładnym analizatorem dokumentów przetargowych. "
                        "Nie wolno Ci wymyślać danych."
                    ),
                },
                {"role": "user", "content": prompt},
            ],
            temperature=0,
            max_tokens=2000,
            response_format={"type": "json_object"},
        )
    except (APIConnectionError, APIStatusError) as error:
        logger.exception("Usługa Groq nie mogła wykonać analizy")
        if isinstance(error, APIStatusError) and error.status_code == 413:
            raise HTTPException(
                status_code=413,
                detail="Dokument lub liczba pytań jest za duża dla wybranego modelu.",
            ) from error
        raise HTTPException(
            status_code=502,
            detail="Usługa AI chwilowo nie mogła przetworzyć analizy.",
        ) from error

    choices = response.choices
    response_text = (
        choices[0].message.content
        if choices and choices[0].message
        else None
    )
    if not isinstance(response_text, str) or not response_text.strip():
        logger.error("Groq nie zwróciło tekstowej odpowiedzi")
        raise HTTPException(
            status_code=502,
            detail="Groq nie zwróciło odpowiedzi do analizy.",
        )

    try:
        result = json.loads(response_text)
    except json.JSONDecodeError as error:
        logger.exception("Groq zwróciło niepoprawny JSON")
        raise HTTPException(
            status_code=502,
            detail="Groq zwróciło niepoprawny JSON.",
        ) from error

    answers = result.get("answers") if isinstance(result, dict) else None
    if not isinstance(answers, list) or any(
        not isinstance(answer, dict)
        or not isinstance(answer.get("question"), str)
        or not isinstance(answer.get("answer"), str)
        for answer in answers
    ):
        logger.error("Groq zwróciło odpowiedź w nieprawidłowym formacie")
        raise HTTPException(
            status_code=502,
            detail="Groq zwróciło odpowiedź w nieprawidłowym formacie.",
        )
    return result
