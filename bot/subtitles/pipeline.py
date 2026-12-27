"""One film from the network share to a Polish .srt next to it.

Runs in a worker thread. Every paid result is saved before it is used, so an
interrupted film continues where it stopped.
"""

from __future__ import annotations

import hashlib
import logging
import os
import re
import tempfile
import threading
import time
from concurrent.futures import ThreadPoolExecutor, as_completed
from dataclasses import asdict, dataclass
from pathlib import Path

from bot.subtitles import audio, sync
from bot.subtitles.cues import Cue, build_cues, join_fragments, looks_polish, parse_srt, render_srt
from bot.subtitles.errors import SubtitleCancelled, SubtitleError
from bot.subtitles.library import (
    Library, choose_target, describe, polish_sidecar, read_subtitles, source_sidecar,
)
from bot.subtitles.storage import FilmState, Ledger, read_json, write_json
from bot.subtitles.translate import People, Translator
from bot.transcription_providers import TimedWord, chat_completion, transcribe_audio

SPEECH_MODEL = "elevenlabs/scribe-v3"
SPEECH_PRICE = 0.20 / 3600  # USD per second of audio
# Estimated translation price per hour of film (low, high), shown before the start.
# Measured on 2026-12-27: $0.26-0.27 for a 21-minute sitcom episode, which is dense
# dialogue; feature films usually have fewer lines per hour.
TRANSLATION_PER_HOUR = (0.45, 0.85)
PARALLEL = 3
SUBTITLE_CHUNK = 120  # cues of a ready subtitle file translated as one unit

_LANGUAGE_TAGS = {
    "eng": "en", "deu": "de", "ger": "de", "fra": "fr", "fre": "fr", "spa": "es", "ita": "it",
    "pol": "pl", "ces": "cs", "cze": "cs", "swe": "sv", "dan": "da", "nor": "no", "jpn": "ja",
    "kor": "ko", "rus": "ru", "ukr": "uk", "por": "pt", "nld": "nl", "dut": "nl",
    "english": "en", "polish": "pl",
}


def language_tag(value: str | None) -> str:
    value = (value or "").strip().lower()
    value = _LANGUAGE_TAGS.get(value, value.split("-")[0])
    return value if re.fullmatch(r"[a-z]{2,3}", value) else "orig"


def estimate_cost(seconds: float, *, speech: bool) -> tuple[float, float]:
    base = seconds * SPEECH_PRICE if speech else 0.0
    low, high = (rate * seconds / 3600 for rate in TRANSLATION_PER_HOUR)
    return base + low, base + high


@dataclass(frozen=True)
class Progress:
    done: int
    total: int
    ready_until: float  # seconds of film covered from the beginning
    duration: float


@dataclass(frozen=True)
class Result:
    path: Path
    untranslated: int
    # "speech", "subtitles" (translated file), "polish" (embedded track),
    # "existing" (Polish file already fits) or "retimed" (corrected copy of it)
    source: str
    note: str = ""


def publish(target: Path, content: str) -> None:
    """Replace the subtitle file in one step, so a player never reads half of it."""

    temporary = target.with_name(f".{target.name}.part")
    try:
        with open(temporary, "w", encoding="utf-8-sig", newline="\r\n") as file_obj:
            file_obj.write(content)
        for attempt in range(5):
            try:
                os.replace(temporary, target)
                return
            except PermissionError:
                # SMB refuses to replace a file while a player holds it open.
                if attempt == 4:
                    raise
                time.sleep(1)
    except OSError as exc:
        temporary.unlink(missing_ok=True)
        raise SubtitleError(
            "Nie mogę zapisać napisów obok filmu. Sprawdź, czy dysk działa i konto ma prawo zapisu."
        ) from exc


class FilmJob:
    def __init__(self, library: Library, relative: str, *, storage_root: Path, ledger: Ledger,
                 api_key: str, stopped=lambda: False, on_progress=lambda progress: None,
                 transcribe=transcribe_audio, chat=chat_completion):
        self.library, self.relative = library, relative
        self.storage_root, self.ledger, self.api_key = storage_root, ledger, api_key
        self._external_stop, self.on_progress = stopped, on_progress
        self._failed = threading.Event()
        self.transcribe, self.chat = transcribe, chat

    def stopped(self) -> bool:
        return self._external_stop() or self._failed.is_set()

    def run(self) -> Result:
        self.film = self.library.film(self.relative)
        self.state = FilmState(self.storage_root, self.film, self.relative)
        output = self.state.load("output")
        if not self.api_key:
            raise SubtitleError("Brak klucza OpenRouter. Skontaktuj się z administratorem.")
        self.info = audio.probe(self.film)
        self.note = ""

        if output is None:
            existing = polish_sidecar(self.film)
            if existing and (result := self._check_polish(existing)):
                self.state.discard()
                return result
            ready = audio.pick_subtitles(self.info, {"pl", "pol"})
            if ready:
                cues = parse_srt(audio.extract_subtitles(self.film, ready, stopped=self.stopped))
                if cues:
                    target = choose_target(self.film)
                    publish(target, render_srt(cues))
                    return Result(target, 0, "polish")
            output = {"polish": choose_target(self.film).name}
            self.state.save("output", output)
        self.output = output
        self.target = self.film.with_name(output["polish"])
        self.translator = self._translator()

        source = self._ready_cues()
        if source:
            missing = self._run_units(
                [(index, None) for index in range(0, len(source), SUBTITLE_CHUNK)],
                lambda key, _: self._translate_ready(source, key),
                lambda key: source[min(key + SUBTITLE_CHUNK, len(source)) - 1].end,
            )
            kind = "subtitles"
        else:
            missing = self._from_speech()
            kind = "speech"
        self.state.discard()
        return Result(self.target, missing, kind, self.note)

    def _check_polish(self, existing: Path) -> Result | None:
        """Keep or correct a Polish file; None when it belongs to another cut."""

        cues = read_subtitles(existing)
        verdict = self._sync(cues)
        if verdict is None:
            return Result(existing, 0, "existing", "Za mało dialogów, by sprawdzić dopasowanie.")
        if not verdict.matches:
            self.note = f"Istniejące napisy {existing.name} nie pasują do filmu, więc powstały nowe."
            return None
        if not verdict.needs_change:
            return Result(existing, 0, "existing")
        target = choose_target(self.film)
        publish(target, render_srt(verdict.apply(cues)))
        return Result(target, 0, "retimed", f"Napisy {existing.name} były przesunięte.")

    def _sync(self, cues: list[Cue]) -> sync.Sync | None:
        track = audio.pick_audio(self.info)
        spans = sync.sample_spans(self.info.duration)
        with ThreadPoolExecutor(PARALLEL) as pool:
            heard = list(pool.map(
                lambda item: self._heard(f"sample_{item[0]}", item[1], track), enumerate(spans),
            ))
        verdict = sync.check(cues, [
            (start, end, [TimedWord(**word) for word in part["words"]])
            for (start, end), part in zip(spans, heard)
        ])
        logging.info("Subtitle fit for %s: %s", self.relative, verdict)
        return verdict

    def _translator(self) -> Translator:
        # Characters are shared by a whole series: episodes lie in "Season N" folders.
        folder = self.film.parent
        if re.match(r"(?:season|sezon|series|s)\s*\d+$", folder.name, re.IGNORECASE):
            folder = folder.parent
        # Files without an episode number are separate films, even in one folder.
        episode = re.search(r"S\d{1,2}[ ._-]?E\d{1,3}|\b\d{1,2}x\d{2}\b", self.film.stem, re.IGNORECASE)
        name = str(folder) if episode or folder != self.film.parent else self.relative
        path = self.storage_root / "people" / (hashlib.sha256(name.encode()).hexdigest()[:24] + ".json")
        people = People(read_json(path, []), lambda entries: write_json(path, entries))
        return Translator(api_key=self.api_key, ledger=self.ledger, people=people,
                          description=describe(self.film), chat=self.chat, stopped=self.stopped)

    def _ready_cues(self) -> list[Cue]:
        saved = self.state.load("source")
        if saved is None:
            cues = source_sidecar(self.film)
            if cues:
                verdict = self._sync(cues)
                if verdict is not None and not verdict.matches:
                    self.note = "Napisy obok filmu do niego nie pasują, więc użyłem dźwięku."
                    cues = []
                elif verdict is not None and verdict.needs_change:
                    cues = verdict.apply(cues)
            track = None if cues else audio.pick_subtitles(self.info, {"en", "eng"})
            if track:
                cues = parse_srt(audio.extract_subtitles(self.film, track, stopped=self.stopped))
            cues = join_fragments(cues)
            saved = [asdict(cue) for cue in cues] if len(cues) >= 10 else []
            self.state.save("source", saved)
        return [Cue(**item) for item in saved]

    def _translate_ready(self, source, key):
        # Neighbouring cues are left out here; batches inside a unit keep context.
        return self._translated(f"text_{key:06d}", source[key:key + SUBTITLE_CHUNK])

    def _translated(self, name: str, cues: list[Cue]) -> dict:
        saved = self.state.load(name)
        if saved is None:
            polish, missing = self.translator.translate(cues) if cues else ([], 0)
            saved = {"cues": [asdict(cue) for cue in polish], "missing": missing}
            self.state.save(name, saved)
        return saved

    def _from_speech(self) -> int:
        track = audio.pick_audio(self.info)
        boundaries = self.state.load("boundaries")
        if boundaries is None:
            with ThreadPoolExecutor(PARALLEL) as pool:
                boundaries = list(pool.map(
                    lambda point: audio.quiet_point(self.film, track, point, stopped=self.stopped),
                    audio.nominal_boundaries(self.info.duration),
                ))
            self.state.save("boundaries", boundaries)
        edges = [0.0, *boundaries, self.info.duration]
        parts = list(enumerate(zip(edges, edges[1:])))

        def work(key, span):
            heard = self._heard(f"speech_{key:03d}", span, track)
            cues = build_cues([TimedWord(**word) for word in heard["words"]])
            if heard["language"] == "pl" or looks_polish(cues):
                return {"cues": [asdict(cue) for cue in cues], "missing": 0}
            return self._translated(f"polish_{key:03d}", cues)

        missing = self._run_units(parts, work, lambda key: edges[key + 1])
        self._publish_original(len(parts))
        return missing

    def _heard(self, name: str, span: tuple[float, float], track: audio.Track) -> dict:
        saved = self.state.load(name)
        if saved is not None:
            return saved
        start, end = span
        self.state.directory.mkdir(parents=True, exist_ok=True, mode=0o700)
        with tempfile.TemporaryDirectory(dir=self.state.directory) as directory:
            path = Path(directory) / "speech.mp3"
            audio.extract_audio(self.film, track, start, end, path, stopped=self.stopped)
            if self.stopped():
                raise SubtitleCancelled
            cost = (end - start) * SPEECH_PRICE
            self.ledger.reserve(cost)
            part = None
            try:
                part = self.transcribe(str(path), self.api_key, model=SPEECH_MODEL, allow_empty=True)
            finally:
                self.ledger.settle(cost, cost if part is not None else 0.0)
        if part is None:
            raise SubtitleError(
                "Rozpoznawanie mowy chwilowo nie działa. "
                "Zleć film ponownie — dokończę bez płacenia od nowa."
            )
        if part.text and not part.words:
            raise SubtitleError("Model nie podał czasu słów, więc nie mogę zsynchronizować napisów.")
        saved = {
            "language": language_tag(part.language),
            "words": [
                {"start": word.start + start, "end": word.end + start,
                 "text": word.text, "speaker": word.speaker}
                for word in part.words
            ],
        }
        self.state.save(name, saved)
        return saved

    def _run_units(self, units, work, covered_until) -> int:
        """Run units in parallel and publish the finished beginning after each one."""

        results: dict = {}
        published = 0
        order = [key for key, _ in units]
        pool = ThreadPoolExecutor(PARALLEL)
        try:
            # The first unit goes alone: it finds the characters the others need.
            for group in (units[:1], units[1:]):
                futures = {pool.submit(work, key, value): key for key, value in group}
                for future in as_completed(futures):
                    results[futures[future]] = future.result()
                    ready = 0
                    while ready < len(order) and order[ready] in results:
                        ready += 1
                    if ready > published:
                        published = ready
                        cues = [Cue(**item) for key in order[:ready] for item in results[key]["cues"]]
                        if cues:
                            self._publish_polish(cues)
                    self.on_progress(Progress(
                        len(results), len(order),
                        covered_until(order[published - 1]) if published else 0.0,
                        self.info.duration,
                    ))
        except BaseException:
            self._failed.set()  # makes the other units stop at their next check
            raise
        finally:
            pool.shutdown(wait=True, cancel_futures=True)
        if not any(result["cues"] for result in results.values()):
            raise SubtitleError("Nie znalazłem w tym filmie żadnych dialogów.")
        return sum(result["missing"] for result in results.values())

    def _publish_polish(self, cues: list[Cue]) -> None:
        if not self.output.get("started"):
            # Someone may have added this file since the name was chosen.
            if self.target.exists():
                self.target = choose_target(self.film)
            self.output = {"polish": self.target.name, "started": True}
            self.state.save("output", self.output)
        publish(self.target, render_srt(cues))

    def _publish_original(self, count: int) -> None:
        heard = [self.state.load(f"speech_{index:03d}") for index in range(count)]
        languages = [item["language"] for item in heard if item["words"]]
        tag = max(set(languages), key=languages.count, default="orig")
        if tag == "pl":
            return
        cues = [cue for item in heard for cue in build_cues([TimedWord(**w) for w in item["words"]])]
        try:
            publish(choose_target(self.film, tag), render_srt(cues))
        except SubtitleError as exc:
            # The Polish file is what was asked for; the original is a bonus.
            logging.warning("Original subtitles were not saved: %s", exc)
