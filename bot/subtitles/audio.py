"""ffmpeg access to films: tracks, embedded subtitles and speech chunks.

Everything is read straight from the network share; only short audio chunks
are written locally.
"""

from __future__ import annotations

import json
import re
import subprocess
import tempfile
import time
from dataclasses import dataclass
from pathlib import Path

from bot.subtitles.errors import SubtitleCancelled, SubtitleError

FIRST_CHUNK = 180.0  # short, so the opening is ready to watch soon
CHUNK = 600.0
MIN_LAST_CHUNK = 120.0
SILENCE_WINDOW = 12.0
_TEXT_CODECS = frozenset({"subrip", "ass", "ssa", "mov_text", "webvtt", "text"})
_SILENCE = re.compile(r"silence_(start|end): (-?[\d.]+)")


@dataclass(frozen=True)
class Track:
    index: int
    language: str
    title: str
    default: bool
    forced: bool


@dataclass(frozen=True)
class FilmInfo:
    duration: float
    audio: tuple[Track, ...]
    subtitles: tuple[Track, ...]


def run(command: list[str], *, timeout: float, stopped=lambda: False) -> tuple[str, str]:
    """Run a tool and return (stdout, stderr); kill it once ``stopped()`` is true."""

    # Files, not pipes: a full pipe would block the tool while we only poll.
    with tempfile.TemporaryFile() as out, tempfile.TemporaryFile() as err:
        process = subprocess.Popen(command, stdin=subprocess.DEVNULL, stdout=out, stderr=err)
        deadline = time.monotonic() + timeout
        try:
            while process.poll() is None:
                if stopped():
                    raise SubtitleCancelled
                if time.monotonic() > deadline:
                    raise SubtitleError("Odczyt filmu z dysku trwał zbyt długo. Spróbuj ponownie.")
                time.sleep(0.05)
        finally:
            if process.poll() is None:
                process.kill()
                process.wait()
        out.seek(0)
        err.seek(0)
        stdout = out.read().decode("utf-8", errors="replace")
        stderr = err.read().decode("utf-8", errors="replace")
    if process.returncode != 0:
        raise SubtitleError("Nie udało się odczytać filmu. Plik może być uszkodzony.") from (
            RuntimeError(stderr[-500:])
        )
    return stdout, stderr


def probe(film: Path) -> FilmInfo:
    stdout, _ = run(
        ["ffprobe", "-v", "error", "-show_entries",
         "format=duration:stream=index,codec_type,codec_name:stream_tags=language,title"
         ":stream_disposition=default,forced,comment",
         "-of", "json", f"file:{film}"],
        timeout=60,
    )
    data = json.loads(stdout)
    audio, subtitles = [], []
    for stream in data.get("streams", []):
        tags = {key.lower(): str(value) for key, value in (stream.get("tags") or {}).items()}
        disposition = stream.get("disposition") or {}
        title = tags.get("title", "")
        track = Track(
            stream["index"], tags.get("language", "").lower(), title,
            bool(disposition.get("default")),
            bool(disposition.get("forced")) or "forced" in title.lower(),
        )
        if stream.get("codec_type") == "audio":
            if not disposition.get("comment") and "comment" not in title.lower():
                audio.append(track)
        elif stream.get("codec_type") == "subtitle" and stream.get("codec_name") in _TEXT_CODECS:
            subtitles.append(track)
    try:
        duration = float(data["format"]["duration"])
    except (KeyError, TypeError, ValueError):
        raise SubtitleError("Nie udało się ustalić długości filmu.") from None
    return FilmInfo(duration, tuple(audio), tuple(subtitles))


def pick_audio(info: FilmInfo) -> Track:
    """English first, then the default track; a Polish dub is the last resort."""

    if not info.audio:
        raise SubtitleError("Ten film nie ma ścieżki dźwiękowej.")
    return min(info.audio, key=lambda t: (
        t.language not in {"en", "eng"}, t.language in {"pl", "pol"}, not t.default, t.index,
    ))


def pick_subtitles(info: FilmInfo, languages: set[str]) -> Track | None:
    options = [t for t in info.subtitles if t.language in languages and not t.forced]
    # Tracks for the hard of hearing add sound descriptions; prefer plain dialogue.
    return min(options, key=lambda t: ("sdh" in t.title.lower(), t.index), default=None)


def extract_subtitles(film: Path, track: Track, *, stopped=lambda: False) -> str:
    # Reads the whole file because subtitle packets are spread across it.
    stdout, _ = run(
        ["ffmpeg", "-v", "error", "-i", f"file:{film}", "-map", f"0:{track.index}",
         "-f", "srt", "-"],
        timeout=3600, stopped=stopped,
    )
    return stdout


def nominal_boundaries(duration: float) -> list[float]:
    points, position = [], FIRST_CHUNK
    while duration - position >= MIN_LAST_CHUNK:
        points.append(position)
        position += CHUNK
    return points


def quiet_point(film: Path, track: Track, around: float, *, stopped=lambda: False) -> float:
    """Middle of the pause nearest to ``around``, or ``around`` if there is none."""

    start = max(0.0, around - SILENCE_WINDOW)
    _, stderr = run(
        ["ffmpeg", "-nostats", "-ss", f"{start:.3f}", "-i", f"file:{film}",
         "-map", f"0:{track.index}", "-t", f"{2 * SILENCE_WINDOW:.3f}",
         "-af", "silencedetect=noise=-35dB:d=0.35", "-f", "null", "-"],
        timeout=180, stopped=stopped,
    )
    middles, opened = [], None
    for kind, value in _SILENCE.findall(stderr):
        if kind == "start":
            opened = float(value)
        elif opened is not None:
            middles.append(start + (opened + float(value)) / 2)
            opened = None
    return min(middles, key=lambda point: abs(point - around), default=around)


def extract_audio(
    film: Path, track: Track, start: float, end: float, target: Path, *, stopped=lambda: False,
) -> None:
    run(
        ["ffmpeg", "-y", "-v", "error", "-ss", f"{start:.3f}", "-i", f"file:{film}",
         "-map", f"0:{track.index}", "-t", f"{end - start:.3f}",
         # first_pts=0 pads a late audio track, so times stay aligned with the picture.
         "-af", "aresample=async=1:first_pts=0", "-ac", "1", "-ar", "16000",
         "-c:a", "libmp3lame", "-b:a", "64k", str(target)],
        timeout=900, stopped=stopped,
    )
