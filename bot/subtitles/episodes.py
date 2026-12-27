"""Episode numbers: found in file names and typed by a user as "1-5, 8, 12"."""

from __future__ import annotations

import re
from dataclasses import dataclass
from pathlib import Path

_TAG = re.compile(
    r"(?<![a-z])S(?P<season>\d{1,2})[ ._-]?E(?P<first>\d{1,3})(?P<more>(?:-?E\d{1,3})*)"
    r"|\b(?P<season_x>\d{1,2})x(?P<first_x>\d{2,3})\b", re.IGNORECASE)
_ITEM = re.compile(r"e?(\d{1,3})(?:-e?(\d{1,3}))?", re.IGNORECASE)
_SEASON = re.compile(
    r"^(?P<title>.*?)(?<![^\W_])(?:s|sezon|season)\s*(?P<season>\d{1,2})"
    # "s04e12" alone stays an ordinary search; "s04e1-5" is a list.
    r"(?:\s*:\s*|\s+|(?=e\d+\s*[-–,]))(?P<numbers>.+)$", re.IGNORECASE)


@dataclass(frozen=True)
class Episode:
    show: str
    season: int
    numbers: frozenset[int]  # more than one for a double episode in one file


def episode_of(film: str | Path) -> Episode | None:
    stem = Path(film).stem
    match = _TAG.search(stem)
    if not match:
        return None
    first = int(match["first"] or match["first_x"])
    last = max([first, *map(int, re.findall(r"\d+", match["more"] or ""))])
    show = " ".join(re.findall(r"\w+", stem[:match.start()].casefold()))
    return Episode(show, int(match["season"] or match["season_x"]),
                   frozenset(range(first, last + 1)))


def parse_numbers(text: str) -> set[int] | None:
    """Read "1-5, 8 i 12"; None when anything else is in the text."""

    text = re.sub(r"\s*[-–—]\s*", "-", text.strip())
    items = [item for item in re.split(r"[\s,;]+|\bi\b", text) if item]
    numbers: set[int] = set()
    for item in items:
        match = _ITEM.fullmatch(item)
        if not match:
            return None
        first, last = int(match[1]), int(match[2] or match[1])
        numbers.update(range(min(first, last), max(first, last) + 1))
    return numbers or None


def parse_season(text: str) -> tuple[str, int, set[int]] | None:
    """Split "title s04 1-5, 8" into title, season and episodes; None if it is not that."""

    match = _SEASON.match(text.strip())
    numbers = parse_numbers(match["numbers"]) if match else None
    return (match["title"].strip(), int(match["season"]), numbers) if numbers else None


def compact(numbers) -> str:
    """{1, 2, 3, 8} as "1–3, 8"."""

    runs: list[list[int]] = []
    for number in sorted(numbers):
        if runs and number == runs[-1][1] + 1:
            runs[-1][1] = number
        else:
            runs.append([number, number])
    return ", ".join(str(a) if a == b else f"{a}–{b}" for a, b in runs)
