"""Film subtitles: cues, sync check, library, budget, translation and pipeline."""

import json
import random
import shutil
import subprocess
import threading
from types import SimpleNamespace

import pytest

from bot.subtitles import audio, library, pipeline, storage, sync, translate
from bot.subtitles.cues import (
    MAX_CHARS, MAX_LINE, Cue, build_cues, fit_timing, join_fragments, looks_polish, parse_srt, render_srt, wrap,
)
from bot.subtitles.errors import BudgetExceeded, SubtitleCancelled, SubtitleError
from bot.subtitles.library import Library
from bot.subtitles.storage import FilmQueue, Ledger, QueuedFilm
from bot.transcription_providers import ChatReply, TimedWord, TranscribedPart, transcribe_audio


def words(text, start=0.0, step=0.3, speaker=0):
    return [TimedWord(start + i * step, start + i * step + step * 0.9, w, speaker)
            for i, w in enumerate(text.split())]


# --- cues -----------------------------------------------------------------

def test_cues_split_on_speaker_pause_and_sentence():
    cues = build_cues([
        *words("Where are you going tonight my old friend?", 0, speaker=0),
        *words("Home.", 2.5, speaker=1),
        *words("After the pause.", 10, speaker=1),
    ])
    assert [c.text for c in cues] == [
        "Where are you going tonight my old friend?", "Home.", "After the pause.",
    ]


def test_long_speech_stays_within_screen_limits_and_keeps_every_word():
    text = " ".join(f"word{i}" + ("," if i % 9 == 0 else "") for i in range(200))
    cues = build_cues(words(text))
    assert all(len(c.text) <= MAX_CHARS and c.end - c.start <= 7.01 for c in cues)
    assert " ".join(c.text for c in cues) == text


def test_short_replies_of_one_speaker_share_a_cue():
    assert len(build_cues(words("Yes. I do."))) == 1


def test_fragments_of_a_sentence_are_joined_but_dialogue_is_not():
    joined = join_fragments([
        Cue(0, 1, "We welcome"), Cue(1.1, 2, "a new couple"), Cue(2.1, 3, "to our family."),
        Cue(3.1, 4, "Hello"), Cue(6, 7, "there"), Cue(7.1, 8, "- Yes?"), Cue(8.1, 9, "- No"),
    ])
    assert [c.text for c in joined] == [
        "We welcome a new couple to our family.", "Hello", "there", "- Yes?", "- No"]


def test_timing_extends_for_reading_but_never_overlaps():
    fitted = fit_timing([Cue(0, 0.2, "x" * 60), Cue(2, 2.1, "ok"), Cue(50, 50.1, "y" * 60)])
    assert fitted[0].end == pytest.approx(1.92)
    assert fitted[2].end == pytest.approx(50 + 60 / 17)


def test_wrap_balances_two_lines():
    lines = wrap("To jest całkiem długa kwestia, która musi się zmieścić w dwóch liniach.").split("\n")
    assert len(lines) == 2 and max(map(len, lines)) <= MAX_LINE


def test_srt_round_trip_and_cleanup():
    content = render_srt([Cue(1, 3, "Zażółć gęślą jaźń."), Cue(3600.5, 3602, "Koniec")])
    assert "01:00:00,500 --> 01:00:02,000" in content
    assert [c.text for c in parse_srt(content)] == ["Zażółć gęślą jaźń.", "Koniec"]
    noisy = ("1\r\n00:00:01,000 --> 00:00:02,000\r\n<i>Hi</i>\r\n{\\an8}there\r\n\r\n"
             "2\r\n00:00:03,000 --> 00:00:04,000\r\n[MUSIC]\r\n\r\n"
             "3\r\n00:00:05,000 --> 00:00:06,000\r\n42\r\n")
    assert [c.text for c in parse_srt(noisy)] == ["Hi there", "42"]


def test_polish_detection():
    assert looks_polish([Cue(0, 1, "Nie wiem, czy to jest tak, jak mówisz.")])
    assert not looks_polish([Cue(0, 1, "I do not know if it is the way you say, to me.")])


# --- sync -----------------------------------------------------------------

def dialogue(seed, duration=1400):
    rng, at, result = random.Random(seed), 2.0, []
    while at < duration:
        length = rng.uniform(0.8, 5)
        result.append((at, at + length))
        at += length + rng.choice([0.1, 0.3, 1.5, 3, 9])
    return result


def samples(lines, duration=1400):
    result = []
    for start, end in sync.sample_spans(duration):
        spoken = []
        for a, b in lines:
            at = a
            while at < b:
                if start <= at and at + 0.3 <= end:
                    spoken.append(TimedWord(at, min(b, at + 0.3), "w"))
                at += 0.35
        result.append((start, end, spoken))
    return result


def cues_from(lines, shift=0.0, ratio=1.0, seed=5):
    rng = random.Random(seed)
    return [Cue(max(0, (a - shift) / ratio - rng.uniform(0, .2)),
                (b - shift) / ratio + rng.uniform(0, .6), "x")
            for a, b in lines if (b - shift) > 0.5]


@pytest.mark.parametrize("seed", range(5))
def test_sync_accepts_matching_file(seed):
    lines = dialogue(seed)
    verdict = sync.check(cues_from(lines), samples(lines))
    assert verdict.matches and not verdict.needs_change


@pytest.mark.parametrize("shift,ratio", [(12.3, 1.0), (-40.0, 1.0), (0.0, 25 / (24000 / 1001)),
                                          (3.0, (24000 / 1001) / 25)])
def test_sync_finds_shift_and_frame_rate(shift, ratio):
    lines = dialogue(3)
    cues = cues_from(lines, shift, ratio)
    verdict = sync.check(cues, samples(lines))
    assert verdict.matches and verdict.needs_change
    fixed = verdict.apply(cues)
    assert min(abs(fixed[-5].start - a) for a, _ in lines) < 0.6


@pytest.mark.parametrize("seed", range(12))
def test_sync_rejects_subtitles_of_another_episode(seed):
    verdict = sync.check(cues_from(dialogue(seed + 100)), samples(dialogue(seed)))
    assert not verdict.matches


def test_sync_needs_enough_speech():
    assert sync.check([Cue(0, 1, "x")], [(0, 200, []), (400, 600, []), (800, 1000, [])]) is None


# --- library --------------------------------------------------------------

@pytest.fixture
def films(tmp_path):
    root = tmp_path / "2026 series"
    season = root / "Season 1"
    season.mkdir(parents=True)
    for name in ("Ep 10.mkv", "Ep 2.mkv", "notes.txt", ".hidden.mkv"):
        (season / name).write_bytes(b"x")
    (root / "@eaDir").mkdir()
    (tmp_path / "private.mkv").write_bytes(b"x")
    return Library(root, "2026 series")


def test_library_lists_naturally_and_hides_system_entries(films):
    assert films.list().folders == ["Season 1"]
    assert films.list("Season 1").films == ["Season 1/Ep 2.mkv", "Season 1/Ep 10.mkv"]
    assert films.search("season EP 10") == ["Season 1/Ep 10.mkv"]


def test_library_never_leaves_its_root(films):
    (films.root / "link.mkv").symlink_to(films.root.parent / "private.mkv")
    for path in ("../private.mkv", "link.mkv", str(films.root.parent / "private.mkv")):
        with pytest.raises(SubtitleError):
            films.film(path)
    assert films.parse_path(r"..\private.mkv") is None
    assert "link.mkv" not in films.films_below("")


@pytest.mark.parametrize("text,expected", [
    (r"\\server\folder\share\2026 series\Season 1\Ep 2.mkv", "Season 1/Ep 2.mkv"),
    (r"share\2026 series\Season 1", "Season 1"),
    ("share\\2026 series\\", "."),
    ("share\\inne\\", None),
])
def test_pasted_windows_paths(films, text, expected):
    assert films.parse_path(text) == expected


def test_existing_subtitles_are_never_chosen_as_target(films):
    film = films.film("Season 1/Ep 2.mkv")
    assert library.choose_target(film).name == "Ep 2.srt"
    film.with_name("Ep 2.srt").write_text("x")
    assert library.choose_target(film).name == "Ep 2.pl.srt"
    film.with_name("Ep 2.pl.srt").write_text("x")
    with pytest.raises(SubtitleError):
        library.choose_target(film)


# --- budget and queue -----------------------------------------------------

def test_ledger_counts_reservations_and_blocks(tmp_path):
    ledger = Ledger(tmp_path / "ledger.json", 1.0)
    ledger.reserve(0.7)
    with pytest.raises(BudgetExceeded):
        ledger.reserve(0.4)
    ledger.settle(0.7, 0.85)
    assert Ledger(tmp_path / "ledger.json", 1.0).spent() == 0.85
    assert ledger.claim_warning() and not ledger.claim_warning()


def test_damaged_ledger_blocks_spending(tmp_path):
    (tmp_path / "ledger.json").write_text("{broken")
    with pytest.raises(BudgetExceeded):
        Ledger(tmp_path / "ledger.json", 50).reserve(0.01)


def test_queue_survives_restart_and_skips_duplicates(tmp_path):
    queue = FilmQueue(tmp_path / "queue.json")
    assert queue.add([QueuedFilm(1, 1, "a"), QueuedFilm(1, 1, "b"), QueuedFilm(2, 2, "c")]) == 3
    assert queue.add([QueuedFilm(1, 1, "a")]) == 0
    again = FilmQueue(tmp_path / "queue.json")
    assert again.clear_waiting(1, running="a") == 1
    assert [item.film for item in again.snapshot()] == ["a", "c"]


# --- translation ----------------------------------------------------------

def fake_chat(drop=(), calls=None):
    def chat(api_key, *, messages, **kwargs):
        body = json.loads(messages[1]["content"])
        if calls is not None:
            calls.append(body)
        lines = [f"{c['id']}|PL {c['text']}" for c in body["captions"] if c["id"] not in drop]
        lines += ["99999|obce", "bez numeru", "===", "Sam|female|ty", "zła linia"]
        return ChatReply("\n".join(lines), "stop", 0.01)
    return chat


def make_translator(tmp_path, chat, **kwargs):
    return translate.Translator(api_key="k", ledger=Ledger(tmp_path / "l.json", 50),
                                people=translate.People(), description="Film", chat=chat, **kwargs)


def test_translation_keeps_times_and_shares_people(tmp_path):
    calls = []
    translator = make_translator(tmp_path, fake_chat(calls=calls))
    cues = [Cue(i, i + 1, f"line {i}") for i in range(70)]
    polish, missing = translator.translate(cues)
    assert missing == 0
    assert [(c.start, c.end, c.text) for c in polish] == [(c.start, c.end, "PL " + c.text) for c in cues]
    assert calls[1]["people"][0]["name"] == "Sam" and calls[1]["before"][-1] == "line 59"
    assert translator.ledger.spent() == pytest.approx(0.02)


def test_translation_retries_then_reports_missing_lines(tmp_path):
    calls = []
    polish, missing = make_translator(tmp_path, fake_chat({3}, calls)).translate(
        [Cue(i, i + 1, f"line {i}") for i in range(10)])
    assert missing == 1 and polish[3].text == "line 3" and len(calls) == 3


# --- pipeline -------------------------------------------------------------

SPEECH = "Hello there my friend. How are you doing today? I am fine, thank you very much."


@pytest.fixture
def job(films, tmp_path, monkeypatch):
    track = audio.Track(1, "eng", "", True, False)
    monkeypatch.setattr(audio, "probe", lambda film: audio.FilmInfo(2000.0, (track,), ()))
    monkeypatch.setattr(audio, "quiet_point", lambda film, track, point, **kw: point)
    monkeypatch.setattr(audio, "extract_audio", lambda film, track, start, end, target, **kw:
                        target.write_text(str(start)))
    paid = []

    def make(**kwargs):
        def transcribe(path, key, *, model, allow_empty):
            assert model == "elevenlabs/scribe-v3" and allow_empty
            paid.append(float(open(path).read()))
            return TranscribedPart(SPEECH, (), tuple(words(SPEECH, 1.0)), "eng")
        options = {"storage_root": tmp_path / "state", "ledger": Ledger(tmp_path / "ledger.json", 50),
                   "api_key": "k", "transcribe": transcribe, "chat": fake_chat(), **kwargs}
        return pipeline.FilmJob(films, "Season 1/Ep 2.mkv", **options)
    make.paid = paid
    make.film = films.root / "Season 1" / "Ep 2.mkv"
    return make


def test_film_gets_polish_and_original_files(job):
    progress = []
    result = job(on_progress=progress.append).run()
    assert result.path.name == "Ep 2.srt" and result.source == "speech"
    data = result.path.read_bytes()
    assert data.startswith(b"\xef\xbb\xbf") and b"\r\n" in data
    cues = parse_srt(data.decode("utf-8-sig"))
    assert cues[0].text.startswith("PL Hello") and cues[0].start == pytest.approx(1.0)
    assert any(c.start == pytest.approx(181.0) for c in cues)  # second chunk is offset
    assert len(parse_srt(job.film.with_name("Ep 2.en.srt").read_text("utf-8-sig"))) == len(cues)
    assert progress[0].ready_until == 180 and progress[-1].ready_until == 2000
    assert sorted(job.paid) == [0, 180, 780, 1380]


def test_interrupted_film_resumes_without_paying_again(job):
    stop = threading.Event()
    with pytest.raises(SubtitleCancelled):
        job(stopped=stop.is_set, on_progress=lambda p: stop.set()).run()
    assert job.film.with_name("Ep 2.srt").exists()
    first = len(job.paid)
    result = job().run()
    assert result.path.name == "Ep 2.srt"
    assert job.paid.count(0) == 1 and len(job.paid) == len(set(job.paid)) >= first


def test_file_added_meanwhile_is_not_overwritten(job):
    own = job.film.with_name("Ep 2.srt")
    base = fake_chat()

    def chat(*args, **kwargs):
        if not own.exists():
            own.write_text("mine")
        return base(*args, **kwargs)
    assert job(chat=chat).run().path.name == "Ep 2.pl.srt"
    assert own.read_text() == "mine"


def test_budget_stops_before_paying(job, tmp_path):
    with pytest.raises(BudgetExceeded):
        job(ledger=Ledger(tmp_path / "small.json", 0.001)).run()
    assert job.paid == []


@pytest.mark.parametrize("verdict,source,name", [
    (sync.Sync(True, 0.1, 1.0, 0.8), "existing", "Ep 2.srt"),
    (sync.Sync(True, 5.0, 1.0, 0.8), "retimed", "Ep 2.pl.srt"),
    (sync.Sync(False), "speech", "Ep 2.pl.srt"),
])
def test_polish_file_is_checked_against_the_film(job, monkeypatch, verdict, source, name):
    own = job.film.with_name("Ep 2.srt")
    own.write_text(render_srt([Cue(i * 5, i * 5 + 2, "Nie wiem, czy to jest tak.") for i in range(20)]),
                   "utf-8")
    before = own.read_bytes()
    monkeypatch.setattr(sync, "check", lambda cues, samples: verdict)
    result = job().run()
    assert (result.source, result.path.name) == (source, name)
    assert own.read_bytes() == before


def test_matching_english_file_is_translated_without_full_transcription(job, monkeypatch):
    job.film.with_name("Ep 2.en.srt").write_text(
        render_srt([Cue(i * 5, i * 5 + 2, f"Where is line {i}?") for i in range(20)]))
    monkeypatch.setattr(sync, "check", lambda cues, samples: sync.Sync(True, 2.0, 1.0, 0.8))
    result = job().run()
    assert result.source == "subtitles" and len(job.paid) == 3  # only the samples
    assert parse_srt(result.path.read_text("utf-8-sig"))[0].start == pytest.approx(2.0)


# --- provider and ffmpeg --------------------------------------------------

def test_empty_speech_is_not_a_failure_when_allowed(tmp_path):
    path = tmp_path / "a.mp3"
    path.write_bytes(b"x")
    response = SimpleNamespace(status_code=200, json=lambda: {"text": "[music]", "words": []}, text="")
    requests_module = SimpleNamespace(post=lambda *a, **k: response)
    assert transcribe_audio(str(path), "k", requests_module=requests_module) is None
    assert transcribe_audio(str(path), "k", allow_empty=True, requests_module=requests_module).words == ()


@pytest.mark.skipif(not shutil.which("ffmpeg"), reason="needs ffmpeg")
def test_ffmpeg_times_match_the_picture_for_a_late_audio_track(tmp_path):
    film = tmp_path / "a - b.mkv"
    subprocess.run(
        ["ffmpeg", "-v", "error", "-f", "lavfi", "-i", "color=black:s=64x64:d=30",
         "-itsoffset", "4", "-f", "lavfi", "-i", "sine=d=6",
         "-map", "0", "-map", "1", "-metadata:s:a:0", "language=eng", str(film)], check=True)
    info = audio.probe(film)
    assert info.duration == pytest.approx(30, abs=1) and info.audio[0].language == "eng"
    target = tmp_path / "out.mp3"
    audio.extract_audio(film, audio.pick_audio(info), 0, 20, target)
    _, log = audio.run(["ffmpeg", "-i", str(target), "-af", "silencedetect=d=1", "-f", "null", "-"],
                       timeout=30)
    assert "silence_start: 0" in log
    end = float(log.split("silence_end: ")[1].split()[0])
    assert end == pytest.approx(4, abs=0.15)


def test_running_tool_is_killed_on_stop():
    with pytest.raises(SubtitleCancelled):
        audio.run(["sleep", "30"], timeout=60, stopped=lambda: True)


def test_audio_choice_prefers_english_over_polish_dub():
    def track(index, language, default=False):
        return audio.Track(index, language, "", default, False)
    info = audio.FilmInfo(1, (track(1, "pol", True), track(2, "eng")), ())
    assert audio.pick_audio(info).index == 2


def test_storage_ignores_broken_state(tmp_path):
    (tmp_path / "queue.json").write_text("{")
    assert storage.read_json(tmp_path / "queue.json", []) == []
