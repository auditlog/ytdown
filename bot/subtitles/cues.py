"""Subtitle cues: building them from timed words, SRT parsing and rendering.

bot/media/timeline.py also reads captions, but it groups up to 20 seconds of
speech and collapses rolling YouTube captions; both would damage film dialogue.
"""

from __future__ import annotations

import html
import re
import textwrap
from dataclasses import dataclass, replace

MAX_LINE = 42
MAX_CHARS = 2 * MAX_LINE
MAX_DURATION = 7.0
MIN_DURATION = 1.0
READING_SPEED = 17.0  # characters per second
MIN_GAP = 0.08
PAUSE = 0.8

_SENTENCE_END = re.compile(r"[.!?…][\"'”»)]*$")
_CLAUSE_END = re.compile(r"[,;:–—][\"'”»)]*$")
_STAMP = r"(?:\d{1,3}:)?\d{1,2}:\d{2}[.,]\d{1,3}"
_CUE = re.compile(rf"(?m)^[ \t]*({_STAMP})[ \t]*-->[ \t]*({_STAMP})[^\n]*(?:\n|\Z)")
_MARKUP = re.compile(r"<[^>]*>|\{\\[^}]*\}")
_SOUND_ONLY = re.compile(r"^(?:[-–\s]*[\[(][^\])]*[\])][-–\s]*|[♪♫#\s]+)+$")


@dataclass(frozen=True)
class Cue:
    start: float
    end: float
    text: str
    speaker: int | str | None = None  # numbered separately in every audio chunk


def _join(words) -> str:
    return re.sub(r"\s+([,.;:!?…])", r"\1", " ".join(word.text for word in words))


def _split_at(words) -> int:
    """Index after which an overlong group reads best when split."""

    for pattern in (_SENTENCE_END, _CLAUSE_END):
        for index in range(len(words) - 1, len(words) // 3, -1):
            if pattern.search(words[index - 1].text):
                return index
    return len(words)


def build_cues(words) -> list[Cue]:
    """Group timed words into readable cues.

    Cues end at a speaker change, a pause or a sentence end, and never exceed
    two lines or MAX_DURATION.
    """

    groups: list[list] = []
    pending: list = []
    for word in words:
        if pending:
            last = pending[-1]
            if (
                word.speaker != last.speaker
                or word.start - last.end > PAUSE
                or _SENTENCE_END.search(last.text)
            ):
                groups.append(pending)
                pending = []
        while pending and (
            len(_join([*pending, word])) > MAX_CHARS
            or word.end - pending[0].start > MAX_DURATION
        ):
            cut = _split_at(pending)
            groups.append(pending[:cut])
            pending = pending[cut:]
        pending.append(word)
    if pending:
        groups.append(pending)

    merged: list[list] = []
    for group in groups:
        previous = merged[-1] if merged else None
        # "Yes." "I do." flash by one at a time; keep them on one line.
        if (
            previous
            and previous[-1].speaker == group[0].speaker
            and group[0].start - previous[-1].end < 0.5
            and len(_join([*previous, *group])) <= MAX_LINE
            and group[-1].end - previous[0].start <= MAX_DURATION
        ):
            previous.extend(group)
        else:
            merged.append(list(group))
    return [Cue(group[0].start, group[-1].end, _join(group), group[0].speaker) for group in merged]


def join_fragments(cues: list[Cue]) -> list[Cue]:
    """Join pieces of one sentence that a subtitle file shows one after another.

    Broadcast captions are often cut every second or two; whole sentences read
    better in Polish, whose word order differs.
    """

    result: list[Cue] = []
    for cue in cues:
        last = result[-1] if result else None
        if (
            last
            and not _SENTENCE_END.search(last.text)
            and not cue.text.startswith(("-", "–"))
            and not last.text.startswith(("-", "–"))
            and cue.start - last.end < 0.3
            and len(last.text) + 1 + len(cue.text) <= MAX_CHARS
            and cue.end - last.start <= MAX_DURATION
        ):
            result[-1] = Cue(last.start, cue.end, f"{last.text} {cue.text}")
        else:
            result.append(cue)
    return result


def fit_timing(cues: list[Cue]) -> list[Cue]:
    """Keep each cue on screen long enough to read without covering the next."""

    result = []
    for index, cue in enumerate(cues):
        wanted = max(MIN_DURATION, len(cue.text) / READING_SPEED)
        end = max(cue.end, cue.start + min(wanted, MAX_DURATION))
        if index + 1 < len(cues):
            following = cues[index + 1].start
            if following > cue.start:
                end = min(end, max(following - MIN_GAP, cue.start + 0.05))
        result.append(replace(cue, end=end))
    return result


def wrap(text: str) -> str:
    """Break text into balanced lines of at most MAX_LINE characters."""

    text = " ".join(text.split())
    if len(text) <= MAX_LINE:
        return text
    options = [
        (abs(2 * match.start() - len(text)), match.start())
        for match in re.finditer(" ", text)
        if match.start() <= MAX_LINE and len(text) - match.start() - 1 <= MAX_LINE
    ]
    if options:
        position = min(options)[1]
        return text[:position] + "\n" + text[position + 1:]
    return "\n".join(textwrap.wrap(text, MAX_LINE, break_long_words=False))


def _stamp(value: float) -> str:
    milliseconds = max(0, round(value * 1000))
    seconds, ms = divmod(milliseconds, 1000)
    minutes, seconds = divmod(seconds, 60)
    hours, minutes = divmod(minutes, 60)
    return f"{hours:02d}:{minutes:02d}:{seconds:02d},{ms:03d}"


def render_srt(cues: list[Cue]) -> str:
    return "\n".join(
        f"{number}\n{_stamp(cue.start)} --> {_stamp(cue.end)}\n{wrap(cue.text)}\n"
        for number, cue in enumerate(fit_timing(cues), start=1)
    )


def _seconds(stamp: str) -> float:
    result = 0.0
    for part in stamp.replace(",", ".").split(":"):
        result = result * 60 + float(part)
    return result


def parse_srt(content: str) -> list[Cue]:
    """Read SRT/VTT cues, dropping markup and cues that only describe sounds."""

    content = content.replace("\r\n", "\n").replace("\r", "\n")
    matches = list(_CUE.finditer(content))
    result = []
    for index, match in enumerate(matches):
        stop = matches[index + 1].start() if index + 1 < len(matches) else len(content)
        body = content[match.end():stop]
        if index + 1 < len(matches):
            # The next cue's number sits on the line above its times.
            body = re.sub(r"\n[ \t]*\d+[ \t]*\n?\Z", "\n", "\n" + body)
        text = " ".join(html.unescape(_MARKUP.sub("", body)).split())
        start, end = _seconds(match[1]), _seconds(match[2])
        if text and end > start and not _SOUND_ONLY.match(text):
            result.append(Cue(start, end, text))
    return sorted(result, key=lambda cue: cue.start)


_POLISH_WORDS = re.compile(r"\b(?:się|nie|jest|że|co|tak|dla|jak|mnie|czy|już)\b", re.IGNORECASE)
_WORD = re.compile(r"\w+")


def looks_polish(cues: list[Cue]) -> bool:
    text = " ".join(cue.text for cue in cues[:400])
    total = len(_WORD.findall(text))
    return total > 0 and len(_POLISH_WORDS.findall(text)) / total > 0.04
