"""Find installed graphical apps from their .desktop files (what a launcher does)."""

from __future__ import annotations

import os
import re
import shutil
from collections.abc import Callable, Iterable, Mapping
from dataclasses import dataclass
from difflib import SequenceMatcher
from pathlib import Path

from mcp_pc_control.textutil import normalize_text

_LOCALE = re.compile(r"^(?P<key>[A-Za-z-]+)\[(?P<lang>[^\]]+)\]$")


@dataclass(frozen=True)
class DesktopEntry:
    desktop_id: str  # what gtk-launch expects, e.g. "org.gnome.Nautilus"
    name: str
    path: Path
    names: tuple[str, ...]  # every localized Name / GenericName
    keywords: tuple[str, ...]


def default_dirs(home: Path, env: Mapping[str, str] | None = None) -> list[Path]:
    """``applications`` folders, user first (a user entry overrides a system one)."""
    env = os.environ if env is None else env
    data_home = Path(env.get("XDG_DATA_HOME") or home / ".local/share")
    raw_dirs = env.get("XDG_DATA_DIRS") or "/usr/local/share:/usr/share"
    data_dirs = [Path(p) for p in raw_dirs.split(":") if p]
    flatpak = [home / ".local/share/flatpak/exports/share", Path("/var/lib/flatpak/exports/share")]
    ordered: list[Path] = []
    for base in (data_home, *flatpak, *data_dirs):
        folder = base / "applications"
        if folder not in ordered:
            ordered.append(folder)
    return ordered


def _is_true(value: str | None) -> bool:
    return (value or "").strip().lower() == "true"


def parse_desktop_file(
    path: Path, root: Path, which: Callable[[str], str | None] = shutil.which
) -> DesktopEntry | None:
    """Return the entry for a launchable app, or None (hidden, not an app, broken...)."""
    try:
        text = path.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return None

    fields: dict[str, str] = {}
    localized: dict[str, list[str]] = {"Name": [], "GenericName": [], "Keywords": []}
    in_entry = False
    for line in text.splitlines():
        line = line.strip()
        if line.startswith("["):
            if in_entry:
                break  # only [Desktop Entry] matters; actions come after it
            in_entry = line == "[Desktop Entry]"
            continue
        if not in_entry or not line or line.startswith("#") or "=" not in line:
            continue
        key, _, value = line.partition("=")
        key, value = key.strip(), value.strip()
        match = _LOCALE.match(key)
        if match:
            lang = match["lang"].lower()
            if match["key"] in localized and lang.split("_")[0] in ("es", "en"):
                localized[match["key"]].append(value)
        else:
            fields[key] = value
            if key in localized:
                localized[key].append(value)

    if fields.get("Type", "Application") != "Application" or not fields.get("Exec"):
        return None
    if _is_true(fields.get("NoDisplay")) or _is_true(fields.get("Hidden")):
        return None
    if _is_true(fields.get("Terminal")):
        return None  # needs a terminal to show up; not a desktop app
    try_exec = fields.get("TryExec")
    if try_exec and which(try_exec) is None:
        return None
    name = fields.get("Name")
    if not name:
        return None

    relative = path.relative_to(root).with_suffix("")
    desktop_id = str(relative).replace(os.sep, "-")
    names = tuple(dict.fromkeys([*localized["Name"], *localized["GenericName"]]))
    keywords = tuple(
        k.strip() for value in localized["Keywords"] for k in value.split(";") if k.strip()
    )
    return DesktopEntry(desktop_id, name, path, names, keywords)


def load_entries(
    dirs: Iterable[Path], which: Callable[[str], str | None] = shutil.which
) -> list[DesktopEntry]:
    seen: dict[str, DesktopEntry] = {}
    for root in dirs:
        if not root.is_dir():
            continue
        for path in sorted(root.rglob("*.desktop")):
            entry = parse_desktop_file(path, root, which)
            if entry is not None:
                seen.setdefault(entry.desktop_id, entry)  # earlier dirs win
    return list(seen.values())


def _fuzzy_score(query: str, names: tuple[str, ...]) -> int:
    """Return a 1..35 similarity score for slight phonetic/spelling variations, or 0."""
    compact_q = query.replace(" ", "")
    if len(compact_q) < 3:
        return 0
    best_ratio = 0.0
    for raw in names:
        name = normalize_text(raw)
        candidates = [name, name.replace(" ", ""), *(w for w in name.split() if len(w) >= 3)]
        for cand in candidates:
            ratio = SequenceMatcher(None, compact_q, cand.replace(" ", "")).ratio()
            if ratio > best_ratio:
                best_ratio = ratio
    if best_ratio < 0.72:
        return 0
    return max(1, min(35, round(best_ratio * 35)))


def _score(entry: DesktopEntry, query: str, tokens: list[str]) -> int:
    best = 0
    all_names = (entry.name, *entry.names)
    for raw in all_names:
        name = normalize_text(raw)
        if name == query:
            best = max(best, 100)
        elif name.startswith(query):
            best = max(best, 80)
        elif all(token in name for token in tokens):
            best = max(best, 60)
    if best == 0:
        pool = " ".join(normalize_text(k) for k in entry.keywords)
        if pool and all(token in pool for token in tokens):
            best = 40
    if best == 0:
        best = _fuzzy_score(query, all_names)
    return best


def rank_apps(
    query: str,
    dirs: Iterable[Path],
    which: Callable[[str], str | None] = shutil.which,
) -> list[tuple[DesktopEntry, int]]:
    """(entry, score) pairs matching *query*, best first. Equal top scores are ambiguous."""
    folded = normalize_text(query).strip()
    tokens = folded.split()
    if not tokens:
        return []
    scored = [(entry, _score(entry, folded, tokens)) for entry in load_entries(dirs, which)]
    matches = [(entry, score) for entry, score in scored if score > 0]
    matches.sort(key=lambda pair: (-pair[1], len(pair[0].name), pair[0].name.casefold()))
    return matches
