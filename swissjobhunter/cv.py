"""
CV storage — named CV profiles kept as files under DATA_DIR/users/<user id>/cvs.

Each user has their own folder; every function takes the user id and never
looks outside that folder (profile names are slugs, so they cannot contain a
path). A profile is `<name>.txt`, `<name>.md` or `<name>.pdf`. Claude saves one
with the save_cv tool (from a CV attached to the conversation), or you can drop
files into the user's folder in the data volume yourself. Several profiles let you search in more than
one direction, e.g. `backend` and `data-engineering`, each matched against its
own CV.
"""
from __future__ import annotations

import re
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Optional

from .config import settings

DEFAULT_CV_NAME = "default"
_SUFFIXES = (".txt", ".md", ".pdf")
_NAME_RE = re.compile(r"^[a-z0-9][a-z0-9_-]{0,63}$")


class CVError(ValueError):
    """Raised for an unknown, unreadable or invalid CV profile."""


@dataclass
class CVInfo:
    name: str
    file: str
    chars: int
    modified: str


def normalize_name(name: Optional[str]) -> str:
    """Profile names are lower-case slugs: letters, digits, '-' and '_'."""
    raw = (name or "").strip().lower() or DEFAULT_CV_NAME
    slug = re.sub(r"[^a-z0-9_-]+", "-", raw).strip("-")
    if not _NAME_RE.match(slug):
        raise CVError(f"Invalid CV name {name!r}: use letters, digits, '-' or '_'.")
    return slug


def _path_for(user_id: int, name: str) -> Optional[Path]:
    for suffix in _SUFFIXES:
        path = settings.cv_dir(user_id) / f"{name}{suffix}"
        if path.is_file():
            return path
    return None


def _read(path: Path) -> str:
    if path.suffix == ".pdf":
        from pypdf import PdfReader

        text = "\n".join(page.extract_text() or "" for page in PdfReader(path).pages)
    else:
        text = path.read_text(encoding="utf-8")
    text = text.strip()
    if not text:
        raise CVError(
            f"{path.name} contains no extractable text (a scanned PDF?). "
            "Save the CV as text with save_cv instead."
        )
    return text


def save_cv(user_id: int, text: str, name: Optional[str] = None) -> CVInfo:
    """Store CV text as `<name>.txt`, replacing any existing profile of that name."""
    name = normalize_name(name)
    text = (text or "").strip()
    if len(text) < 50:
        raise CVError("CV text is too short — pass the full CV as plain text.")
    cv_dir = settings.cv_dir(user_id)
    cv_dir.mkdir(parents=True, exist_ok=True)
    for suffix in _SUFFIXES:  # one file per profile name
        (cv_dir / f"{name}{suffix}").unlink(missing_ok=True)
    path = cv_dir / f"{name}.txt"
    path.write_text(text, encoding="utf-8")
    return _info(name, path, text)


def load_cv(user_id: int, name: Optional[str] = None) -> tuple[str, str]:
    """Return (name, text) of one of the user's saved CV profiles."""
    name = normalize_name(name)
    path = _path_for(user_id, name)
    if path is None:
        available = ", ".join(i.name for i in list_cvs(user_id)) or "none"
        raise CVError(
            f"No saved CV named {name!r} (available: {available}). "
            "Save one with save_cv, or pass cv_text directly."
        )
    return name, _read(path)


def list_cvs(user_id: int) -> list[CVInfo]:
    cv_dir = settings.cv_dir(user_id)
    if not cv_dir.is_dir():
        return []
    infos = []
    for path in sorted(cv_dir.iterdir()):
        if path.suffix not in _SUFFIXES or not _NAME_RE.match(path.stem):
            continue
        try:
            text = _read(path)
        except Exception:
            text = ""
        infos.append(_info(path.stem, path, text))
    return infos


def resolve_cv(user_id: int, cv_text: Optional[str], cv_name: Optional[str]) -> tuple[Optional[str], str]:
    """
    Pick the CV a tool call refers to.

    Inline `cv_text` wins (name returned as None, since it is not saved);
    otherwise the named profile, defaulting to "default".
    """
    if cv_text and cv_text.strip():
        if len(cv_text.strip()) < 50:
            raise CVError("cv_text is too short — pass the full CV as plain text.")
        return None, cv_text.strip()
    return load_cv(user_id, cv_name)


def _info(name: str, path: Path, text: str) -> CVInfo:
    return CVInfo(
        name=name,
        file=path.name,
        chars=len(text),
        modified=datetime.fromtimestamp(path.stat().st_mtime).isoformat(timespec="seconds"),
    )
