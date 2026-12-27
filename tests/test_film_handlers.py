"""Telegram flow for film subtitles, without network, ffmpeg or paid calls."""

import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from bot.handlers import films
from bot.jobs import job_registry
from bot.subtitles import audio
from bot.subtitles.episodes import compact, episode_of, parse_numbers, parse_season
from bot.subtitles.errors import BudgetExceeded, SubtitleCancelled
from bot.subtitles.pipeline import Progress, Result
from bot.subtitles.storage import FilmQueue, MappedFolders, QueuedFilm

USER = 7


@pytest.fixture
def env(tmp_path, monkeypatch):
    root = tmp_path / "films"
    season = root / "Season 1"
    season.mkdir(parents=True)
    for number in range(1, 16):
        (season / f"Example Show - S01E{number:02d} - Title {number} Bluray-1080p.mkv").write_bytes(b"x")
    (root / "private" / "holiday").mkdir(parents=True)
    (root / "private" / "holiday" / "beach.mp4").write_bytes(b"x")
    service = films.FilmService(str(root), "films", 50, tmp_path / "state", initial_folder="Season 1")
    monkeypatch.setattr(films, "_can_map", lambda user: False)
    monkeypatch.setattr(films, "_service", service)
    monkeypatch.setattr(films, "_allowed", lambda context, user: user == USER)
    monkeypatch.setattr("bot.handlers.media_studio._allowed", lambda context, user: user == USER)
    monkeypatch.setattr(films, "check_rate_limit", lambda user: True)
    monkeypatch.setattr(films, "get_api_key", lambda: "k")
    monkeypatch.setattr(audio, "probe", lambda film: audio.FilmInfo(
        1320.0, (audio.Track(1, "eng", "", True, False),), ()))
    message = SimpleNamespace(edit_text=AsyncMock(), edit_reply_markup=AsyncMock())
    bot = SimpleNamespace(send_message=AsyncMock(return_value=message), send_document=AsyncMock(),
                          send_chat_action=AsyncMock())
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
    assert "Strona 1 z 2" in text and "Title 1" in buttons[0].text and "Example" not in buttons[0].text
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


def test_users_see_only_mapped_folders(env):
    asyncio.run(films.films_command(update("/filmy"), env.context))
    buttons = [b.text for row in env.bot.send_message.call_args.kwargs["reply_markup"].inline_keyboard
               for b in row]
    assert buttons == ["📁 Season 1"]
    for query in ("/filmy beach", r"/filmy films\private\holiday"):
        asyncio.run(films.films_command(update(query), env.context))
        assert "beach" not in env.bot.send_message.call_args.kwargs["text"]
    click(env, "flm_f_" + env.service.token("private/holiday/beach.mp4"))
    assert "nie jest dodany" in env.bot.send_message.call_args.kwargs["text"]


@pytest.mark.parametrize("action", ["map", "mapgo", "unmapgo"])
def test_mapping_is_for_the_admin_only(env, action):
    click(env, f"flm_{action}_{env.service.token('private')}")
    assert "tylko administrator" in env.bot.send_message.call_args.kwargs["text"]
    assert env.service.folders() == ["Season 1"]


def test_admin_adds_and_removes_folder(env, monkeypatch):
    monkeypatch.setattr(films, "_can_map", lambda user: True)
    _, buttons = shown(click(env, f"flm_map_{env.service.token('')}_0"))
    assert [b.text for b in buttons][:2] == ["📁 private", "✔ Season 1"]
    text, buttons = shown(click(env, f"flm_map_{env.service.token('private/holiday')}_0"))
    assert "wszyscy użytkownicy" in text and buttons[0].text == "✅ Dodaj ten folder"
    click(env, buttons[0].callback_data)
    assert env.service.library.search("beach") == ["private/holiday/beach.mp4"]
    assert env.service.library.parent("private/holiday") == ""
    again = films.FilmService(str(env.service.library.root), "", 50, env.service.root, "Season 1")
    assert again.folders() == ["Season 1", "private/holiday"]
    click(env, "flm_unmapgo_" + env.service.token("Season 1"))
    again = films.FilmService(str(env.service.library.root), "", 50, env.service.root, "Season 1")
    assert again.folders() == ["private/holiday"]  # the initial folder does not come back


def test_admin_pastes_unmapped_path_and_cannot_map_whole_disk(env, monkeypatch):
    monkeypatch.setattr(films, "_can_map", lambda user: True)
    asyncio.run(films.handle_film_path(update(r"films\private\holiday\beach.mp4"), env.context))
    call = env.bot.send_message.call_args.kwargs
    assert "private/holiday" in call["text"]
    assert call["reply_markup"].inline_keyboard[0][0].text == "✅ Dodaj ten folder"
    click(env, "flm_mapgo_" + env.service.token(""))
    assert env.service.folders() == ["Season 1"]


def test_mapping_needs_a_configured_admin(monkeypatch):
    values = {"ADMIN_CHAT_ID": ""}
    monkeypatch.setattr(films, "get_runtime_value", lambda key, default=None: values.get(key, default))
    monkeypatch.setattr(films, "_is_admin", lambda user: True)
    assert not films._can_map(USER)
    values["ADMIN_CHAT_ID"] = "7"
    assert films._can_map(USER)


def test_parent_folder_replaces_its_mapped_subfolders(tmp_path):
    folders = MappedFolders(tmp_path / "folders.json", ["a/b"])
    assert not folders.add("a/b/c") and folders.add("a") and folders() == ["a"]
    (tmp_path / "folders.json").write_text("{broken")
    assert MappedFolders(tmp_path / "folders.json", ["a/b"])() == []


def sent(env):
    call = env.bot.send_message.call_args.kwargs
    markup = call["reply_markup"] if "reply_markup" in call else None
    return call["text"], [b for row in markup.inline_keyboard for b in row] if markup else []


def type_text(env, text, user=USER):
    return asyncio.run(films.handle_pending_episodes(update(text, user=user), env.context))


def test_choose_episodes_by_typing_numbers(env, monkeypatch):
    monkeypatch.setattr(films, "start_worker", lambda *args: None)
    film = next(env.season.glob("*E03*"))
    film.with_suffix(".srt").write_text(
        "1\n00:00:01,000 --> 00:00:02,000\nNie wiem, czy to jest tak.\n", "utf-8")
    _, buttons = shown(click(env, f"flm_d_{env.service.token('Season 1')}_0"))
    ask = next(b.callback_data for b in buttons if "Wybierz odcinki" in b.text)
    text, _ = shown(click(env, ask))
    assert "S01: 1–15" in text
    assert not type_text(env, "1", user=8)  # somebody else in the chat
    assert type_text(env, "2 - 4, 8 i 40")
    text, buttons = sent(env)
    assert "Filmy do zrobienia: 3" in text and "Nie znalazłem odcinków: 40." in text
    assert "S01E02" in text and "S01E08" in text and "polskie napisy: S01: 3." in text
    assert env.service.queue.snapshot() == []  # nothing starts before the confirmation
    assert not type_text(env, "5")  # the request was answered
    click(env, buttons[0].callback_data)
    assert [n for item in env.service.queue.snapshot() for n in episode_of(item.film).numbers] == [2, 4, 8]


def test_choose_episodes_with_the_command(env):
    asyncio.run(films.films_command(update("/filmy example s01 1-3"), env.context))
    text, buttons = sent(env)
    assert "Filmy do zrobienia: 3" in text and buttons[0].callback_data.startswith("flm_epsgo_")
    asyncio.run(films.films_command(update("/filmy s02 1"), env.context))
    assert "Nie znalazłem sezonu 2" in sent(env)[0]
    asyncio.run(films.films_command(update("/filmy s01 90"), env.context))
    assert "odcinków: 90" in sent(env)[0]
    (env.season / "Other Show S01E01.mkv").write_bytes(b"x")
    asyncio.run(films.films_command(update("/filmy s01 1"), env.context))
    assert "kilka seriali" in sent(env)[0] and "other show" in sent(env)[0]


def test_episode_prompt_mistakes_links_and_other_buttons(env, monkeypatch):
    ask = "flm_eps_" + env.service.token("Season 1")
    click(env, ask)
    assert type_text(env, "wszystkie") and "Nie rozumiem" in sent(env)[0]
    assert type_text(env, "1")  # still waiting after a mistake
    click(env, ask)
    assert not type_text(env, "https://youtu.be/x") and not type_text(env, "1")
    click(env, ask)
    films.forget_episode_prompt(update())
    assert not type_text(env, "1")
    click(env, ask)
    monkeypatch.setattr(films, "PROMPT_SECONDS", -1)
    assert not type_text(env, "1")


def test_folder_with_two_seasons_needs_the_season(env):
    (env.season / "Example Show - S02E01 - New.mkv").write_bytes(b"x")
    click(env, "flm_eps_" + env.service.token("Season 1"))
    assert type_text(env, "1") and "kilka sezonów" in sent(env)[0]
    assert type_text(env, "s02 1") and "S02E01" in sent(env)[0] and "S01E01" not in sent(env)[0]


def test_confirmed_episodes_must_still_be_visible(env):
    click(env, "flm_epsgo_" + env.service.token("private/holiday/beach.mp4"))
    assert "nie jest dodany" in sent(env)[0] and env.service.queue.snapshot() == []


@pytest.mark.parametrize("text, expected", [
    ("1-5, 8,12", {1, 2, 3, 4, 5, 8, 12}), ("E01–E03", {1, 2, 3}), ("3-1", {1, 2, 3}), ("7", {7}),
    ("1:30-4:45", None), ("", None), ("1-5 abc", None), ("12345678", None),
])
def test_parse_numbers(text, expected):
    assert parse_numbers(text) == expected


@pytest.mark.parametrize("text, expected", [
    ("s04 1-3", ("", 4, {1, 2, 3})), ("My Show S4: 2", ("My Show", 4, {2})), ("sezon 4 1,2", ("", 4, {1, 2})),
    ("s04e1-3", ("", 4, {1, 2, 3})), ("s04e12", None), ("s04", None), ("friends 4 1", None),
    ("s01 12 monkeys", None),
])
def test_parse_season(text, expected):
    assert parse_season(text) == expected


@pytest.mark.parametrize("name, season, numbers", [
    ("A - S04E12 - 1080p.mkv", 4, {12}), ("a.s01e01e02.mkv", 1, {1, 2}), ("A S01E01-E03.mkv", 1, {1, 2, 3}),
    ("A 4x05.mkv", 4, {5}), ("A S01E01-720p.mkv", 1, {1}),
])
def test_episode_of(name, season, numbers):
    assert (episode_of(name).season, episode_of(name).numbers) == (season, numbers)


def test_no_episode_in_film_names():
    assert episode_of("Film 2019 1920x1080.mkv") is None and compact({1, 2, 3, 8}) == "1–3, 8"
