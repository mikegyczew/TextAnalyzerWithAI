# TextAnalyzerWithAI

## Uruchomienie w Dockerze

Utwórz lokalny plik `.env` z wymaganymi zmiennymi środowiskowymi aplikacji, a
następnie uruchom jeden kontener:

```bash
docker compose up --build -d
```

Aplikacja będzie dostępna pod `http://localhost`. Compose mapuje port 80 hosta
bezpośrednio na aplikację; osobny kontener Nginx nie jest wymagany. Zatrzymanie:

```bash
docker compose down
```

## Transkrypcja nagrań

`POST /transcribe` zamienia nagranie na tekst. Endpoint wymaga zalogowanej sesji
(cookie `textanalyzerwithai_session`) i obsługuje `multipart/form-data` z jednym z pól:

- `file` — plik MP4 lub MP3 do 500 MB,
- `youtube_url` — adres filmu YouTube.

Przykład dla linku:

```bash
curl -X POST http://localhost/transcribe \
  -b cookies.txt \
  -F 'youtube_url=https://www.youtube.com/watch?v=VIDEO_ID'
```

Przykład dla pliku MP4:

```bash
curl -X POST http://localhost/transcribe \
  -b cookies.txt \
  -F 'file=@nagranie.mp4'
```

Zamiast MP4 możesz przesłać plik MP3, np. `-F 'file=@nagranie.mp3'`.

W odpowiedzi zwracany jest JSON zawierający `transcript`, liczbę znaków i słów.
Link YouTube jest najpierw używany do pobrania dostępnych napisów (preferowany
język `TRANSCRIPTION_LANGUAGE`, domyślnie `pl`, a następnie angielski). Jeśli
film nie ma napisów w tych językach, aplikacja próbuje pobrać audio i
transkrybować je przez Groq Whisper. Przesłane pliki MP4/MP3 również wymagają
`GROQ_API_KEY`. Dłuższe nagrania są dzielone na nachodzące na siebie fragmenty,
aby ograniczyć utratę słów na granicach.

YouTube może blokować adresy IP serwerów chmurowych, w tym Rendera. W takim
przypadku można skonfigurować `SUPADATA_API_KEY` w zmiennych środowiskowych
Rendera. Aplikacja pobiera wtedy istniejące napisy przez Supadata (`mode=native`),
bez zlecania tej usłudze generowania transkrypcji. Plan Free Supadata obejmuje
100 zapytań miesięcznie; wymagany klucz można uzyskać po założeniu konta.

Bez `SUPADATA_API_KEY` aplikacja próbuje pobrać napisy bezpośrednio z YouTube.
Jeśli IP serwera jest blokowane, błąd może wymagać proxy skonfigurowanego przez
`YOUTUBE_PROXY_URL`. Zmienna ta jest używana również przy zapasowym pobieraniu
audio.

Analiza dokumentów i wstawionego transkryptu korzysta z Gemini:

- `GEMINI_API_KEY` — wymagany do analizy,
- `GEMINI_MODEL` — opcjonalny; domyślnie `gemini-3.6-flash`.

Po transkrypcji tekst zostaje wstawiony do dotychczasowego pola treści. Można
następnie zadawać pytania w ten sam sposób co przy wklejonym tekście; odpowiedzi
generuje Gemini.

## Logowanie SSO z Portfolio Hub

`POST /sso/consume` przyjmuje formularz URL-encoded z polem `ticket`. Bilet
Portfolio Hub musi być podpisany HS256 i zawierać wymagane claims; jest
jednorazowy. Po poprawnej walidacji aplikacja ustawia to samo cookie sesji co
zwykłe logowanie i przekierowuje na `/`.

W Renderze skonfiguruj:

- `PORTFOLIO_HUB_SSO_SECRET` — ten sam wspólny sekret co
  `Wake__Sso__tender-ai__SharedSecret` w Portfolio Hub; ustaw go tylko w
  Environment Variables, nigdy w repozytorium.
- `DATABASE_URL` — internal connection string do współdzielonej bazy
  PostgreSQL utworzonej w Renderze i podłączonej do tej usługi. Jest wymagany,
  by blokada ponownego użycia działała po restarcie i na wielu instancjach.
- `AUTH_USERNAME` i `AUTH_PASSWORD` — dotychczasowe dane zwykłego logowania.
  Pozostaw obecne wartości, aby zachować ten sposób logowania; hasło ustaw
  wyłącznie w Environment Variables, nie w kodzie.

`PORTFOLIO_HUB_SSO_USERNAME` jest opcjonalne i domyślnie wynosi `TestUser`.
Musi dokładnie odpowiadać `AUTH_USERNAME`, bo aplikacja ma obecnie jedno konto
konfigurowane tymi zmiennymi i SSO loguje do tego samego konta, co zwykły
formularz. Jeśli istniejący login ma inną nazwę, ustaw
`PORTFOLIO_HUB_SSO_USERNAME` na tę nazwę, zachowując `AUTH_USERNAME` i
`AUTH_PASSWORD`. Aby nazwać jedyne skonfigurowane konto `TestUser`, ustaw
`AUTH_USERNAME=TestUser` i `PORTFOLIO_HUB_SSO_USERNAME=TestUser`; nie dodaje to
drugiego konta. Aplikacja nie tworzy użytkownika automatycznie. Hasło jest
wyłącznie do zwykłego logowania — Portfolio Hub go nie przechowuje, a SSO go
nie potrzebuje.
