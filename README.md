# Media Downloader Telegram Bot

Bot Telegram do pobierania video/audio z YouTube, Vimeo, TikTok, Instagram, LinkedIn, X oraz podcastów (Spotify, Castbox, TOK FM) z funkcjami transkrypcji i podsumowań AI.

## MCP on a private host

ytdown also provides an MCP server for single YouTube videos: metadata, video/audio
downloads, transcription and summaries. The server runs on a private host, alongside
the Telegram bot in a separate service and virtual environment. Claude Desktop
connects through an SSH/stdio bridge over Tailscale; processing and API credentials
stay on the Raspberry Pi.

- [Remote deployment and Claude Desktop configuration, including Windows/WSL](docs/mcp-remote.md)
- [MCP installation, tools, limits and ChatGPT access options](docs/mcp.md)
- [systemd service definition](deploy/ytdown-mcp.service)

The deployed HTTP endpoint is private to Tailscale and requires a bearer token.
The backend listens on loopback; MCP is not exposed through Tailscale Funnel.
The SSH bridge reads the token on the server, so client configuration contains no token.
All authorized clients share one owner's jobs and files. YouTube cookies are
disabled by default. ChatGPT account-side connection setup is described separately
in the MCP guide.

### Video quality

MCP `start_job` defaults to `quality="best"`, selecting the highest available
source resolution, including 4K and 8K. Available presets are `4320p`, `2160p`,
`1440p`, `1080p`, `720p`, `480p` and `360p`. Presets prefer formats up to that
height, with a source-format fallback when none match; they are not strict caps.
Resolution takes priority over codec compatibility, so the source may use VP9
or AV1. Storage and processing limits still apply.

In Telegram, choose **Video — maksymalna rozdzielczość źródła**. The option is also
available in the large-file menu, alongside 2160p, 1440p and lower presets.

### Large files and 7z archives

| Setting | MCP video/audio | Standard Telegram video/audio downloads |
| --- | --- | --- |
| Maximum media file | 10 GiB | 10 GiB with `7z` installed |
| Archive trigger | Automatically above 1000 MiB | **Wyślij jako 7z** offered above the active upload threshold |
| Maximum part size | 1000 MiB | 1900 MiB with MTProto; 49 MiB with Bot API only |
| Without `7z` | Oversized output fails with an installation message | Download limit remains 1000 MiB |

Install the system `7z` executable on the server for archive support; it is
already installed on the server. Telegram transcription retains its 1000 MiB input
limit. The Telegram sizes above apply to the standard downloader; Spotify flows
have their own limits described below.

Archives use 7z store mode: splitting does not re-encode media or reduce quality,
and is intended to fit transfer limits rather than shrink compressed video.
Download **all parts** into one folder, keep their names, and extract `.7z.001`
with 7-Zip. For example:

```bash
7z x media.7z.001
```

MCP lists every part plus `rozpakowanie.txt`. Retrieve large files through the
authenticated HTTP artifact endpoint or SSH, outside the model context; they
are not automatically attached to the chat. See [artifact retrieval](docs/mcp.md#tools-and-output).

Download and archive checks reserve 2 GiB of free disk space, including room for
temporary merging or archive copies. MCP also limits each job to 22 GiB of
temporary output and two hours of processing. Failed or cancelled MCP jobs lose
their partial output; completed results expire after 24 hours. The deployed service
allows one active MCP job. Standard Telegram downloads use separate temporary
folders, retaining files only when handed to the pending archive workflow.

## Polish subtitles for films on a network share

`/filmy` browses a mounted folder and creates a Polish `.srt` next to a film. Pasting a Windows
path (`share\...`) works too. A whole folder can be queued; films run one at a time and the
queue survives a restart.

Several episodes can be chosen by number: press **Wybierz odcinki** in a season folder and type
`1-5, 8, 12`, or send `/filmy s04 1-5, 8, 12` (with a title before the season if several series match).
Numbers come from file names (`S04E12`, `4x12`). The bot lists the episodes and the estimated cost first.

1. A Polish subtitle file next to the film is checked against the speech (three samples of about
   three minutes). It is kept, saved as a time-corrected copy, or replaced by new subtitles in
   `Film.pl.srt`. An existing file is never overwritten.
2. An embedded Polish text track is saved to a file.
3. An English file (checked the same way) or embedded English text track is translated.
4. Otherwise ElevenLabs Scribe v3 transcribes the audio, read directly from the share.

Claude Sonnet 5.6 translates. The file grows from the beginning while the film is processed.
Measured cost of a 21-minute episode: about $0.27 for translation plus $0.07 for speech.

| Setting | Meaning |
|---|---|
| `SUBTITLES_FILMS_DIR` | Mounted share; empty turns the feature off. |
| `SUBTITLES_INITIAL_FOLDER` | First folder on the `/filmy` list, relative to the share. |
| `SUBTITLES_SHARE_NAME` | Name of the mounted folder, used to recognize pasted paths. |
| `SUBTITLES_MONTHLY_LIMIT_USD` | Spending limit shared by all users, 50 by default. |

Bot users see only mapped folders. The admin (`ADMIN_CHAT_ID`, which must be set for this) adds and removes
them with buttons in `/filmy`, or by pasting the Windows path of a folder that is not on the list yet.

State is kept in `subtitle_jobs/` (spending ledger, queue, unfinished films, characters per series).
Image-based subtitles (PGS, VobSub) are not read.

## Media studio (Telegram)

The studio adds topic-based audio montages, visual analysis, captioned portrait
clips and an opt-in topic radar. Start with `/studio` in Telegram.

| Command | Behavior |
| --- | --- |
| `/zapisz [URL]` | Retain audio and timed source cues from the last link/upload or an explicit URL. |
| `/zapisz video [URL]` | Retain video for visual analysis and clip rendering. |
| `/materialy` | Select up to three recordings, mark reviewed material, retrieve gallery analysis IDs or delete sources. |
| `/montaz 20 topic` | Select relevant original statements and assemble an MP3 of **at most** 20 minutes, with a source map. The duration is a ceiling, not a padding target. |
| `/klipy topic` | Produce up to three 30–90 second 720 × 1280 clips with Polish captions and a source map. |
| `/analizuj request` | Analyze the last TikTok/Instagram gallery, or 12 evenly spaced frames from a selected saved video. |
| `/analizuj ID request` | Analyze a specific saved video; a gallery ID retrieves its existing analysis. IDs appear in `/materialy`. |
| `/radar` | Show watch settings, source limitations and configuration instructions. |
| `/stop` | Stop a queued/running studio operation. A provider request already in flight may finish before cancellation is observed. |

AI selects existing cue IDs; the server derives and validates cut times against
the retained source. Montages contain the original audio. Clip captions are
translated to Polish while retaining cue timing. Clips currently use a fixed
center crop, without face tracking or manual reframing. Visual analysis handles
all images in a gallery, up to 20; video analysis explicitly covers 12 sampled
frames and can miss short events. Findings cite gallery pages or frame times.

Sources are isolated by chat in `media_library/` (gitignored), survive restarts
and expire after seven days. Limits: 16 sources per chat, 512 MiB/two hours per
source, a 5 GiB shared library and a 2 GiB disk reserve. Generated outputs stay
under 49 MiB for the Bot API. Temporary render files are removed after delivery;
abandoned workspaces expire after 24 hours. At most two studio operations run
at once, and each chat has one active operation. Existing downloader limits are
unchanged.

Source captions take precedence over paid speech recognition. Transcription
retains word timing and real chunk offsets in a `.timeline.json` sidecar; the
studio stores validated sentence/cue timing in its manifest. Incomplete or
untimed transcripts cannot be used for editing. Analysis, clip selection,
translation and optional transcription use the existing OpenRouter key.
`MEDIA_VISION_MODEL` optionally overrides the image model (default:
`anthropic/claude-haiku-4.5`). No additional API key is needed.

### Configure the topic radar

The radar remains inactive until a user adds a watch. It supports YouTube
channels/playlists and public HTTPS RSS/Atom feeds. For example:

```text
/radar dodaj https://www.youtube.com/@CHANNEL/videos | practical agent evaluation
/radar dodaj https://example.org/podcast/feed.xml | battery recycling
/radar sprawdz
/radar pauza ID
/radar wznow ID
/radar usun ID
```

Replace the example addresses with actual sources. A new watch marks the current
feed entries as seen and checks **future** entries every four hours. Limits are
five watches and six paid novelty analyses per rolling 24 hours per chat. The
radar compares new transcripts with previous source quotes and reviewed material
(up to 100,000 characters of baseline). Notifications require a relevant new
argument/evidence and a verbatim quote validated against the source. Novelty is
an AI judgment relative to that bounded memory. Delivery failures are retried
from a durable outbox without repeating the analysis.

By default, sources without YouTube captions or RSS VTT transcripts are skipped
and the reason appears in `/radar status`. To permit speech recognition for a
particular watch, use `/radar ai ID on`; disable it with `/radar ai ID off`.
Opt-in speech recognition is limited to **one recording of at most one hour per
rolling 24 hours per chat** and uses paid OpenRouter transcription. Retries
consume quota conservatively. Disabling a watch or losing authorization stops
future analysis and notification delivery. Feed/media fetches reject private,
loopback, link-local and Tailscale destinations, pin the resolved public address
for TLS, revalidate redirects and enforce download limits.

## Funkcje

### Podstawowe
- **Multi-platform**: pobieranie z YouTube, Vimeo, TikTok, Instagram, LinkedIn, X (via yt-dlp), podcastów Spotify i Castbox, audycji TOK FM (własna wtyczka yt-dlp) oraz utworów dopasowanych w YT Music
- Video at the highest available source resolution, including 4K/8K, plus lower-quality presets
- Ekstrakcja ścieżek audio (MP3, M4A, FLAC, WAV, Opus)
- Automatyczna transkrypcja audio (ElevenLabs Scribe v3 przez OpenRouter), z rozróżnianiem mówców; nazwiska z opisu odcinka (np. TOK FM) pomagają je poprawnie zapisać
- **Rozpoznawanie rozmówców** — gdy w nagraniu słychać kilka osób, bot może je podpisać (Claude Sonnet 5.6), także na podstawie podanej listy uczestników
- **Napisy YouTube jako źródło transkrypcji** — natychmiastowe pobieranie napisów (manualnych lub automatycznych) bez zużycia tokenów AI
- **Poprawianie transkrypcji** — opisujesz zmiany, a bot odsyła cały poprawiony plik i listę poprawek; reszta tekstu zostaje słowo w słowo (Claude Sonnet 5.6)
- Własne polecenia do transkrypcji (Claude Sonnet 5.6)
- Generowanie podsumowań transkrypcji (Claude Sonnet 5.6 przez OpenRouter)
- **Transkrypcja przesłanych plików audio** — wiadomości głosowe, pliki audio i dokumenty audio (np. notatki głosowe z WhatsApp)
- **Transkrypcja przesłanych plików video** — ekstrakcja audio z MP4, MKV, AVI, MOV, WebM
- Przycinanie audio według znaczników czasu (✂️), także kilku fragmentów naraz
- Ochrona dostępu kodem PIN
- Interfejs wiersza poleceń (CLI) z pełnym wsparciem dla wyboru formatu, jakości i audio
- Bot Telegram z interaktywnym menu
- Warunkowe menu per platforma (np. TikTok: ukryty FLAC i zakres czasowy)

### Obsługiwane platformy
| Platforma | Domeny | Uwagi |
|-----------|--------|-------|
| YouTube | youtube.com, youtu.be, music.youtube.com | Pełne wsparcie (video, audio, napisy, zakres czasowy) |
| Vimeo | vimeo.com, player.vimeo.com | Video, audio, transkrypcja |
| TikTok | tiktok.com, vm.tiktok.com, vt.tiktok.com, m.tiktok.com | Videos and photo galleries, including short share links |
| Instagram | instagram.com | Reels i posty video przez yt-dlp. Zdjęcia i karuzele wymagają dodatkowo `instaloader` oraz `cookies.txt` |
| LinkedIn | linkedin.com | Posty video. Wymaga cookies.txt |
| X (Twitter) | x.com, twitter.com, mobile.twitter.com | Video z tweetów. Treści oznaczone jako Sensitive wymagają cookies.txt |
| Spotify | open.spotify.com | Odcinki podcastów oraz linki do utworów, albumów i playlist. Muzyka jest dopasowywana do oficjalnych publikacji YT Music/YouTube; natywne wideo podcastów wymaga cookies Spotify |
| TOK FM | audycje.tokfm.pl | Odcinki audycji (link audycje.tokfm.pl/podcast/…). Płatne odcinki wymagają cookies konta premium w cookies.txt; linki do całych audycji nie są obsługiwane |

TikTok photo posts show a **Pobierz zdjęcia** button. Photos are sent in their
original order as Telegram albums of up to 10 images; a single remaining image
is sent separately. Images are converted to JPEG for Telegram, with bounded
downloads and temporary-file cleanup. Existing TikTok cookies in `cookies.txt`
are used when available. No additional package or online downloader is required.

### Bezpieczeństwo
- Rate limiting - max 10 requestów/minutę per użytkownik
- Media downloads up to 10 GiB with archive support; see [large-file limits](#large-files-and-7z-archives)
- Walidacja URL - whitelist domen (YouTube, Vimeo, TikTok, Instagram, LinkedIn, X, Spotify, Castbox, TOK FM), wymagany HTTPS
- Blokada po 3 nieudanych próbach PIN (15 minut)
- Logowanie nieudanych prób PIN + powiadomienia Telegram do admina
- Walidacja format_id przed przekazaniem do yt-dlp
- Walidacja zakresu czasowego względem długości filmu
- Komenda `/logout` do zakończenia sesji
- Wsparcie dla zmiennych środowiskowych
- JSON persistence dla autoryzowanych użytkowników
- Historia pobrań z rozróżnieniem sukcesów i błędów

### Zarządzanie plikami
- Automatyczne czyszczenie plików starszych niż 24h
- Agresywne czyszczenie (6h) gdy mało miejsca na dysku (<5GB)
- Monitoring przestrzeni dyskowej
- Katalogi per użytkownik (chat_id)

## Wymagania

- Python 3.12+
- ffmpeg (zainstalowany w systemie)
- deno (wymagany przez yt-dlp do rozwiązywania YouTube JS challenges)
- Poetry (opcjonalnie, zalecane) lub pip

### Zależności opcjonalne

- `pyrogram` with `TELEGRAM_API_ID` and `TELEGRAM_API_HASH` for large Telegram transfers through MTProto
- `7z` (system executable) for multipart archives; required for oversized MCP output
- MCP Python dependencies: `pip install -r requirements-mcp.txt` or `poetry install -E mcp`
- `instaloader` - potrzebny do zdjęć i karuzel z Instagrama

Instalacja opcjonalnych dodatków:

```bash
pip install pyrogram
pip install instaloader
```

## Instalacja

### Opcja 1: Instalacja z Poetry (zalecane)

```bash
# Klonuj repozytorium
git clone https://github.com/auditlog/ytdown.git
cd ytdown

# Zainstaluj Poetry (jeśli nie masz)
curl -sSL https://install.python-poetry.org | python3 -
# lub na Windows: (Invoke-WebRequest -Uri https://install.python-poetry.org -UseBasicParsing).Content | py -

# Zainstaluj zależności projektu
poetry install

# Aktywuj środowisko wirtualne
poetry shell

# Lub uruchom bezpośrednio przez Poetry
poetry run python main.py
```

Poetry instaluje zależności z `pyproject.toml`. Biblioteki opcjonalne, takie jak `instaloader`, doinstaluj osobno, jeśli chcesz używać tych funkcji.

### Opcja 2: Instalacja z pip (tradycyjna)

```bash
# Klonuj repozytorium
git clone https://github.com/auditlog/ytdown.git
cd ytdown

# Utwórz środowisko wirtualne
python -m venv venv
source venv/bin/activate  # Linux/macOS
# lub: venv\Scripts\activate  # Windows

# Zainstaluj zależności
pip install -r requirements.txt
```

Jeśli chcesz obsługi MTProto lub zdjęć/karuzel z Instagrama, doinstaluj również zależności opcjonalne:

```bash
pip install instaloader
```

### Instalacja deno

Deno jest wymagany przez yt-dlp jako JavaScript runtime do rozwiązywania YouTube JS challenges (szyfrowanie podpisów URL i n-parameter). Bez niego część filmów YouTube zwróci błąd "This video is not available".

```bash
curl -fsSL https://deno.land/install.sh | sh
```

Po instalacji upewnij się, że `~/.deno/bin` jest w PATH.

### Instalacja ffmpeg

**Ubuntu/Debian:**
```bash
sudo apt update
sudo apt install ffmpeg
```

**macOS:**
```bash
brew install ffmpeg
```

**Windows:**
- Pobierz z [ffmpeg.org](https://ffmpeg.org/download.html)
- Rozpakuj i dodaj do PATH

## Konfiguracja

### Opcja 1: Interaktywna konfiguracja (zalecane)

```bash
python setup_config.py
```

### Opcja 2: Plik konfiguracyjny

Utwórz plik `api_key.md` w głównym katalogu:

```
TELEGRAM_BOT_TOKEN=twój_token_bota
OPENROUTER_API_KEY=twój_klucz_openrouter
PIN_CODE=12345678
ADMIN_CHAT_ID=twój_telegram_user_id
SPOTIFY_CLIENT_ID=twój_spotify_client_id
SPOTIFY_CLIENT_SECRET=twój_spotify_client_secret
```

`PIN_CODE` musi mieć dokładnie 8 cyfr.

Klucze Spotify uzyskasz na [Spotify Developer Dashboard](https://developer.spotify.com/) — utwórz aplikację z Web API.
Są potrzebne **wyłącznie** starszej ścieżce audio (iTunes/YouTube). Pobieranie wideo prosto ze Spotify
ich nie używa — wymaga za to pliku `spotify_cookies.txt` (patrz [Cookies](#cookies-opcjonalne-dla-platform-wymagających-logowania)).

**UWAGA**: Plik `api_key.md` jest ignorowany przez git - nie commituj go do repozytorium!

### Opcja 3: Zmienne środowiskowe (najbezpieczniejsze)

**Linux/macOS/WSL:**
```bash
export TELEGRAM_BOT_TOKEN="twój_token"
export OPENROUTER_API_KEY="twój_klucz"
export PIN_CODE="12345678"
export ADMIN_CHAT_ID="twój_telegram_user_id"
export SPOTIFY_CLIENT_ID="twój_spotify_client_id"
export SPOTIFY_CLIENT_SECRET="twój_spotify_client_secret"
```

**Windows (PowerShell):**
```powershell
$env:TELEGRAM_BOT_TOKEN="twój_token"
$env:OPENROUTER_API_KEY="twój_klucz"
$env:PIN_CODE="12345678"
$env:ADMIN_CHAT_ID="twój_telegram_user_id"
$env:SPOTIFY_CLIENT_ID="twój_spotify_client_id"
$env:SPOTIFY_CLIENT_SECRET="twój_spotify_client_secret"
```

### Jak uzyskać ADMIN_CHAT_ID?

`ADMIN_CHAT_ID` to Twój numeryczny identyfikator użytkownika Telegram. Bot wysyła na ten ID powiadomienia o nieudanych próbach logowania i blokadach. Aby go poznać:

1. Napisz do bota [@userinfobot](https://t.me/userinfobot) na Telegramie
2. Bot odpowie Twoim ID (np. `123456789`)
3. Wpisz ten numer jako `ADMIN_CHAT_ID` w konfiguracji

Parametr jest opcjonalny — bez niego bot działa normalnie, ale nie wysyła powiadomień bezpieczeństwa.

### Cookies (opcjonalne, dla platform wymagających logowania)

Plik `cookies.txt` jest potrzebny gdy:
- YouTube blokuje pobieranie komunikatem "Sign in to confirm you're not a bot"
- Instagram wymaga logowania do treści
- LinkedIn wymaga logowania do postów video
- TikTok blokuje pobieranie bez sesji
- TOK FM: odcinki premium (wystarczy ciasteczko PHPSESSID z domeny .tokfm.pl)

Przy podmianie `cookies.txt` (np. po odświeżeniu cookies YouTube) zachowaj linie z domeny `.tokfm.pl`. Bez nich bot przestanie pobierać płatne odcinki TOK FM i zgłosi wygaśnięcie sesji. Dotyczy to też `scripts/filter_cookies.py`, który zostawia tylko cookies YouTube i Google — po jego użyciu dopisz linię TOK FM ponownie.

Dodatkowo:
- zdjęcia i karuzele z Instagrama wymagają zainstalowanego `instaloader`
- duże pliki z Telegrama wymagają `pyrogram` oraz `TELEGRAM_API_ID` i `TELEGRAM_API_HASH`

Jak uzyskać cookies:
1. Zainstaluj rozszerzenie **"Get cookies.txt LOCALLY"** w przeglądarce (Chrome/Firefox)
2. Zaloguj się na daną platformę (YouTube, Instagram, LinkedIn, TikTok, TOK FM)
3. Wyeksportuj cookies do pliku `cookies.txt`
4. Umieść plik w głównym katalogu projektu (`ytdown/cookies.txt`)

Bot automatycznie wykrywa brak cookies i wyświetla odpowiedni komunikat.

**UWAGA**: Plik `cookies.txt` zawiera dane sesji — nie udostępniaj go i nie commituj do repozytorium! Jest ignorowany przez git.

#### Medium and Wyborcza article downloads

In the private chat associated with a positive `ADMIN_CHAT_ID`, send a Medium
story link and choose DOCX, PDF, or both. Set `ARTICLE_MEDIUM_COOKIES_FILE` to
the path of a dedicated Netscape cookie file on the Telegram bot host. The
service reads it again for each request. PDF export uses DejaVu Sans fonts
from the Linux `fonts-dejavu-core` package.

For a Wyborcza article, send its individual HTTPS link on `wyborcza.pl` in
the same chat. Set `ARTICLE_WYBORCZA_COOKIES_FILE` to the absolute path of
a separate Netscape export (`cookies_wyborcza.txt`, ignored by Git).
The reader checks the session and the delivered article body before offering
the document. It fetches editorial images from the publisher CDN without cookies.

City editions, BIQdata, Wyborcza.biz, Wysokie Obcasy and Magazyn Kuchnia may
use separate hosts. For these addresses, send a saved HTML file with the full
article. The offline reader supports pages that use the recognized article
template. A shared sign-in page alone does not establish subscription access.

If Medium requests browser verification, open the full article in your signed-in
browser, save the page as HTML and send the individual HTML file (up to 5 MiB)
to the bot. The import converts the text present in that file offline and uses
captions or alt text for illustrations.

#### Osobny plik cookies dla Spotify (`spotify_cookies.txt`)

Pobieranie wideo i audio prosto ze Spotify korzysta z **osobnego** słoika ciasteczek —
`spotify_cookies.txt` w głównym katalogu projektu (ścieżkę zmienia klucz `SPOTIFY_COOKIES_FILE`).
Rozpoznawana jest również typowa nazwa eksportu `open.spotify.com_cookies.txt`.
Jest celowo oddzielony od `cookies.txt`: ciasteczko `sp_dc` uwierzytelnia odtwarzacz webowy
Spotify i nie ma nic wspólnego z yt-dlp, więc mieszanie obu plików byłoby mylące.

Jak go przygotować:
1. Zaloguj się na `open.spotify.com` w przeglądarce
2. Wyeksportuj ciasteczka tej domeny do formatu Netscape (to samo rozszerzenie co wyżej)
3. Zapisz plik jako `ytdown/spotify_cookies.txt` — musi zawierać wpis `sp_dc`

Ta ścieżka **nie wymaga** `SPOTIFY_CLIENT_ID` ani `SPOTIFY_CLIENT_SECRET` — komplet metadanych
odcinka pochodzi ze strony embed. Klucze Web API są nadal potrzebne wyłącznie starszej ścieżce
audio (dopasowanie odcinka w iTunes lub na YouTube), która obsługuje odcinki bez wideo.

Link do pojedynczego utworu wyświetla wybór MP3/M4A po dopasowaniu tytułu, wykonawcy i czasu
do YT Music. Link do albumu lub playlisty otwiera stronicowane menu wielokrotnego wyboru
(maksymalnie 500 pozycji). Zaznaczone utwory można wysłać pojedynczo albo spakować jako MP3/M4A
do archiwów 7z po 50, 100 lub wszystkie naraz. Każde archiwum jest dodatkowo dzielone na
wolumeny do około 1 GB. Odczyt playlist wymaga jednorazowego połączenia konta właściciela lub
współpracownika przez Spotify OAuth. Bot nie pobiera chronionego strumienia muzycznego Spotify
i nie obchodzi DRM.

#### Autoryzacja playlist Spotify (OAuth)

Same cookies `sp_dc` uwierzytelniają odtwarzacz embed, ale nie nadają botowi uprawnień Web API
do playlist użytkownika. Dla playlist skonfiguruj:

```text
SPOTIFY_CLIENT_ID=...
SPOTIFY_CLIENT_SECRET=...
SPOTIFY_REDIRECT_URI=https://twoj-host.example/spotify/callback
SPOTIFY_OAUTH_CALLBACK_HOST=127.0.0.1
SPOTIFY_OAUTH_CALLBACK_PORT=8091
```

Adres `SPOTIFY_REDIRECT_URI` musi być wpisany identycznie w Redirect URIs aplikacji w Spotify
Developer Dashboard. Publiczne HTTPS powinno przekazywać tę ścieżkę do lokalnego listenera
HTTP na skonfigurowanym porcie. Następnie administrator używa `/spotify_login` w Telegramie
i zatwierdza dwa zakresy tylko do odczytu: `playlist-read-private` oraz
`playlist-read-collaborative`. Token jest zapisywany w `spotify_oauth.json` z uprawnieniami
`600` i automatycznie odświeżany. `/spotify_logout` usuwa lokalną autoryzację.

**UWAGA**: `spotify_cookies.txt` to żywe poświadczenie sesji — traktuj go jak hasło.
Wzorce `*cookies*.txt` są ignorowane przez git.

### Pliki runtime i lokalne artefakty

Te pliki nie są częścią kodu aplikacji i powinny pozostać lokalne:

- `.env`
- `api_key.md`
- `cookies.txt`
- `spotify_cookies.txt`
- `spotify_oauth.json`
- `authorized_users.json`
- `download_history.json`
- `downloads/`
- `backup/`

Repozytorium powinno zawierać kod, testy i konfigurację projektu, ale nie lokalne sekrety, backupy ani dane runtime.

## Uruchomienie

### Bot Telegram
```bash
python main.py
# lub (Poetry):
poetry run python main.py
```

### Tryb CLI (interfejs tekstowy)

#### Opcje wiersza poleceń

| Opcja | Opis | Domyślnie |
|-------|------|-----------|
| `--cli` | Uruchom w trybie wiersza poleceń (wymagane) | - |
| `--url <URL>` | URL filmu YouTube | - |
| `--list-formats` | Wyświetl dostępne formaty bez pobierania | - |
| `--format <ID>` | Pobierz konkretny format (ID z listy formatów) | najlepsza jakość |
| `--format auto` | Automatyczny wybór najlepszej jakości | - |
| `--audio-only` | Pobierz tylko ścieżkę audio | - |
| `--audio-format <FORMAT>` | Format audio: mp3, m4a, wav, flac, opus, vorbis | mp3 |
| `--audio-quality <QUALITY>` | Jakość audio (0-9 dla vorbis/opus, 0-330 dla mp3) | 192 |
| `--start <TIMESTAMP>` | Czas rozpoczęcia klipu (SS, MM:SS, HH:MM:SS) | - |
| `--to <TIMESTAMP>` | Czas zakończenia klipu (SS, MM:SS, HH:MM:SS) | - |

#### Przykłady użycia

```bash
# Pobierz film w najlepszej jakości
python main.py --cli --url "https://www.youtube.com/watch?v=dQw4w9WgXcQ"

# Wyświetl dostępne formaty
python main.py --cli --url "https://www.youtube.com/watch?v=dQw4w9WgXcQ" --list-formats

# Pobierz konkretny format (np. 137 = 1080p)
python main.py --cli --url "https://www.youtube.com/watch?v=dQw4w9WgXcQ" --format 137

# Pobierz samo audio jako MP3
python main.py --cli --url "https://www.youtube.com/watch?v=dQw4w9WgXcQ" --audio-only

# Pobierz audio w formacie FLAC z najwyższą jakością
python main.py --cli --url "https://www.youtube.com/watch?v=dQw4w9WgXcQ" --audio-only --audio-format flac --audio-quality 0

# Pobierz fragment filmu (od 1:30 do 5:00)
python main.py --cli --url "https://www.youtube.com/watch?v=dQw4w9WgXcQ" --start 1:30 --to 5:00
```

### Testy
```bash
# Uruchom wszystkie testy
python -m pytest tests/

# Uruchom z widocznym postępem
python -m pytest tests/ -v

# Uruchom konkretny plik testowy
python -m pytest tests/test_subtitles.py -v
```

## Komendy bota Telegram

| Komenda | Opis |
|---------|------|
| `/start` | Rozpocznij korzystanie z bota |
| `/help` | Pomoc i instrukcje |
| `/stop` | Zatrzymaj trwające pobieranie lub przetwarzanie |
| `/history` | Historia pobrań i statystyki użytkownika |
| `/logout` | Wyloguj się z bota (zakończ sesję) |
| `/status` | Miejsce na dysku i statystyki (administrator) |
| `/cleanup` | Ręczne usunięcie plików starszych niż 24 h (administrator) |
| `/users` | Lista autoryzowanych użytkowników (administrator) |
| `/spotify_login` | Połącz konto Spotify do odczytu prywatnych i współdzielonych playlist (administrator) |
| `/spotify_logout` | Usuń zapisaną autoryzację Spotify (administrator) |

## Używanie bota

### Pobieranie video/audio z platform
1. Znajdź swojego bota na Telegramie
2. Wyślij `/start`
3. Wprowadź kod PIN
4. Wyślij link z obsługiwanej platformy (YouTube, Vimeo, TikTok, Instagram, LinkedIn, X, Spotify, Castbox, TOK FM)
5. Wybierz format i jakość
6. Opcjonalnie: wybierz transkrypcję lub streszczenie
   - Jeśli film ma napisy YouTube — możesz wybrać gotowe napisy (natychmiastowo, 0 tokenów) lub transkrypcję AI (minuty, płatne modele przez OpenRouter)

### Audycje TOK FM
1. Wyślij link do odcinka (`audycje.tokfm.pl/podcast/<id>,...`). Link do całej audycji (`audycje.tokfm.pl/audycja/...`) dostanie prośbę o link do konkretnego odcinka
2. Bot pokazuje tytuł i czas trwania oraz menu podcastu: `Audio (MP3)`, `Audio (M4A)`, **✂️ Pobierz i przytnij**, transkrypcja i streszczenie
3. Odcinki premium wymagają w `cookies.txt` ciasteczka `PHPSESSID` z domeny `.tokfm.pl` z konta z dostępem premium (patrz [Cookies](#cookies-opcjonalne-dla-platform-wymagających-logowania)). Bez ważnej sesji bot odmawia pobrania i prosi o odświeżenie cookies
4. Źródłem jest MP3 64 kb/s (ok. 20 MB na 42 minuty), dlatego bot nie oferuje FLAC ani zakresu czasowego przed pobraniem

### Podcasty Spotify
1. Wyślij link do odcinka podcastu ze Spotify (`open.spotify.com/episode/...`)
2. Bot sprawdza, czy odcinek ma wideo, i buduje klawiaturę z faktycznie dostępnych źródeł —
   przycisk, który przy obecnej konfiguracji nie zadziałałby, nie jest pokazywany
3. Dla odcinków wideo (wymagany `spotify_cookies.txt`): `Video 1080p`, `720p`, `480p`, `320p`
   oraz `Audio (M4A) — Spotify`, pobierane bezpośrednio z CDN Spotify. Etykieta przycisku
   zawiera szacowany rozmiar pliku
4. Dla odcinków bez wideo (lub bez ciasteczek): starsza ścieżka audio — bot wyszuka odcinek
   w iTunes (priorytet — bezpośredni MP3) lub na YouTube (fallback). Wymaga
   `SPOTIFY_CLIENT_ID` i `SPOTIFY_CLIENT_SECRET`
5. Transkrypcja: gdy odcinek ma napisy WebVTT, bot używa ich jako źródła transkrypcji —
   wynik jest natychmiast, bez kosztu API i bez limitu długości nagrania. Gdy napisów nie ma,
   bot pobiera ścieżkę audio i przepuszcza ją przez Scribe, tak jak dotąd
6. Odcinki oznaczone jako chronione DRM są odrzucane — bot nie obchodzi zabezpieczeń

**Wysyłka plików wideo wymaga skonfigurowanego MTProto.** Każda jakość wideo przekracza limit
50 MB Telegram Bot API: dla odcinka trwającego ~40 minut jest to około 103 MiB (320p),
192 MiB (480p), 336 MiB (720p) i 621 MiB (1080p). Bez `TELEGRAM_API_ID` i `TELEGRAM_API_HASH`
(oraz zainstalowanego `pyrogram`) bot pobierze plik, ale nie będzie miał czym go wysłać i
poprosi o uzupełnienie konfiguracji. Podział pliku na wolumeny `7z` (dostępny na zwykłej ścieżce
pobierania, wymaga binarki `7z` w PATH) nie jest jeszcze podpięty do ścieżki Spotify wideo.

### Utwory, albumy i playlisty Spotify

1. Dla playlist prywatnych lub współdzielonych administrator jednorazowo wykonuje
   `/spotify_login` i zatwierdza dostęp tylko do odczytu.
2. Wyślij link `open.spotify.com/track/...`, `album/...` albo `playlist/...`.
3. Dla albumu lub playlisty zaznacz wybrane pozycje albo użyj **Zaznacz wszystkie**.
4. Wybierz pojedynczą wysyłkę MP3/M4A lub **MP3/M4A → paczki 7z**.
5. Dla archiwum wybierz 50, 100 albo wszystkie utwory w jednej logicznej paczce. Paczka
   przekraczająca około 1 GB zostanie automatycznie podzielona na wolumeny `.7z.001`,
   `.7z.002` itd.; wszystkie wolumeny trzeba zapisać w jednym katalogu i otworzyć `.001`.
   Każde niezależne archiwum zaczyna własną numerację od `.001`, więc kilka plików kończących
   się na `.7z.001` jest prawidłowe, jeśli ich nazwy bazowe lub zakresy utworów są różne.

Muzyka jest wyszukiwana przede wszystkim w YT Music na podstawie tytułu, wykonawcy i czasu
trwania. Dopasowanie obsługuje tytuły Unicode (w tym cyrylicę), wielu wykonawców oraz zapasowe,
mniej restrykcyjne warianty zapytań. Jeśli któregoś utworu nie uda się dopasować lub pobrać,
bot wysyła pełny raport TXT zawierający wszystkie nieudane pozycje, etap i przyczynę. Bot nie
pobiera strumienia muzycznego Spotify i nie obchodzi DRM.

### Transkrypcja plików audio
1. Wyślij wiadomość głosową, plik audio lub dokument audio (np. notatkę głosową z WhatsApp)
2. Wybierz opcję: "Transkrypcja" lub "Transkrypcja + Podsumowanie"
3. Obsługiwane formaty: OGG, OPUS, MP3, M4A, WAV, FLAC, WebM, AAC, AMR, CAF
4. Limit rozmiaru: 20 MB (ograniczenie Telegram Bot API)

### Transkrypcja plików video
1. Wyślij plik video (jako natywne video lub dokument)
2. Bot automatycznie wyekstrahuje audio (ffmpeg)
3. Wybierz opcję: "Transkrypcja" lub "Transkrypcja + Podsumowanie"
4. Obsługiwane formaty: MP4, MOV, MKV, AVI, WebM
5. Limit rozmiaru: 20 MB (ograniczenie Telegram Bot API)

### Przycinanie audio
Bot wycina fragmenty audio bez utraty jakości (MP3 i M4A bez ponownego kodowania, FLAC bezstratnie), z dokładnością ~25 ms.

- **Pod wysłanym plikiem audio** jest przycisk **✂️ Przytnij** — działa przez 24 h od wysłania
  (plik czeka na serwerze; przy wolnym miejscu < 5 GB bot go nie zatrzymuje i przycisku nie ma).
- **Podcasty (Spotify, Castbox, TOK FM) i utwory Spotify:** **✂️ Pobierz i przytnij** pobiera całość
  bez wysyłania i od razu pyta o zakres.
- **Własny plik:** wyślij MP3 lub wiadomość głosową i wybierz **✂️ Przytnij**.
- **YouTube, Vimeo, Instagram, LinkedIn:** **✂️ Zakres czasowy** przed pobraniem ustawia jeden
  fragment. Wideo pobiera się od razu jako wycinek; audio bot pobiera w całości i sam wycina
  fragment, więc **✂️ Przytnij** pod wycinkiem tnie pełny oryginał.

Zapis zakresów:

| Wpis | Znaczenie |
|---|---|
| `1:30-4:45` | jeden fragment |
| `90-285`, `1:02:30-1:05:00` | sekundy albo H:MM:SS |
| `2:15-` | od 2:15 do końca |
| `-5:00` | od początku do 5:00 |
| `1:00-2:00, 5:30-7:00` | kilka fragmentów (maks. 10), każdy jako osobny plik |

Cięcie można przerwać komendą `/stop`. Po wysłaniu fragmentów przycisk **✂️ Tnij dalej**
pozwala wyciąć kolejne z tego samego źródła.

## Typy streszczeń

Bot oferuje 4 typy streszczeń AI (Claude Sonnet 5.6):
1. Krótkie podsumowanie
2. Szczegółowe podsumowanie
3. Punkty kluczowe
4. Lista zadań

## Struktura projektu

```
ytdown/
├── main.py                         # Entry point aplikacji
├── bot/                            # Główny pakiet aplikacji
│   ├── __init__.py                 # Publiczne API pakietu (moduły, nie funkcje)
│   ├── config.py                   # Bootstrap konfiguracji + aktywny cache autoryzacji runtime
│   ├── runtime.py                  # Kontener AppRuntime, config accessors i auth helpery
│   ├── session_store.py            # SessionStore — chat-scoped state w pamięci
│   ├── session_context.py          # Shared session bridge (auth state, flow fields)
│   ├── repositories.py             # Persystencja JSON (authorized_users, history)
│   ├── security.py                 # Fasada kompatybilności — deleguje do wyspecjalizowanych security_*
│   ├── security_limits.py          # Stałe limitów: rate limit, rozmiary plików, timeouty, playlist
│   ├── security_policy.py          # Walidacja URL, wykrywanie platform, estymacja rozmiaru
│   ├── security_throttling.py      # Rate limiting per użytkownik
│   ├── security_pin.py             # Blokowanie po nieudanych próbach PIN
│   ├── security_authorization.py   # Persystencja autoryzowanych użytkowników
│   ├── cleanup.py                  # Czyszczenie plików i monitoring dysku
│   ├── transcription.py            # Fasada kompatybilności — deleguje do wyspecjalizowanych transcription_*
│   ├── transcription_limits.py     # Stałe limitów, heurystyki tokenów, progi czasowe
│   ├── transcription_chunking.py   # Dzielenie MP3 na części (silence detection, split)
│   ├── transcription_providers.py  # Adaptery OpenRouter: Scribe v3 (transkrypcja) i Claude (podsumowania)
│   ├── transcript_corrections.py   # Poprawki transkrypcji: model podaje zamiany, kod je wstawia
│   ├── speakers.py                 # Dane o mówcach przy transkrypcji i ich nazywanie przez Claude Sonnet
│   ├── transcription_pipeline.py   # Orkiestracja pipeline'u transkrypcji MP3
│   ├── mcp/                         # MCP tools, jobs, private HTTP/stdio and SSH bridge
│   ├── download_budget.py           # Runtime download size and free-space checks
│   ├── downloader.py               # Fasada kompatybilności — deleguje do wyspecjalizowanych downloader_*
│   ├── downloader_core.py          # Standalone download (progress_hook, download_youtube_video) dla CLI
│   ├── downloader_validation.py    # Walidacja formatów, parsowanie czasu, sanityzacja nazw plików
│   ├── downloader_playlist.py      # Wykrywanie i pobieranie metadanych playlist YouTube
│   ├── downloader_metadata.py      # Pobieranie metadanych video (get_video_info)
│   ├── downloader_subtitles.py     # Napisy: wykrywanie, pobieranie i parsowanie VTT/SRT
│   ├── downloader_media.py         # Thumbnails, Instagram info, photo download, is_photo_entry
│   ├── spotify.py                  # Web API Spotify, metadane kolekcji i dopasowanie YT Music
│   ├── spotify_oauth.py            # OAuth playlist Spotify, callback, token i odświeżanie
│   ├── spotify_video.py            # Manifesty i pobieranie natywnego wideo Spotify
│   ├── mtproto.py                  # Upload dużych plików przez MTProto (Pyrogram)
│   ├── cli.py                      # Frontend CLI — korzysta z download_service (prepare/execute)
│   ├── telegram_commands.py        # Cienki wrapper kompatybilności — deleguje do handler layer
│   ├── telegram_callbacks.py       # Cienki wrapper kompatybilności — deleguje do handler layer
│   ├── handlers/                   # Wydzielone flow handlery (bez cross-importów do routerów)
│   │   ├── command_access.py       # Auth/admin/info: /start, PIN, /logout, /help, /status
│   │   ├── inbound_media.py        # Intake URL-i, routing platform, playlist entry
│   │   ├── inbound_audio.py        # Upload i przetwarzanie plików audio
│   │   ├── audio_delivery.py       # Wysyłka pojedynczego audio (Bot API/MTProto) z przyciskiem ✂️
│   │   ├── trim_callbacks.py       # Przepływ przycinania: prompt, zakresy, cięcie i wysyłka fragmentów
│   │   ├── inbound_video.py        # Upload i przetwarzanie plików video
│   │   ├── download_callbacks.py   # Core download flow i progress
│   │   ├── spotify_callbacks.py    # Pobieranie odcinków Spotify (transkrypcja, podsumowania)
│   │   ├── spotify_auth_commands.py # /spotify_login i /spotify_logout
│   │   ├── spotify_collection_callbacks.py # Wybór utworów i paczek 7z Spotify
│   │   ├── playlist_callbacks.py   # Playlist callback flows (browse, download items)
│   │   ├── media_extras_callbacks.py # Instagram photos/videos, format list, Spotify summary
│   │   ├── transcription_callbacks.py # Transkrypcja, napisy, podsumowania
│   │   ├── time_range_callbacks.py # Menu zakresów czasowych i presety
│   │   ├── callback_parsing.py     # Parsery callback payload (download, summary)
│   │   ├── time_range.py           # Wspólny parser zakresów czasowych
│   │   └── common_ui.py           # Centralny hub UI: klawiatury, Markdown, formatowanie
│   └── services/                   # Logika biznesowa niezależna od Telegrama
│       ├── auth_service.py         # PIN, login/logout, security state reset
│       ├── download_service.py     # Planowanie i wykonywanie pobrań
│       ├── archive_service.py      # Pakowanie, wysyłka i wznawianie wolumenów 7z
│       ├── audio_trim_service.py   # Cięcie fragmentów ffmpeg (MP3/M4A bez rekodowania, FLAC bezstratnie)
│       ├── trim_store.py           # Magazyn źródeł do przycinania (24 h, meta.json)
│       ├── playlist_service.py     # Obsługa playlist (budowanie, pobieranie itemów)
│       ├── spotify_service.py      # Audio Spotify/YouTube Music i kolekcje
│       ├── spotify_archive_service.py # Grupowe archiwa 50/100/całość dla Spotify
│       ├── spotify_video_service.py # Natywne audio/wideo i napisy Spotify
│       └── transcription_service.py # Artefakty transkrypcji i podsumowań
├── yt_dlp_plugins/                 # Wtyczki yt-dlp (extractor/tokfm.py: odcinki TOK FM)
├── deploy/                         # MCP systemd service
├── docs/mcp.md                     # MCP setup, tools and security options
├── docs/mcp-remote.md               # Remote deployment and client configuration
├── requirements-mcp.txt            # Optional MCP dependencies
├── setup_config.py                 # Narzędzie konfiguracyjne
├── tests/                          # Testy (~1190 testów)
│   ├── conftest.py                 # Współdzielone fixtures
│   ├── test_security.py            # Testy bezpieczeństwa
│   ├── test_security_unit.py       # Testy PIN, blokowania, security reset
│   ├── telegram_commands_support.py # Wspólne helpery testów komend/handlerów
│   ├── test_command_access_handlers.py # Testy auth, PIN, admin, /help, /status
│   ├── test_inbound_media_handlers.py  # Testy URL intake, audio upload, platformy
│   ├── test_video_upload_handlers.py   # Testy upload/przetwarzania video
│   ├── telegram_callbacks_support.py # Wspólne helpery testów callbacków
│   ├── test_callback_common.py     # Testy routera callbacków, rate limit, sesji
│   ├── test_callback_download_handlers.py # Testy pobierania, playlist, time range
│   ├── test_callback_transcription_handlers.py # Testy transkrypcji, napisów, Spotify
│   ├── test_time_ranges.py         # Testy parsera wielu i otwartych zakresów
│   ├── test_audio_trim_service.py  # Testy cięcia ffmpeg (wymaga ffmpeg)
│   ├── test_trim_store.py          # Testy magazynu źródeł i wygasania
│   ├── test_audio_delivery.py      # Testy wysyłki audio z ✂️
│   ├── test_trim_callbacks.py      # Testy przepływu przycinania
│   ├── test_telegram_integration.py # Testy integracyjne cross-module (PIN→URL, callback routing)
│   ├── test_auth_service.py        # Testy auth service (PIN, logout)
│   ├── test_runtime.py             # Testy runtime auth helperów
│   ├── test_session_store.py       # Testy SessionStore i session cleanup
│   ├── test_repositories.py        # Testy persystencji JSON
│   ├── test_spotify.py             # Testy Spotify podcastów
│   ├── test_spotify_oauth.py       # Testy OAuth, callbacku i odświeżania tokenu
│   ├── test_spotify_tracks.py      # Testy utworów, albumów, playlist i YT Music
│   ├── test_spotify_archive_service.py # Testy grupowania i archiwów Spotify
│   ├── test_tokfm_plugin.py        # Testy wtyczki TOK FM (sesja premium, linki, rozmiar)
│   ├── test_downloader.py          # Testy downloadera, walidacji czasu
│   ├── test_download_history.py    # Testy historii pobrań
│   ├── test_cli.py                 # Testy CLI
│   ├── test_download_service.py    # Testy planowania i wykonywania pobrań
│   ├── test_security_policy.py     # Testy walidacji URL i detekcji platform
│   ├── test_security_pin_module.py # Testy blokowania PIN
│   ├── test_security_throttling.py # Testy rate limitingu
│   ├── test_security_authorization.py # Testy manage_authorized_user + thread safety
│   ├── test_transcription_providers.py # Testy adapterów OpenRouter (retry, extraction)
│   ├── test_speakers.py            # Testy danych o mówcach i ich nazywania
│   ├── test_transcription_pipeline.py  # Testy orkiestracji pipeline transkrypcji
│   ├── test_transcription_chunking.py  # Testy split_mp3, find_silence_points, get_part_number
│   ├── test_downloader_media.py    # Testy is_photo_entry, download_photo, thumbnails, Instagram
│   ├── test_concurrency.py         # Testy współbieżności (SessionStore, rate limit, PIN)
│   └── ...                         # Pozostałe testy
├── api_key.md                      # Konfiguracja (ignorowany przez git)
├── cookies.txt                     # Cookies YouTube, TOK FM i innych platform (ignorowany przez git)
├── authorized_users.json           # Lista autoryzowanych użytkowników (ignorowany)
├── README.md                       # Ten plik
└── downloads/                      # Pobrane pliki (ignorowany)
    └── [chat_id]/                  # Pliki per użytkownik
```

## Bezpieczeństwo

- Pełny audyt bezpieczeństwa (15 poprawek: 1 krytyczna, 3 wysokie, 10 średnich, 1 niska)
- Klucze API w gitignore
- Cookies YouTube w gitignore (`cookies.txt`)
- Rate limiting (10 req/min)
- Separate media, workspace and transfer limits; see [large-file handling](#large-files-and-7z-archives)
- Tylko HTTPS (whitelist domen)
- Blokada po złym PIN
- Autoryzacja zapisywana w JSON

## Ograniczenia

- Max 20MB dla pojedynczej części transkrypcji (większe pliki są dzielone automatycznie)
- Max 20MB dla przesyłanych plików audio/video (limit Telegram Bot API dla pobierania plików przez bota)
- Telegram Bot API uploads use a 50 MiB application threshold; MTProto and multipart 7z handle larger downloads. Text messages remain limited to 4096 characters.
- Podsumowanie AI: do ~14h materiału audio (powyżej automatycznie pomijane)
- Telegram Scribe/subtitle transcription has no fixed duration cap; MCP processing accepts known durations up to two hours by default.
- Instagram, LinkedIn, TikTok mogą wymagać cookies.txt do pobierania
- TOK FM: odcinki premium wymagają ważnej sesji konta premium (`PHPSESSID` w cookies.txt); gdy wygaśnie po stronie TOK FM, trzeba ją wyeksportować ponownie
- Instagram zdjęcia/karuzele wymagają instaloader z ważną sesją w cookies.txt
- YouTube wymaga deno jako JS runtime — bez niego część filmów zwróci "This video is not available"

## Rozwiązywanie problemów

**Bot nie odpowiada:**
- Sprawdź czy token jest poprawny
- Sprawdź połączenie internetowe
- Sprawdź logi w konsoli

**"This video is not available" dla filmów YouTube:**
- Upewnij się, że deno jest zainstalowany i dostępny w PATH (`deno --version`)
- Zaktualizuj yt-dlp do najnowszej wersji (`pip install --upgrade yt-dlp`)
- YouTube wymaga JS runtime do rozwiązywania challenges — bez deno część filmów nie zadziała

**Błąd transkrypcji:**
- Sprawdź klucz `OPENROUTER_API_KEY` i saldo konta OpenRouter
- Sprawdź rozmiar pliku audio

**File too large:**

- For standard Telegram downloads, install `7z` on the server and choose **Wyślij jako 7z** when offered.
- MCP automatically splits outputs above 1000 MiB; retrieve every part before extracting.
- Above the 10 GiB media limit, choose a lower quality or audio only.
- Check free space for both the original and archive, plus the 2 GiB reserve.

**Brak miejsca na dysku:**
- Użyj `/cleanup` do usunięcia starych plików
- Sprawdź `/status` dla statystyk

## Wkład w projekt

1. Fork repozytorium
2. Stwórz branch (`git checkout -b feature/AmazingFeature`)
3. Commit zmiany (`git commit -m 'Add AmazingFeature'`)
4. Push do branch (`git push origin feature/AmazingFeature`)
5. Otwórz Pull Request

## Licencja

Ten projekt jest dostępny na licencji MIT.

## Podziękowania

- [yt-dlp](https://github.com/yt-dlp/yt-dlp) - pobieranie mediów z platform (YouTube, Vimeo, TikTok, Instagram, LinkedIn, X, Castbox; TOK FM przez własną wtyczkę)
- [instaloader](https://github.com/instaloader/instaloader) - pobieranie zdjęć i karuzel z Instagrama
- [python-telegram-bot](https://github.com/python-telegram-bot/python-telegram-bot) - API Telegram
- [OpenRouter](https://openrouter.ai/) - dostęp do wszystkich modeli AI jednym kluczem
- [ElevenLabs Scribe](https://elevenlabs.io/) - transkrypcja audio z rozróżnianiem mówców
- [Anthropic Claude](https://www.anthropic.com/) - podsumowania, rozpoznawanie rozmówców, poprawki i własne polecenia (Sonnet 5.6)

## Language Policy

- **Bot Interface**: Polish - all user interactions and messages
- **Development**: English - code, comments, documentation
