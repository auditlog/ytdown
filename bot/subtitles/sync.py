"""Check whether an existing subtitle file fits the film's speech.

Compares when people speak with when cues are shown, not what is said, so it
works for subtitles in any language. Samples from the beginning, middle and end
also reveal a file made for another frame rate, which drifts with time.
"""

from __future__ import annotations

from dataclasses import dataclass, replace

from bot.subtitles.cues import Cue

STEP = 0.1  # seconds per bit of the activity masks
MAX_SHIFT = 90.0
SAMPLE = 200.0
# Measured on a 22-minute episode: its own subtitles scored 0.51 with shifts
# within 0.2 s, those of seven other episodes at most 0.31 with shifts tens of
# seconds apart. Agreement of the shifts is the stronger sign of the two.
MIN_SCORE = 0.35
MIN_SCORE_TWO_SAMPLES = 0.45
MAX_SPREAD = 0.6
GOOD_ENOUGH = 0.6  # seconds; subtitles often lead the speech by about half a second
_FILM, _PAL, _CINEMA = 24000 / 1001, 25.0, 24.0
RATIOS = (1.0, _PAL / _FILM, _FILM / _PAL, _PAL / _CINEMA, _CINEMA / _PAL,
          _CINEMA / _FILM, _FILM / _CINEMA)


@dataclass(frozen=True)
class Sync:
    matches: bool
    shift: float = 0.0
    ratio: float = 1.0
    score: float = 0.0

    @property
    def needs_change(self) -> bool:
        return self.ratio != 1.0 or abs(self.shift) > GOOD_ENOUGH

    def apply(self, cues: list[Cue]) -> list[Cue]:
        moved = [replace(cue, start=cue.start * self.ratio + self.shift,
                         end=cue.end * self.ratio + self.shift) for cue in cues]
        return [replace(cue, start=max(0.0, cue.start)) for cue in moved if cue.end > 0.1]


def sample_spans(duration: float) -> list[tuple[float, float]]:
    if duration <= 3 * SAMPLE:
        return [(duration * part / 3, duration * (part + 1) / 3) for part in range(3)]
    return [(centre * duration - SAMPLE / 2, centre * duration + SAMPLE / 2)
            for centre in (max(0.15, SAMPLE / 2 / duration), 0.5,
                           min(0.85, 1 - SAMPLE / 2 / duration))]


def _mask(intervals, start: float, end: float) -> int:
    mask = 0
    for begin, finish in intervals:
        low = max(0, round((max(begin, start) - start) / STEP))
        high = round((min(finish, end) - start) / STEP)
        if high > low:
            mask |= ((1 << (high - low)) - 1) << low
    return mask


def _best_shift(speech: int, cues, start: float, end: float) -> tuple[float, float]:
    """Return (score, shift) with the highest phi correlation."""

    bits = round((end - start) / STEP)
    reach = round(MAX_SHIFT / STEP)
    window = (1 << bits) - 1
    shown_wide = _mask(cues, start - MAX_SHIFT, end + MAX_SHIFT)
    spoken = speech.bit_count()
    best = (0.0, 0.0)
    for step in range(-reach, reach + 1):
        shown_mask = (shown_wide >> (reach - step)) & window
        shown = shown_mask.bit_count()
        spread = spoken * (bits - spoken) * shown * (bits - shown)
        if not spread:
            continue
        both = (speech & shown_mask).bit_count()
        score = (both * bits - spoken * shown) / spread ** 0.5
        # Prefer the smaller move when two fit equally well.
        if (score, -abs(step)) > (best[0], -abs(best[1] / STEP)):
            best = (score, step * STEP)
    return best


def check(cues: list[Cue], samples) -> Sync | None:
    """Compare cues with samples of [(start, end, words)].

    Returns None when the samples hold too little speech to judge.
    """

    masks = []
    for start, end, words in samples:
        # Cues bridge short pauses between words, so the speech mask does too.
        intervals: list[list[float]] = []
        for word in words:
            if intervals and word.start - intervals[-1][1] < 0.6:
                intervals[-1][1] = max(intervals[-1][1], word.end)
            else:
                intervals.append([word.start, word.end])
        mask = _mask(intervals, start, end)
        share = mask.bit_count() / max(1, round((end - start) / STEP))
        if 0.05 < share < 0.97:
            masks.append((start, end, mask))
    if len(masks) < 2:
        return None

    needed = MIN_SCORE if len(masks) > 2 else MIN_SCORE_TWO_SAMPLES
    best = Sync(False)
    for ratio in RATIOS:
        scaled = [(cue.start * ratio, cue.end * ratio) for cue in cues]
        found = [_best_shift(mask, scaled, start, end) for start, end, mask in masks]
        shifts = sorted(shift for _, shift in found)
        score = sum(value for value, _ in found) / len(found)
        if shifts[-1] - shifts[0] > MAX_SPREAD:
            continue
        # A tiny gain is no reason to assume another frame rate.
        if score > best.score + (0.0 if not best.score else 0.03):
            best = Sync(score >= needed, shifts[len(shifts) // 2], ratio, score)
    return best
