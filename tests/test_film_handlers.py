"""Telegram flow for film subtitles, without network, ffmpeg or paid calls."""

import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from bot.handlers import films
from bot.jobs import job_registry
from bot.subtitles import audio
from bot.subtitles.errors import BudgetExceeded, SubtitleCancelled
from bot.subtitles.pipeline import Progress, Result
from bot.subtitles.storage import FilmQueue, QueuedFilm

USER = 7


@pytest.fixture
def env(tmp_path, monkeypatch):
    root = tmp_path / "films"
    season = root / "Season 1"
    season.mkdir(parents=True)
    for number in range(1, 16):
        (season / f"Ghosts (US) - S01E{number:02d} - Title {number} Bluray-1080p.mkv").write_bytes(b"x")
    service = films.FilmService(str(root), "ghost", 50, tmp_path / "state")
    monkeypatch.setattr(films, "_service", service)
    monkeypatch.setattr(films, "_allowed", lambda context, user: user == USER)
    monkeypatch.setattr("bot.handlers.media_studio._allowed", lambda context, user: user == USER)
    monkeypatch.setattr(films, "check_rate_limit", lambda user: True)
    monkeypatch.setattr(films, "get_api_key", lambda: "k")
    monkeypatch.setattr(audio, "probe", lambda film: audio.FilmInfo(
        1320.0, (audio.Track(1, "eng", "", True, False),), ()))
    message = SimpleNamespace(edit_text=AsyncMock(), edit_reply_markup=AsyncMock())
    bot = SimpleNamespace(send_message=AsyncMock(return_value=message), send_document=AsyncMock())
    context = SimpleNamespace(bot=bot, application=SimpleNamespace(bot=bot, bot_data={}))
    return SimpleNamespace(service=service, context=context, bot=bot, message=message, season=season)


def update(text="", user=USER, callback=False):
    query = SimpleNamespace(edit_message_text=AsyncMock()) if callback else None
    return SimpleNamespace(
        effective_chat=SimpleNamespace(id=user), effective_user=SimpleNamespace(id=user),
        effective_message=SimpleNamespace(text=text), callback_query=query)


def shown(event):
    call = event.callback_query.edit_message_text.call_args
    return call.args[0], [b for row in call.kwargs["reply_markup"].inline_keyboard for b in row] \
        if call.kwargs["reply_markup"] else []


def click(env, data):
    event = update(callback=True)
    asyncio.run(films.handle_film_callback(event, env.context, data))
    return event


def test_browse_pages_and_short_labels(env):
    event = click(env, f"flm_d_{env.service.token('Season 1')}_0")
    text, buttons = shown(event)
    assert "Strona 1 z 2" in text and "Title 1" in buttons[0].text and "Ghosts" not in buttons[0].text
    assert all(len(b.callback_data.encode()) <= 64 for b in buttons)
    assert any(b.text == "Napisy do całego folderu" for b in buttons)


def test_stranger_sees_nothing(env):
    asyncio.run(films.films_command(update("/filmy", user=99), env.context))
    assert "PIN" in env.bot.send_message.call_args.kwargs["text"]


def test_expired_button_and_foreign_path(env):
    click(env, "flm_f_" + "0" * 16)
    assert "wygasła" in env.bot.send_message.call_args.kwargs["text"]
    asyncio.run(films.handle_film_path(update(r"share\zdjęcia\x.mkv"), env.context))
    assert "Nie widzę takiej ścieżki" in env.bot.send_message.call_args.kwargs["text"]


def test_search_with_one_hit_shows_cost(env):
    asyncio.run(films.films_command(update("/filmy s01e05"), env.context))
    text = env.bot.send_message.call_args.kwargs["text"]
    assert "22 min" in text and "0,24–0,3" in text


def test_folder_plan_skips_films_with_polish_subtitles(env):
    film = next(env.season.glob("*E03*"))
    film.with_suffix(".srt").write_text(
        "1\n00:00:01,000 --> 00:00:02,000\nNie wiem, czy to jest tak.\n", "utf-8")
    text, buttons = shown(click(env, f"flm_all_{env.service.token('Season 1')}"))
    assert "Filmy do zrobienia: 14" in text and "polskimi napisami: 1" in text
    assert buttons[0].callback_data.startswith("flm_allgo_")


def run_queue(env, monkeypatch, outcome, names=("a.mkv",)):
    class Job:
        def __init__(self, library, relative, **kwargs):
            self.kwargs, self.relative = kwargs, relative

        def run(self):
            return outcome(self)

    monkeypatch.setattr(films, "FilmJob", Job)
    env.service.queue.add([QueuedFilm(USER, USER, name) for name in names])

    async def main():
        films.start_worker(env.context.application, env.service)
        await env.service.worker
        await asyncio.sleep(0.01)
    asyncio.run(main())
    return [call.kwargs["text"] for call in env.bot.send_message.call_args_list]


def test_worker_reports_early_start_and_sends_file(env, monkeypatch, tmp_path):
    target = tmp_path / "a.srt"
    target.write_text("x")

    def outcome(job):
        job.kwargs["on_progress"](Progress(1, 3, 180, 1320))
        return Result(target, 0, "speech")
    texts = run_queue(env, monkeypatch, outcome, ("a.mkv", "b.mkv"))
    assert sum("Pierwsze 3 min" in text for text in texts) == 2
    assert env.bot.send_document.await_count == 2
    assert not env.service.queue.snapshot() and not job_registry.list_for_chat(USER)


@pytest.mark.parametrize("error,kept", [
    (BudgetExceeded("Limit."), True), (SubtitleCancelled(), False), (RuntimeError("x"), False)])
def test_worker_keeps_only_films_waiting_for_budget(env, monkeypatch, error, kept):
    def outcome(job):
        raise error
    run_queue(env, monkeypatch, outcome)
    assert bool(FilmQueue(env.service.root / "queue.json").snapshot()) is kept


def test_shutdown_leaves_film_in_queue(env, monkeypatch):
    def outcome(job):
        env.service.shutdown.set()
        assert job.kwargs["stopped"]()
        raise SubtitleCancelled
    run_queue(env, monkeypatch, outcome)
    assert [item.film for item in env.service.queue.snapshot()] == ["a.mkv"]


def test_logged_out_user_costs_nothing(env, monkeypatch):
    monkeypatch.setattr(films, "_allowed", lambda context, user: False)

    def outcome(job):
        raise AssertionError("must not run")
    run_queue(env, monkeypatch, outcome)
    assert not env.service.queue.snapshot()
