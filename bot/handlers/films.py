"""Telegram access to films on the network share and their Polish subtitles.

Films run one at a time in a background worker that does not occupy the chat's
busy guard (bot/jobs.py), so the other features stay usable meanwhile.
"""

from __future__ import annotations

import asyncio
import hashlib
import logging
import os
import re
import threading
import time
from collections import OrderedDict
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime
from pathlib import Path

from telegram import InlineKeyboardButton, InlineKeyboardMarkup

from bot.config import get_runtime_value
from bot.handlers.command_access import _is_admin
from bot.handlers.media_studio import _allowed, _args, _auth
from bot.jobs import JobDescriptor, job_registry
from bot.security_throttling import RATE_LIMIT_MESSAGE, check_rate_limit
from bot.subtitles import audio
from bot.subtitles.episodes import compact, episode_of, parse_numbers, parse_season
from bot.subtitles.errors import BudgetExceeded, SubtitleCancelled, SubtitleError
from bot.subtitles.library import Library, polish_sidecar, source_sidecar
from bot.subtitles.pipeline import SPEECH_PRICE, FilmJob, estimate_cost
from bot.subtitles.storage import (
    DEFAULT_ROOT, FilmQueue, FilmState, Ledger, MappedFolders, QueuedFilm, purge_old_states,
)
from bot.subtitles.sync import SAMPLE
from bot.transcription_providers import get_api_key

PAGE = 12
MAX_TOKENS = 5000
PROMPT_SECONDS = 15 * 60
LISTED = 25
DEFAULT_LIMIT = 50.0
NOT_CONFIGURED = "Folder z filmami nie jest jeszcze skonfigurowany (SUBTITLES_FILMS_DIR)."
_QUALITY = re.compile(r"[ .\[(]*(?:Blu-?ray|WEB-?DL|WEB-?Rip|HDTV|BDRip|DVDRip|2160p|1080p|720p).*$",
                      re.IGNORECASE)


class FilmService:
    def __init__(self, films_dir: str, share_name: str, limit: float, root: Path = DEFAULT_ROOT,
                 initial_folder: str = ""):
        self.root = Path(root)
        self.folders = MappedFolders(self.root / "folders.json", [initial_folder] if initial_folder else [])
        self.library = Library(films_dir, share_name, self.folders)
        # The whole share, for an admin choosing folders to map.
        self.disk = Library(films_dir, share_name)
        self.ledger = Ledger(self.root / "ledger.json", limit)
        self.queue = FilmQueue(self.root / "queue.json")
        self.shutdown = threading.Event()
        self.worker: asyncio.Task | None = None
        self.running: str | None = None
        self.budget_notice: str | None = None
        self._tokens: OrderedDict[str, str] = OrderedDict()
        # (chat, user) -> folder and time of a request to type episode numbers
        self.prompts: dict[tuple[int, int], tuple[str, float]] = {}

    def token(self, relative: str) -> str:
        """Short stand-in for a path; callback data holds at most 64 bytes."""

        value = hashlib.sha256(relative.encode()).hexdigest()[:16]
        self._tokens[value] = relative
        self._tokens.move_to_end(value)
        while len(self._tokens) > MAX_TOKENS:
            self._tokens.popitem(last=False)
        return value

    def path(self, token: str) -> str:
        try:
            return self._tokens[token]
        except KeyError:
            raise SubtitleError("Ta lista wygasła. Otwórz ją ponownie przez /filmy.") from None

    def started(self, film: Path, relative: str) -> bool:
        output = FilmState(self.root, film, relative).load("output")
        return bool(output and output.get("started"))


_service: FilmService | None = None


def get_service() -> FilmService:
    global _service
    if _service is None:
        films_dir = get_runtime_value("SUBTITLES_FILMS_DIR", "")
        if not films_dir:
            raise SubtitleError(NOT_CONFIGURED)
        try:
            limit = float(get_runtime_value("SUBTITLES_MONTHLY_LIMIT_USD", DEFAULT_LIMIT))
        except (TypeError, ValueError):
            limit = DEFAULT_LIMIT
        _service = FilmService(films_dir, get_runtime_value("SUBTITLES_SHARE_NAME", ""), limit,
                               initial_folder=get_runtime_value("SUBTITLES_INITIAL_FOLDER", ""))
    return _service


def _can_map(user_id: int) -> bool:
    # _is_admin treats everyone as an admin while ADMIN_CHAT_ID is unset. That is
    # too generous here: the share can hold its owner's private files.
    return bool(get_runtime_value("ADMIN_CHAT_ID", "")) and _is_admin(user_id)


def _money(value: float) -> str:
    return f"{value:.2f}".replace(".", ",")


def _range(low: float, high: float) -> str:
    return f"{_money(max(low, 0.01))}–{_money(max(high, 0.02))} USD"


def _length(seconds: float) -> str:
    minutes = round(seconds / 60)
    return f"{minutes // 60} h {minutes % 60} min" if minutes >= 60 else f"{minutes} min"


def _labels(films: list[str]) -> list[str]:
    """Film names without quality tags or the series title they all repeat."""

    names = [_QUALITY.sub("", Path(film).stem) or Path(film).stem for film in films]
    if len(names) > 2:
        prefix = os.path.commonprefix(names)
        names = [name[prefix.rfind(" - ") + 3:] if " - " in prefix else name for name in names]
    return names


def _button(text: str, data: str) -> list[InlineKeyboardButton]:
    return [InlineKeyboardButton(text[:60], callback_data=data)]


async def _show(update, context, text, rows=()):
    markup = InlineKeyboardMarkup(list(rows)) if rows else None
    if update.callback_query:
        await update.callback_query.edit_message_text(text[:4000], reply_markup=markup)
    else:
        await context.bot.send_message(
            chat_id=update.effective_chat.id, text=text[:4000], reply_markup=markup)


async def _show_folder(update, context, service, relative="", page=0):
    listing = await asyncio.to_thread(service.library.list, relative)
    entries = [("📁 " + Path(folder).name, "flm_d_" + service.token(folder) + "_0")
               for folder in listing.folders]
    entries += [("🎬 " + label, "flm_f_" + service.token(film))
                for film, label in zip(listing.films, _labels(listing.films))]
    pages = max(1, -(-len(entries) // PAGE))
    page = min(max(page, 0), pages - 1)
    rows = [_button(text, data) for text, data in entries[page * PAGE:(page + 1) * PAGE]]
    here = service.token(relative)
    turn = []
    if page:
        turn.append(InlineKeyboardButton("◀ Poprzednie", callback_data=f"flm_d_{here}_{page - 1}"))
    if page + 1 < pages:
        turn.append(InlineKeyboardButton("Następne ▶", callback_data=f"flm_d_{here}_{page + 1}"))
    if turn:
        rows.append(turn)
    top = relative in ("", ".")
    if entries and not top:
        if sum(1 for film in listing.films if episode_of(film)) > 1:
            rows.append(_button("🔢 Wybierz odcinki", "flm_eps_" + here))
        rows.append(_button("Napisy do całego folderu", "flm_all_" + here))
    if not top:
        rows.append(_button("⬆ Folder wyżej", f"flm_d_{service.token(service.library.parent(relative))}_0"))
    elif _can_map(update.effective_user.id):
        rows.append(_button("➕ Dodaj folder z dysku", f"flm_map_{service.token('')}_0"))
        if entries:
            rows.append(_button("➖ Usuń folder z listy", "flm_unmap"))
    waiting = len(service.queue.snapshot())
    text = f"📂 {Path(relative).name if relative not in ('', '.') else 'Filmy na dysku'}"
    text += f"\nStrona {page + 1} z {pages}" if pages > 1 else ""
    if not entries:
        text += "\nNie dodano jeszcze żadnego folderu." if top else "\nNie ma tu filmów."
    text += f"\nW kolejce do napisów: {waiting}" if waiting else ""
    if top and entries:
        text += ("\n\nWybierz film albo wyszukaj: /filmy tytuł"
                 "\nKilka odcinków naraz: /filmy s04 1-5, 8")
    await _show(update, context, text, rows)


def _inspect(service: FilmService, relative: str) -> dict:
    film = service.library.film(relative)
    info = audio.probe(film)
    started = service.started(film, relative)
    polish = None if started else polish_sidecar(film)
    embedded = audio.pick_subtitles(info, {"en", "eng"}) is not None
    beside = bool(source_sidecar(film))
    return {
        "duration": info.duration, "started": started, "polish": polish,
        "polish_track": audio.pick_subtitles(info, {"pl", "pol"}) is not None,
        "embedded": embedded, "beside": beside,
    }


def _price(facts: dict) -> tuple[float, float]:
    check = min(3 * SAMPLE, facts["duration"]) * SPEECH_PRICE
    if facts["polish"]:
        return check, check
    if facts["polish_track"]:
        return 0.0, 0.0
    if facts["beside"]:
        low, high = estimate_cost(facts["duration"], speech=False)
        return low + check, high + check
    return estimate_cost(facts["duration"], speech=not facts["embedded"])


async def _show_film(update, context, service, relative):
    facts = await asyncio.to_thread(_inspect, service, relative)
    low, high = _price(facts)
    action = "Zrób polskie napisy"
    if facts["started"]:
        source = "Praca nad tym filmem została przerwana. Dokończę ją bez płacenia od nowa."
        action = "Dokończ napisy"
    elif facts["polish"]:
        source = (f"Obok filmu są polskie napisy: {facts['polish'].name}. Mogę sprawdzić, czy pasują, "
                  "poprawić przesunięcie albo zrobić nowe, jeśli są do innej wersji.")
        action = "Sprawdź dopasowanie"
    elif facts["polish_track"]:
        source = "Film ma wbudowane polskie napisy. Zapiszę je w osobnym pliku."
        action = "Zapisz do pliku"
    elif facts["beside"]:
        source = "Obok filmu są obce napisy. Sprawdzę, czy pasują, i je przetłumaczę."
    elif facts["embedded"]:
        source = "Film ma wbudowane angielskie napisy. Przetłumaczę je."
    else:
        source = "Film nie ma napisów. Rozpoznam mowę i ją przetłumaczę."
    cost = "bez kosztów" if high == 0 else (
        f"ok. {_money(max(high, 0.01))} USD" if low == high else _range(low, high))
    if facts["polish"]:
        cost += " za samo sprawdzenie"
    parent = service.library.parent(relative)
    await _show(
        update, context,
        f"🎬 {Path(relative).stem}\nDługość: {_length(facts['duration'])}\n\n{source}\nKoszt: {cost}",
        [_button(action, "flm_go_" + service.token(relative)),
         _button("⬅ Wróć do folderu", f"flm_d_{service.token(parent)}_0")],
    )


def _plan(service: FilmService, films: list[str]) -> dict:
    queued = {item.film for item in service.queue.snapshot()}

    def check(film):
        if film in queued:
            return film, None, "queued"
        try:
            facts = _inspect(service, film)
        except SubtitleError:
            return film, None, "unreadable"
        return film, facts, "polish" if facts["polish"] else ""

    with ThreadPoolExecutor(6) as pool:
        checked = list(pool.map(check, films))
    todo = [(film, facts) for film, facts, reason in checked if not reason]
    prices = [_price(facts) for _, facts in todo]
    return {
        "films": [film for film, _ in todo],
        "with_polish": [film for film, _, reason in checked if reason == "polish"],
        "duration": sum(facts["duration"] for _, facts in todo),
        "low": sum(price[0] for price in prices), "high": sum(price[1] for price in prices),
        **{reason: sum(1 for item in checked if item[2] == reason)
           for reason in ("polish", "queued", "unreadable")},
    }


def _plan_folder(service: FilmService, relative: str) -> dict:
    return _plan(service, service.library.films_below(relative))


async def _show_folder_plan(update, context, service, relative):
    await _show(update, context, "Sprawdzam filmy w folderze…")
    plan = await asyncio.to_thread(_plan_folder, service, relative)
    back = _button("⬅ Wróć", f"flm_d_{service.token(relative)}_0")
    await _show_plan(update, context, service, plan, "flm_allgo_" + service.token(relative), [back])


async def _show_plan(update, context, service, plan, confirm, rows, listed="", missing=""):
    skipped = [missing] if missing else []
    if plan["with_polish"] and listed:
        skipped.append(f"Pomijam, bo mają polskie napisy: {_tags(plan['with_polish'])}. "
                       "Dopasowanie sprawdzisz po wybraniu pojedynczego filmu.")
    elif plan["polish"]:
        skipped.append(f"Pomijam filmy z polskimi napisami: {plan['polish']}. "
                       "Dopasowanie sprawdzisz po wybraniu pojedynczego filmu.")
    if plan["queued"]:
        skipped.append(f"Już w kolejce: {plan['queued']}.")
    if plan["unreadable"]:
        skipped.append(f"Nie udało się odczytać: {plan['unreadable']}.")
    notes = "\n".join(skipped)
    if not plan["films"]:
        await _show(update, context, f"Nie ma tu nic do zrobienia.\n{notes}", rows)
        return
    left = max(0.0, service.ledger.limit - await asyncio.to_thread(service.ledger.spent))
    await _show(
        update, context,
        f"{listed}Filmy do zrobienia: {len(plan['films'])}, razem {_length(plan['duration'])}\n"
        f"Koszt: {_range(plan['low'], plan['high'])}\n"
        f"Zostało w limicie na ten miesiąc: {_money(left)} USD\n{notes}",
        [_button("Dodaj do kolejki", confirm), *rows],
    )


def _tags(films: list[str]) -> str:
    """Episodes as "S04: 1–3, 8"."""

    seasons: dict[int, set[int]] = {}
    for film in films:
        episode = episode_of(film)
        seasons.setdefault(episode.season, set()).update(episode.numbers)
    return "; ".join(f"S{season:02d}: {compact(numbers)}" for season, numbers in sorted(seasons.items()))


async def _ask_for_episodes(update, context, service, relative):
    listing = await asyncio.to_thread(service.library.list, relative)
    films = [film for film in listing.films if episode_of(film)]
    if not films:
        raise SubtitleError("Pliki w tym folderze nie mają numerów odcinków w nazwach.")
    several = len({episode_of(film).season for film in films}) > 1
    service.prompts[update.effective_chat.id, update.effective_user.id] = (relative, time.monotonic())
    await _show(
        update, context,
        f"📂 {Path(relative).name}\nOdcinki w folderze: {_tags(films)}\n\n"
        f"Napisz, do których zrobić napisy, np. {'s04 ' if several else ''}1-5, 8, 12",
        [_button("⬅ Wróć", f"flm_d_{service.token(relative)}_0")],
    )


async def _show_episodes(update, context, service, films, season, wanted, folder=None):
    """Plan for chosen episodes; nothing is paid before the user confirms it."""

    chosen = [film for film in films if (episode := episode_of(film))
              and episode.season == season and episode.numbers & wanted]
    found = set().union(*(episode_of(film).numbers for film in chosen))
    if not chosen:
        raise SubtitleError(f"Nie znalazłem w sezonie {season} odcinków: {compact(wanted)}.")
    missing = f"Nie znalazłem odcinków: {compact(wanted - found)}." if wanted - found else ""
    if not update.callback_query:
        await context.bot.send_chat_action(chat_id=update.effective_chat.id, action="typing")
    plan = await asyncio.to_thread(_plan, service, chosen)
    names = [_QUALITY.sub("", Path(film).stem) or Path(film).stem for film in plan["films"]]
    listed = "\n".join("🎬 " + name[:100] for name in names[:LISTED])
    if len(names) > LISTED:
        listed += f"\n…i jeszcze {len(names) - LISTED}"
    rows = []
    if folder is not None:
        rows = [_button("🔢 Zmień odcinki", "flm_eps_" + service.token(folder)),
                _button("⬅ Wróć do folderu", f"flm_d_{service.token(folder)}_0")]
    await _show_plan(update, context, service, plan,
                     "flm_epsgo_" + service.token("\n".join(plan["films"])), rows,
                     listed=listed + "\n\n", missing=missing)


async def _open_season(update, context, service, title, season, wanted):
    films = await asyncio.to_thread(service.library.season, season, title)
    if not films:
        raise SubtitleError(f"Nie znalazłem sezonu {season}. Pełną listę pokaże /filmy.")
    shows = {episode_of(film).show for film in films}
    if len(shows) > 1:
        names = "\n".join("• " + (show or "bez tytułu") for show in sorted(shows)[:10])
        raise SubtitleError(
            f"Sezon {season} ma kilka seriali:\n{names}\n\nDopisz tytuł, np. /filmy tytuł s{season:02d} 1-5, "
            "albo wejdź do folderu i użyj „Wybierz odcinki”.")
    await _show_episodes(update, context, service, films, season, wanted)


def forget_episode_prompt(update) -> None:
    if _service is not None:
        _service.prompts.pop((update.effective_chat.id, update.effective_user.id), None)


async def handle_pending_episodes(update, context) -> bool:
    """Take episode numbers typed after "Wybierz odcinki"; False leaves the text to others."""

    key = (update.effective_chat.id, update.effective_user.id)
    prompt = _service.prompts.get(key) if _service is not None else None
    if prompt is None:
        return False
    folder, asked = prompt
    text = (update.effective_message.text or "").strip()
    if time.monotonic() - asked > PROMPT_SECONDS or "://" in text or "www." in text:
        forget_episode_prompt(update)
        return False
    service = _service
    try:
        listing = await asyncio.to_thread(service.library.list, folder)
        seasons = {episode.season for film in listing.films if (episode := episode_of(film))}
        parsed = parse_season(text)
        season, wanted = parsed[1:] if parsed else (None, parse_numbers(text))
        if not wanted:
            raise SubtitleError("Nie rozumiem numerów. Napisz np. 1-5, 8, 12")
        if season is None:
            if len(seasons) != 1:
                raise SubtitleError("W tym folderze jest kilka sezonów. Napisz też sezon, np. s04 1-5, 8")
            season = next(iter(seasons))
        await _show_episodes(update, context, service, listing.films, season, wanted, folder)
        forget_episode_prompt(update)
    except SubtitleError as exc:
        await context.bot.send_message(chat_id=update.effective_chat.id, text=str(exc))
    return True


async def _show_disk(update, context, service, relative="", page=0):
    """Admin only: browse the whole share to choose a folder for the /filmy list."""

    listing = await asyncio.to_thread(service.disk.list, relative)
    pages = max(1, -(-len(listing.folders) // PAGE))
    page = min(max(page, 0), pages - 1)
    here, rows = service.token(relative), []
    mapped = service.folders()
    visible = any(relative == f or relative.startswith(f + "/") for f in mapped)
    if relative and not visible:
        rows.append(_button("✅ Dodaj ten folder", "flm_mapgo_" + here))
    rows += [_button(("✔ " if folder in mapped else "📁 ") + Path(folder).name,
                     f"flm_map_{service.token(folder)}_0")
             for folder in listing.folders[page * PAGE:(page + 1) * PAGE]]
    turn = []
    if page:
        turn.append(InlineKeyboardButton("◀ Poprzednie", callback_data=f"flm_map_{here}_{page - 1}"))
    if page + 1 < pages:
        turn.append(InlineKeyboardButton("Następne ▶", callback_data=f"flm_map_{here}_{page + 1}"))
    if turn:
        rows.append(turn)
    if relative:
        rows.append(_button("⬆ Folder wyżej", f"flm_map_{service.token(service.disk.parent(relative))}_0"))
    rows.append(_button("⬅ Wróć do listy filmów", f"flm_d_{service.token('')}_0"))
    text = f"📂 {relative or 'Cały dysk'}" + (f"\nStrona {page + 1} z {pages}" if pages > 1 else "")
    if not relative:
        text += "\n\nWejdź do folderu, który chcesz dodać do /filmy."
    elif visible:
        text += "\n\nTen folder jest już na liście /filmy."
    else:
        text += (f"\nFilmy bezpośrednio w tym folderze: {len(listing.films)}\n\n"
                 "Po dodaniu filmy z tego folderu i jego podfolderów zobaczą wszyscy użytkownicy bota.")
    await _show(update, context, text, rows)


async def _show_unmap(update, context, service):
    rows = [_button("➖ " + folder, "flm_unmapgo_" + service.token(folder)) for folder in service.folders()]
    rows.append(_button("⬅ Wróć", f"flm_d_{service.token('')}_0"))
    await _show(update, context, "Który folder usunąć z listy /filmy?\nPliki na dysku zostaną.", rows)


async def _handle_mapping(update, context, service, action, relative, page):
    if not _can_map(update.effective_user.id):
        raise SubtitleError("Foldery może dodawać i usuwać tylko administrator bota.")
    if action == "map":
        await _show_disk(update, context, service, relative, page)
    elif action == "unmap":
        await _show_unmap(update, context, service)
    elif action == "unmapgo":
        await asyncio.to_thread(service.folders.remove, relative)
        await _show_folder(update, context, service)
    else:
        path = await asyncio.to_thread(service.disk.resolve, relative)
        if not relative or not path.is_dir():
            raise SubtitleError("Wybierz konkretny folder, nie cały dysk.")
        await asyncio.to_thread(service.folders.add, relative)
        await _show_folder(update, context, service, relative)


async def _enqueue(update, context, service, films):
    if not check_rate_limit(update.effective_user.id):
        await context.bot.send_message(chat_id=update.effective_chat.id, text=RATE_LIMIT_MESSAGE)
        return
    ahead = len(service.queue.snapshot())
    added = await asyncio.to_thread(service.queue.add, [
        QueuedFilm(update.effective_chat.id, update.effective_user.id, film) for film in films
    ])
    if not added:
        text = "Ten film jest już w kolejce."
    elif added == 1:
        text = "Zaczynam." if not ahead else f"Dodano do kolejki. Przed tym filmem: {ahead}."
    else:
        text = f"Dodano do kolejki: {added}. Robię je po kolei."
    await _show(update, context, text)
    start_worker(context.application, service)


async def films_command(update, context):
    if not await _auth(update, context):
        return
    query = _args(update)
    forget_episode_prompt(update)
    try:
        service = get_service()
        if not query:
            await _show_folder(update, context, service)
        else:
            await _open(update, context, service, query)
    except SubtitleError as exc:
        await context.bot.send_message(chat_id=update.effective_chat.id, text=str(exc))


async def _open(update, context, service, query):
    relative = await asyncio.to_thread(service.library.parse_path, query)
    if relative is not None:
        relative = "" if relative == "." else relative
        is_folder = await asyncio.to_thread(lambda: service.library.resolve(relative).is_dir())
        show = _show_folder if is_folder else _show_film
        await show(update, context, service, relative)
        return
    if "\\" in query:
        if _can_map(update.effective_user.id):
            hidden = await asyncio.to_thread(service.disk.parse_path, query)
            if hidden and hidden != ".":
                if not await asyncio.to_thread(lambda: service.disk.resolve(hidden).is_dir()):
                    hidden = service.disk.parent(hidden)
                await _show_disk(update, context, service, hidden)
                return
        raise SubtitleError("Nie widzę takiej ścieżki. Mam dostęp tylko do folderów z listy /filmy.")
    chosen = parse_season(query)
    if chosen:
        await _open_season(update, context, service, *chosen)
        return
    found = await asyncio.to_thread(service.library.search, query)
    if not found:
        raise SubtitleError("Nie znalazłem takiego filmu. Pełną listę pokaże /filmy.")
    if len(found) == 1:
        await _show_film(update, context, service, found[0])
        return
    await _show(update, context, f"Znalezione filmy: {len(found)}",
                [_button("🎬 " + label, "flm_f_" + service.token(film))
                 for film, label in zip(found, _labels(found))])


async def handle_film_path(update, context):
    """A pasted Windows path works without the /filmy command."""

    if not await _auth(update, context):
        return
    try:
        await _open(update, context, get_service(), update.effective_message.text)
    except SubtitleError as exc:
        await context.bot.send_message(chat_id=update.effective_chat.id, text=str(exc))


async def handle_film_callback(update, context, data):
    if not await _auth(update, context):
        return
    forget_episode_prompt(update)
    try:
        service = get_service()
        if data == "flm_clear":
            removed = await asyncio.to_thread(
                service.queue.clear_waiting, update.effective_chat.id, service.running)
            await context.bot.send_message(
                chat_id=update.effective_chat.id, text=f"Usunięto z kolejki: {removed}.")
            return
        if data == "flm_unmap":
            await _handle_mapping(update, context, service, "unmap", "", 0)
            return
        match = re.fullmatch(r"flm_(d|f|go|all|allgo|eps|epsgo|map|mapgo|unmapgo)_([a-f0-9]{16})(?:_(\d{1,4}))?", data)
        if not match:
            raise SubtitleError("Nieznany przycisk. Użyj /filmy.")
        action, relative = match[1], service.path(match[2])
        if "map" in action:
            await _handle_mapping(update, context, service, action, relative, int(match[3] or 0))
        elif action == "d":
            await _show_folder(update, context, service, relative, int(match[3] or 0))
        elif action == "f":
            await _show_film(update, context, service, relative)
        elif action == "go":
            await asyncio.to_thread(service.library.film, relative)
            await _enqueue(update, context, service, [relative])
        elif action == "eps":
            await _ask_for_episodes(update, context, service, relative)
        elif action == "epsgo":
            films = relative.split("\n")
            for film in films:
                await asyncio.to_thread(service.library.film, film)
            await _enqueue(update, context, service, films)
        elif action == "all":
            await _show_folder_plan(update, context, service, relative)
        else:
            await _show(update, context, "Dodaję filmy do kolejki…")
            plan = await asyncio.to_thread(_plan_folder, service, relative)
            await _enqueue(update, context, service, plan["films"])
    except SubtitleError as exc:
        await context.bot.send_message(chat_id=update.effective_chat.id, text=str(exc))


# --- background worker -----------------------------------------------------

def start_worker(application, service: FilmService) -> None:
    if service.shutdown.is_set() or (service.worker and not service.worker.done()):
        return
    # Not application.create_task: PTB waits for those on shutdown, and a film
    # can take minutes. stop_films() ends this one; its progress is on disk.
    service.worker = asyncio.create_task(_work(application, service))


async def resume_films(context) -> None:
    """Continue the queue after a restart and after a month with no budget left."""

    if not get_runtime_value("SUBTITLES_FILMS_DIR", ""):
        return
    service = get_service()
    await asyncio.to_thread(purge_old_states, service.root)
    if service.queue.first():
        start_worker(context.application, service)


async def stop_films(application=None) -> None:
    service = _service
    if service is None:
        return
    service.shutdown.set()
    if service.worker and not service.worker.done():
        await asyncio.wait({service.worker}, timeout=20)


async def _work(application, service: FilmService) -> None:
    while not service.shutdown.is_set() and (item := service.queue.first()):
        service.running = item.film
        try:
            finished = await _run_film(application, service, item)
        except Exception:
            logging.exception("Subtitle job failed: %s", item.film)
            finished = True
            await _say(application.bot, item.chat_id,
                       f"Nie udało się zrobić napisów: {Path(item.film).stem}. Spróbuj ponownie.")
        finally:
            service.running = None
        if not finished:
            return
        await asyncio.to_thread(service.queue.remove, item)


async def _say(bot, chat_id, text, **kwargs):
    try:
        return await bot.send_message(chat_id=chat_id, text=text, **kwargs)
    except Exception:
        logging.warning("Subtitle message was not delivered to chat %s", chat_id)
        return None


async def _run_film(application, service: FilmService, item: QueuedFilm) -> bool:
    """Process one film. False leaves it in the queue for later."""

    bot, title = application.bot, Path(item.film).stem
    if not _allowed(application, item.user_id):
        return True  # logged out since: drop the job
    cancellation = job_registry.register(
        item.chat_id, JobDescriptor("", item.chat_id, "subtitles", f"Napisy: {title[:60]}", datetime.now()))
    rows = [_button("⏹ Zatrzymaj", f"stop_{cancellation.job_id}")]
    if sum(1 for other in service.queue.snapshot() if other.chat_id == item.chat_id) > 1:
        rows.append(_button("Usuń resztę kolejki", "flm_clear"))
    markup = InlineKeyboardMarkup(rows)
    message = await _say(bot, item.chat_id, f"🎬 {title}\nSprawdzam film i napisy…", reply_markup=markup)
    loop = asyncio.get_running_loop()
    announced = False

    async def show(progress):
        nonlocal announced
        try:
            if message:
                await message.edit_text(
                    f"🎬 {title}\nGotowe części: {progress.done} z {progress.total}\n"
                    f"Napisy od początku do: {_length(progress.ready_until)} "
                    f"z {_length(progress.duration)}", reply_markup=markup)
        except Exception:
            logging.debug("Subtitle progress could not be delivered")
        if progress.ready_until and progress.done < progress.total and not announced:
            announced = True
            await _say(bot, item.chat_id,
                       f"▶️ Pierwsze {_length(progress.ready_until)} ma już napisy: {title}\n"
                       "Reszta dopisuje się do tego samego pliku. Jeśli zaczniesz oglądać teraz, "
                       "wczytaj później napisy w odtwarzaczu jeszcze raz.")

    job = FilmJob(
        service.library, item.film, storage_root=service.root, ledger=service.ledger,
        api_key=get_api_key(),
        stopped=lambda: cancellation.event.is_set() or service.shutdown.is_set(),
        on_progress=lambda progress: asyncio.run_coroutine_threadsafe(show(progress), loop),
    )
    try:
        result = await asyncio.to_thread(job.run)
        await _deliver(bot, item, title, result)
        if await asyncio.to_thread(service.ledger.claim_warning):
            await _say(bot, item.chat_id, "⚠️ Wykorzystano 80% miesięcznego limitu na napisy "
                       f"({service.ledger.limit:.0f} USD).")
        return True
    except SubtitleCancelled:
        if service.shutdown.is_set() and not cancellation.event.is_set():
            return False
        await _say(bot, item.chat_id, f"Zatrzymano: {title}\nGotowe fragmenty zostają. "
                   "Zleć film ponownie, aby dokończyć bez płacenia od nowa.")
        return True
    except BudgetExceeded as exc:
        month = service.ledger.month()
        if service.budget_notice != month:
            service.budget_notice = month
            await _say(bot, item.chat_id,
                       f"⏸ {exc}\nFilmy zostają w kolejce i ruszą, gdy limit się odnowi.")
        return False
    except SubtitleError as exc:
        await _say(bot, item.chat_id, f"❌ {title}\n{exc}")
        return True
    finally:
        job_registry.unregister(cancellation.job_id)
        if message:
            try:
                await message.edit_reply_markup(reply_markup=None)
            except Exception:
                pass


async def _deliver(bot, item, title, result) -> None:
    if result.source == "existing":
        text = result.note or f"Napisy {result.path.name} pasują do filmu."
        await _say(bot, item.chat_id, f"✅ {title}\n{text}")
        return
    text = f"✅ Napisy gotowe: {title}\nPlik obok filmu: {result.path.name}"
    if result.note:
        text += f"\n{result.note}"
    if result.path.name.endswith(".pl.srt"):
        text += "\nObok jest też inny plik napisów, więc w odtwarzaczu wybierz ten z „.pl”."
    if result.untranslated:
        text += f"\nBez tłumaczenia zostało kwestii: {result.untranslated}."
    try:
        with open(result.path, "rb") as document:
            await bot.send_document(chat_id=item.chat_id, document=document,
                                    filename=result.path.name, caption=text[:1000])
    except Exception:
        logging.warning("Subtitle file was not delivered to chat %s", item.chat_id, exc_info=True)
        await _say(bot, item.chat_id, text)
