"""On-disk state: spending ledger, job queue and per-film progress."""

from __future__ import annotations

import hashlib
import json
import logging
import os
import shutil
import threading
import time
from dataclasses import asdict, dataclass, field
from datetime import datetime
from pathlib import Path

from bot.config import DOWNLOAD_PATH
from bot.subtitles.errors import BudgetExceeded

DEFAULT_ROOT = Path(DOWNLOAD_PATH).parent / "subtitle_jobs"
WARN_SHARE = 0.8
STATE_RETENTION = 30 * 86400


def write_json(path: Path, value) -> None:
    path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    temporary = path.with_name(f"{path.name}.{threading.get_ident()}.tmp")
    with open(temporary, "w", encoding="utf-8") as file_obj:
        json.dump(value, file_obj, ensure_ascii=False)
        file_obj.flush()
        os.fsync(file_obj.fileno())
    os.replace(temporary, path)


def read_json(path: Path, default):
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return default
    except (OSError, ValueError):
        logging.error("Unreadable subtitle state file: %s", path)
        return default


class Ledger:
    """Monthly spending shared by every user of the bot.

    ``reserve`` holds the estimate of a call in flight, so parallel calls
    cannot pass the limit together; ``settle`` replaces it with the real cost.
    """

    def __init__(self, path: Path, limit: float, *, now=datetime.now):
        self.path, self.limit, self.now = path, limit, now
        self._lock = threading.Lock()
        self._reserved = 0.0

    def month(self) -> str:
        return self.now().strftime("%Y-%m")

    def _load(self) -> dict:
        try:
            data = json.loads(self.path.read_text(encoding="utf-8"))
        except FileNotFoundError:
            return {}
        except (OSError, ValueError) as exc:
            # Treating a damaged ledger as empty would silently lift the limit.
            raise BudgetExceeded(
                "Nie mogę odczytać rejestru wydatków, więc wstrzymuję płatne operacje."
            ) from exc
        return data

    def spent(self) -> float:
        with self._lock:
            return float(self._load().get(self.month(), {}).get("spent", 0.0))

    def reserve(self, estimate: float) -> None:
        with self._lock:
            spent = float(self._load().get(self.month(), {}).get("spent", 0.0))
            if spent + self._reserved + estimate > self.limit:
                raise BudgetExceeded(
                    f"Miesięczny limit na napisy ({self.limit:.0f} USD) jest wyczerpany."
                )
            self._reserved += estimate

    def settle(self, estimate: float, cost: float) -> None:
        with self._lock:
            self._reserved = max(0.0, self._reserved - estimate)
            if cost <= 0:
                return
            data = self._load()
            entry = data.setdefault(self.month(), {"spent": 0.0})
            entry["spent"] = round(entry["spent"] + cost, 6)
            write_json(self.path, data)

    def claim_warning(self) -> bool:
        """True once per month, when spending passes WARN_SHARE of the limit."""

        with self._lock:
            data = self._load()
            entry = data.get(self.month())
            if not entry or entry.get("warned") or entry["spent"] < WARN_SHARE * self.limit:
                return False
            entry["warned"] = True
            write_json(self.path, data)
            return True


@dataclass
class QueuedFilm:
    chat_id: int
    user_id: int
    film: str  # relative to the library root
    added: float = field(default_factory=time.time)


class FilmQueue:
    """Films waiting for subtitles, first in first out; survives a restart."""

    def __init__(self, path: Path):
        self.path = path
        self._lock = threading.Lock()
        self._items = [QueuedFilm(**item) for item in read_json(path, [])]

    def _save(self) -> None:
        write_json(self.path, [asdict(item) for item in self._items])

    def add(self, items: list[QueuedFilm]) -> int:
        with self._lock:
            known = {item.film for item in self._items}
            fresh = [item for item in items if item.film not in known]
            self._items.extend(fresh)
            self._save()
            return len(fresh)

    def first(self) -> QueuedFilm | None:
        with self._lock:
            return self._items[0] if self._items else None

    def remove(self, item: QueuedFilm) -> None:
        with self._lock:
            self._items = [other for other in self._items if other.film != item.film]
            self._save()

    def clear_waiting(self, chat_id: int, running: str | None) -> int:
        with self._lock:
            kept = [i for i in self._items if i.chat_id != chat_id or i.film == running]
            removed = len(self._items) - len(kept)
            self._items = kept
            self._save()
            return removed

    def snapshot(self) -> list[QueuedFilm]:
        with self._lock:
            return list(self._items)


class MappedFolders:
    """Folders of the share that bot users may see, relative to its root."""

    def __init__(self, path: Path, initial: list[str] = ()):
        self.path = path
        self._lock = threading.Lock()
        saved = read_json(path, None)
        if path.exists() and not isinstance(saved, list):
            saved = []  # a damaged list must not reopen folders removed earlier
        self._folders = list(initial) if saved is None else [f for f in saved if isinstance(f, str)]

    def __call__(self) -> list[str]:
        with self._lock:
            return list(self._folders)

    def add(self, folder: str) -> bool:
        """Map a folder; False when it is visible already. It replaces its subfolders."""

        with self._lock:
            if any(folder == f or folder.startswith(f + "/") for f in self._folders):
                return False
            folders = [f for f in self._folders if not f.startswith(folder + "/")] + [folder]
            write_json(self.path, folders)
            self._folders = folders
            return True

    def remove(self, folder: str) -> None:
        with self._lock:
            folders = [f for f in self._folders if f != folder]
            write_json(self.path, folders)
            self._folders = folders


class FilmState:
    """Paid results of one film, kept until its subtitles are complete.

    The key covers size and modification time: a replaced file starts afresh.
    """

    def __init__(self, root: Path, film: Path, relative: str):
        info = film.stat()
        key = hashlib.sha256(f"{relative}|{info.st_size}|{info.st_mtime_ns}".encode()).hexdigest()
        self.directory = root / "films" / key[:24]

    def load(self, name: str, default=None):
        return read_json(self.directory / f"{name}.json", default)

    def save(self, name: str, value) -> None:
        write_json(self.directory / f"{name}.json", value)

    def discard(self) -> None:
        shutil.rmtree(self.directory, ignore_errors=True)


def purge_old_states(root: Path) -> None:
    cutoff = time.time() - STATE_RETENTION
    try:
        for directory in (root / "films").iterdir():
            newest = max((p.stat().st_mtime for p in directory.iterdir()), default=0)
            if newest < cutoff:
                shutil.rmtree(directory, ignore_errors=True)
    except OSError:
        pass
