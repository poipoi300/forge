"""`forge.seo.toml`: the description, topics and target searches of one GitHub repository."""

from __future__ import annotations

import re
import tomllib
from dataclasses import dataclass
from pathlib import Path

CONFIG_NAME = "forge.seo.toml"

# GitHub's own limits.
MAX_DESCRIPTION = 350
MAX_TOPICS = 20
MAX_TOPIC_LENGTH = 50
# GitHub allows 30 search requests a minute, and every snapshot spends one per search.
MAX_SEARCHES = 10

_KEYS = frozenset({"schema", "repo", "description", "topics", "searches"})
_REPO = re.compile(r"[A-Za-z0-9-]+/[A-Za-z0-9._-]+")
_TOPIC = re.compile(r"[a-z0-9][a-z0-9-]*")
_WORD = re.compile(r"[^\W_]+")


class SeoError(Exception):
    """The command cannot continue; the message says what to fix."""


class RateLimited(SeoError):
    """GitHub refused the request until its limit refills."""


@dataclass(frozen=True)
class SeoConfig:
    repo: str
    description: str
    topics: tuple[str, ...]
    searches: tuple[str, ...]


def words(text: str) -> set[str]:
    return set(_WORD.findall(text.lower()))


def missing_words(config: SeoConfig, search: str) -> list[str]:
    """Words of `search` in none of the fields GitHub's default repository search reads."""
    name = config.repo.partition("/")[2]
    return sorted(words(search) - words(" ".join((name, config.description, *config.topics))))


def _strings(raw: dict[str, object], key: str, path: Path) -> tuple[str, ...]:
    value = raw.get(key)
    if not isinstance(value, list) or not value or not all(isinstance(item, str) and item.strip() for item in value):
        raise SeoError(f"{path}: {key} must be a non-empty list of strings")
    if len(set(value)) != len(value):
        raise SeoError(f"{path}: {key} lists an entry twice")
    return tuple(value)


def load(path: Path) -> SeoConfig:
    """Read a config from a file, or from the project directory holding `forge.seo.toml`."""
    path = path / CONFIG_NAME if path.is_dir() else path
    try:
        raw: dict[str, object] = tomllib.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError as e:
        raise SeoError(f"{path} does not exist") from e
    except (OSError, tomllib.TOMLDecodeError, UnicodeDecodeError) as e:
        raise SeoError(f"{path}: {e}") from e
    if unknown := sorted(raw.keys() - _KEYS):
        raise SeoError(f"{path}: unknown keys: {', '.join(unknown)}")
    if raw.get("schema") != 1:
        raise SeoError(f"{path}: schema must be 1")
    repo, description = raw.get("repo"), raw.get("description")
    if not isinstance(repo, str) or not _REPO.fullmatch(repo):
        raise SeoError(f"{path}: repo must be written owner/name")
    if not isinstance(description, str) or not description.strip() or len(description) > MAX_DESCRIPTION:
        raise SeoError(f"{path}: description must be 1 to {MAX_DESCRIPTION} characters")
    topics, searches = _strings(raw, "topics", path), _strings(raw, "searches", path)
    if len(topics) > MAX_TOPICS:
        raise SeoError(f"{path}: GitHub allows {MAX_TOPICS} topics, found {len(topics)}")
    if bad := [topic for topic in topics if len(topic) > MAX_TOPIC_LENGTH or not _TOPIC.fullmatch(topic)]:
        raise SeoError(f"{path}: topics take lowercase letters, digits and hyphens, up to 50: {', '.join(bad)}")
    if len(searches) > MAX_SEARCHES:
        raise SeoError(f"{path}: at most {MAX_SEARCHES} searches, found {len(searches)}")
    config = SeoConfig(repo, description, topics, searches)
    for search in searches:
        if missing := missing_words(config, search):
            raise SeoError(
                f"{path}: search {search!r} cannot find the repository: "
                f"{', '.join(missing)} is not in its name, description or topics"
            )
    return config
