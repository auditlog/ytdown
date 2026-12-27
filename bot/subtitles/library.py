"""Films below the configured root: browsing, searching and subtitle files."""

from __future__ import annotations

import itertools
import os
import re
import time
from dataclasses import dataclass
from pathlib import Path

from bot.subtitles.cues import Cue, looks_polish, parse_srt
from bot.subtitles.episodes import episode_of
from bot.subtitles.errors import SubtitleError

VIDEO_EXTENSIONS = frozenset({
    ".mkv", ".mp4", ".avi", ".m4v", ".mov", ".ts", ".m2ts", ".wmv", ".mpg", ".mpeg", ".webm",
})
MAX_SUBTITLE_BYTES = 5 * 1024 * 1024
SEARCH_SECONDS = 20
SEARCH_RESULTS = 30
FOLDER_FILMS = 200
UNAVAILABLE = "Dysk z filmami jest niedostępny. Sprawdź, czy jest włączony, i spróbuj ponownie."


def natural_key(name: str):
    """Sort "Odcinek 2" before "Odcinek 10"."""

    return [(0, int(part), "") if part.isdigit() else (1, 0, part.casefold())
            for part in re.split(r"(\d+)", name) if part]


@dataclass(frozen=True)
class Listing:
    folders: list[str]
    films: list[str]


class Library:
    """All paths handed out are relative to ``root`` and cannot leave it.

    With ``folders`` (a callable returning relative paths) only those folders
    are visible: the share may also hold private files.
    """

    def __init__(self, root: str | Path, share_name: str = "", folders=None):
        self.root = Path(root)
        self.share_name = share_name
        self.folders = folders

    def resolve(self, relative: str) -> Path:
        try:
            root = self.root.resolve(strict=True)
            path = (root / relative).resolve(strict=True)
        except FileNotFoundError:
            if not self.root.exists():
                raise SubtitleError(UNAVAILABLE) from None
            raise SubtitleError("Nie ma już takiego pliku lub folderu na dysku.") from None
        except (OSError, ValueError):
            raise SubtitleError(UNAVAILABLE) from None
        if path != root and root not in path.parents:
            raise SubtitleError("Ta ścieżka jest poza folderem z filmami.")
        if self.folders is not None and path != root and not self._is_mapped(path, root):
            raise SubtitleError("Ten folder nie jest dodany do listy /filmy.")
        return path

    def _is_mapped(self, path: Path, root: Path) -> bool:
        return any(path == root / folder or root / folder in path.parents
                   for folder in self.folders())

    def parent(self, relative: str) -> str:
        """Folder above, or "" (the list of mapped folders) at the top."""

        above = Path(relative).parent.as_posix()
        if above == "." or (self.folders is not None and relative in self.folders()):
            return ""
        return above

    def relative(self, path: Path) -> str:
        return path.relative_to(self.root.resolve()).as_posix()

    def film(self, relative: str) -> Path:
        path = self.resolve(relative)
        if not self._is_film(path.name) or not path.is_file():
            raise SubtitleError("To nie jest plik z filmem.")
        return path

    @staticmethod
    def _is_film(name: str) -> bool:
        return not name.startswith(".") and Path(name).suffix.lower() in VIDEO_EXTENSIONS

    @staticmethod
    def _is_hidden(name: str) -> bool:
        return name.startswith((".", "@", "#"))  # @eaDir and #recycle are Synology's

    def list(self, relative: str = "") -> Listing:
        directory = self.resolve(relative)
        if self.folders is not None and relative in ("", "."):
            return Listing(sorted(self.folders(), key=natural_key), [])
        folders, films = [], []
        try:
            with os.scandir(directory) as entries:
                for entry in entries:
                    if self._is_hidden(entry.name) or entry.is_symlink():
                        continue
                    if entry.is_dir():
                        folders.append(entry.name)
                    elif self._is_film(entry.name):
                        films.append(entry.name)
        except NotADirectoryError:
            raise SubtitleError("To nie jest folder.") from None
        except OSError:
            raise SubtitleError(UNAVAILABLE) from None
        prefix = self.relative(directory)
        prefix = "" if prefix == "." else prefix + "/"
        return Listing(
            [prefix + name for name in sorted(folders, key=natural_key)],
            [prefix + name for name in sorted(films, key=natural_key)],
        )

    def _walk(self, relative: str, limit: int, accept) -> list[str]:
        if self.folders is not None and relative in ("", "."):
            starts = []
            for folder in sorted(self.folders(), key=natural_key):
                try:
                    starts.append(self.resolve(folder))
                except SubtitleError:
                    continue  # renamed or deleted on the disk since it was mapped
            if not starts:
                self.resolve("")  # reports an unavailable disk
        else:
            starts = [self.resolve(relative)]
        deadline = time.monotonic() + SEARCH_SECONDS
        found = []
        for directory, folders, files in itertools.chain.from_iterable(map(os.walk, starts)):
            folders[:] = sorted((f for f in folders if not self._is_hidden(f)), key=natural_key)
            for name in sorted(files, key=natural_key):
                path = Path(directory) / name
                if self._is_film(name) and not path.is_symlink() and accept(self.relative(path)):
                    found.append(self.relative(path))
                    if len(found) >= limit:
                        return found
            if time.monotonic() > deadline:
                break
        return found

    def films_below(self, relative: str) -> list[str]:
        return self._walk(relative, FOLDER_FILMS, lambda _: True)

    def search(self, query: str) -> list[str]:
        words = query.casefold().split()
        return self._walk("", SEARCH_RESULTS,
                          lambda path: all(word in path.casefold() for word in words))

    def season(self, season: int, title: str = "") -> list[str]:
        """Episodes of one season, optionally only where the path contains the title."""

        words = title.casefold().split()

        def accept(path):
            episode = episode_of(path)
            return bool(episode) and episode.season == season and all(
                word in path.casefold() for word in words)

        return self._walk("", FOLDER_FILMS, accept)

    def parse_path(self, text: str) -> str | None:
        """Turn a pasted path into a relative one, or None if nothing matches.

        Accepts Windows form with or without the server and share name, e.g.
        ``\\\\nas\\films\\share\\Film.mkv`` or ``share\\Film.mkv``.
        """

        parts = [part for part in text.strip().strip('"').replace("\\", "/").split("/")
                 if part and part != "."]
        if not parts or ".." in parts:
            return None
        # Server, share and parent folders are outside the mount: try dropping them.
        root = self.root.resolve()
        for skip in range(len(parts) + 1):
            candidate = root.joinpath(*parts[skip:])
            if skip == len(parts) and parts[-1].casefold() not in {
                self.share_name.casefold(), root.name.casefold(),
            }:
                return None
            try:
                if candidate.exists():
                    return self.relative(self.resolve("/".join(parts[skip:])))
            except (OSError, ValueError, SubtitleError):
                continue
        return None


def read_subtitles(path: Path) -> list[Cue]:
    try:
        if path.stat().st_size > MAX_SUBTITLE_BYTES:
            return []
        data = path.read_bytes()
    except OSError:
        return []
    for encoding in ("utf-8-sig", "utf-16" if data[:2] in (b"\xff\xfe", b"\xfe\xff") else "cp1250",
                     "latin-1"):
        try:
            return parse_srt(data.decode(encoding))
        except UnicodeError:
            continue
    return []


def sidecars(film: Path) -> list[Path]:
    """Subtitle files next to a film that share its name."""

    try:
        return sorted(
            item for item in film.parent.iterdir()
            if item.suffix.lower() in {".srt", ".vtt"}
            and (item.stem == film.stem or item.name.startswith(film.stem + "."))
        )
    except OSError:
        raise SubtitleError(UNAVAILABLE) from None


def polish_sidecar(film: Path) -> Path | None:
    for item in sidecars(film):
        if re.search(r"\.(?:pl|pol)$", item.stem, re.IGNORECASE):
            return item
    for item in sidecars(film):
        if looks_polish(read_subtitles(item)):
            return item
    return None


def source_sidecar(film: Path) -> list[Cue]:
    """Cues of a foreign-language subtitle file, English first."""

    options = sorted(sidecars(film),
                     key=lambda p: not re.search(r"\.(?:en|eng)(?:\.|$)", p.stem, re.IGNORECASE))
    for item in options:
        cues = read_subtitles(item)
        if len(cues) >= 10 and not looks_polish(cues):
            return cues
    return []


def choose_target(film: Path, tag: str = "") -> Path:
    """First free subtitle name: Film.srt, then Film.pl.srt. Never an existing file."""

    names = [f"{film.stem}.{tag}.srt"] if tag else [f"{film.stem}.srt", f"{film.stem}.pl.srt"]
    for name in names:
        candidate = film.with_name(name)
        if not candidate.exists():
            return candidate
    raise SubtitleError("Obok filmu są już pliki z napisami o tych nazwach. Nie nadpisuję ich.")


def describe(film: Path) -> str:
    """Film title and plot for the translator; Kodi .nfo files hold both."""

    lines = [film.parent.name, film.stem]
    nfo = film.with_suffix(".nfo")
    try:
        if nfo.stat().st_size < 200_000:
            content = nfo.read_text(encoding="utf-8", errors="replace")
            for tag in ("title", "plot"):
                match = re.search(rf"<{tag}>(.*?)</{tag}>", content, re.DOTALL)
                if match:
                    lines.append(" ".join(match[1].split())[:1500])
    except OSError:
        pass
    return "\n".join(lines)
