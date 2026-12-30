"""Pure helpers for GitHubMonitor. No Discord or Red imports."""

from __future__ import annotations

import re
from typing import Dict, List, Mapping, Optional, Sequence, Tuple

SCHEMA = 2
CONFIG_ID = 1196571983
DEFAULT_POLL = 86400
MIN_POLL = 60
MAX_POLL = 604800
OLD_DEFAULT_POLL = 180
DEFAULT_CHANGELOG = 1500
MAX_CHANGELOG = 3500
MIN_CHANGELOG = 100
SEEN_LIMIT = 50
MAX_BURST = 3
LOG_NAME = "red.redcogtesting.githubmonitor"

DELIVERIES = ("forum", "channel", "both")
FORUM_MODES = ("thread", "edit", "newpost")

DEFAULT_TEMPLATE = (
    "There's a new release for [{name}]({url})\n"
    "**{tag}** — {title}\n"
    "Changelog:\n"
    "{changelog}"
)

_GH_URL = re.compile(
    r"(?:https?://)?(?:www\.)?github\.com/([A-Za-z0-9_.-]+)/([A-Za-z0-9_.-]+)",
    re.IGNORECASE,
)
_GH_SLUG = re.compile(
    r"^(@me|[A-Za-z0-9_.-]+)/([A-Za-z0-9_.-]+)$",
    re.IGNORECASE,
)

DATA_STATEMENT = (
    "This cog stores the Discord user ID of who added each watched repository and of users who "
    "link a GitHub login. Optional GitHub personal access tokens (bot-wide, per server, or per "
    "user) are stored in Red's config so the bot can read private repositories and use a higher "
    "API rate limit. Release bodies are not kept after they are posted. A pending watch request "
    "stores the Discord user ID of who asked until staff act on it. Use [p]mydata forgetme "
    "to delete the calling user's link, token, attribution, and pending requests."
)


def strip_git(name: str) -> str:
    if name.lower().endswith(".git"):
        return name[:-4]
    return name


def parse_repo(text: str) -> Optional[Tuple[str, str]]:
    """Return (owner, repo) from a slug or GitHub URL. Owner may be ``@me``."""
    raw = text.strip().strip("<>").strip()
    if not raw:
        return None
    slug = _GH_SLUG.match(raw)
    if slug:
        return slug.group(1), strip_git(slug.group(2))
    match = _GH_URL.search(raw)
    if match:
        return match.group(1), strip_git(match.group(2))
    return None


def project_key(owner: str, repo: str) -> str:
    return "{}/{}".format(owner, repo).lower()


class _SafeFormat(dict):
    def __missing__(self, key: str) -> str:
        return "{" + key + "}"


def render_template(template: str, values: Mapping[str, str]) -> str:
    try:
        return str(template).format_map(_SafeFormat(values))
    except (ValueError, IndexError):
        return DEFAULT_TEMPLATE.format_map(_SafeFormat(values))


def trim_changelog(body: Optional[str], limit: int, url: str) -> str:
    text = (body or "").replace("\r\n", "\n").strip()
    if not text:
        return "No changelog was provided."
    limit = max(MIN_CHANGELOG, min(int(limit or DEFAULT_CHANGELOG), MAX_CHANGELOG))
    if len(text) <= limit:
        return text
    clipped = text[: limit - 1].rstrip()
    # Don't cut in the middle of a markdown link if we can help it.
    newline = clipped.rfind("\n")
    if newline > limit // 2:
        clipped = clipped[:newline].rstrip()
    return "{}\n…\nFull release: {}".format(clipped, url)


def split_message(text: str, limit: int = 2000) -> List[str]:
    text = text.strip()
    if not text:
        return []
    if len(text) <= limit:
        return [text]
    parts: List[str] = []
    current = ""
    for line in text.split("\n"):
        while len(line) > limit:
            if current:
                parts.append(current)
                current = ""
            parts.append(line[:limit])
            line = line[limit:]
        if not line and not current:
            continue
        addition = line if not current else current + "\n" + line
        if len(addition) > limit:
            parts.append(current)
            current = line
        else:
            current = addition
    if current:
        parts.append(current)
    return parts


def release_allowed(
    tag: str,
    title: str,
    *,
    prerelease: bool,
    include_prerelease: bool,
    ignore_words: Sequence[str],
    require_words: Sequence[str],
) -> bool:
    if prerelease and not include_prerelease:
        return False
    haystack = "{} {}".format(tag or "", title or "").lower()
    for word in ignore_words:
        cleaned = (word or "").strip().lower()
        if cleaned and cleaned in haystack:
            return False
    required = [w.strip().lower() for w in require_words if w and w.strip()]
    if required and not any(word in haystack for word in required):
        return False
    return True


def mask_secret(token: Optional[str]) -> str:
    if not token:
        return "not set"
    tail = token[-4:] if len(token) >= 4 else ""
    return "set (…{})".format(tail) if tail else "set"


def normalize_token(raw: str) -> Optional[str]:
    text = raw.strip().strip("`").strip()
    if text.lower().startswith("bearer "):
        text = text[7:].strip()
    if not text or text.lower() == "cancel":
        return None
    if any(ch.isspace() for ch in text) or len(text) < 10 or len(text) > 300:
        return None
    return text


def resolved_settings(guild_data: Mapping[str, object], project: Mapping[str, object]) -> Dict[str, object]:
    """Merge a project over its guild. ``None`` on the project means inherit."""

    def pick(key: str, default: object = None) -> object:
        if key in project and project.get(key) is not None:
            return project.get(key)
        if key in guild_data and guild_data.get(key) is not None:
            return guild_data.get(key)
        return default

    delivery = str(pick("delivery", "forum") or "forum").lower()
    if delivery not in DELIVERIES:
        delivery = "forum"
    forum_mode = str(pick("forum_mode", "thread") or "thread").lower()
    if forum_mode not in FORUM_MODES:
        forum_mode = "thread"
    try:
        limit = int(guild_data.get("changelog_limit") or DEFAULT_CHANGELOG)  # type: ignore[arg-type]
    except (TypeError, ValueError):
        limit = DEFAULT_CHANGELOG
    limit = max(MIN_CHANGELOG, min(limit, MAX_CHANGELOG))
    template = guild_data.get("template") or DEFAULT_TEMPLATE
    if not isinstance(template, str) or not template.strip():
        template = DEFAULT_TEMPLATE
    return {
        "delivery": delivery,
        "forum_mode": forum_mode,
        "embeds": bool(pick("embeds", True)),
        "text_enabled": bool(guild_data.get("text_enabled")),
        "forum_channel": pick("forum_channel"),
        "text_channel": pick("text_channel"),
        "include_prerelease": bool(pick("include_prerelease", False)),
        "mention_role": pick("mention_role"),
        "color": pick("color"),
        "changelog_limit": limit,
        "template": template,
        "ignore_words": list(guild_data.get("ignore_words") or []),  # type: ignore[arg-type]
        "require_words": list(guild_data.get("require_words") or []),  # type: ignore[arg-type]
        "forum_tag": guild_data.get("forum_tag"),
    }


def format_interval(seconds: int) -> str:
    value = int(seconds)
    if value % 86400 == 0 and value >= 86400:
        days = value // 86400
        return "1 day" if days == 1 else "{} days".format(days)
    if value % 3600 == 0 and value >= 3600:
        hours = value // 3600
        return "1 hour" if hours == 1 else "{} hours".format(hours)
    if value % 60 == 0 and value >= 60:
        minutes = value // 60
        return "1 minute" if minutes == 1 else "{} minutes".format(minutes)
    return "{} seconds".format(value)


_INTERVAL = re.compile(r"^(\d+)\s*([smhd])?$", re.IGNORECASE)


def parse_interval(text: str) -> Optional[int]:
    """Turn ``1d``, ``12h``, ``30m``, ``daily``, or raw seconds into seconds."""
    cleaned = text.strip().lower()
    if cleaned in {"day", "daily"}:
        return 86400
    if cleaned == "week":
        return 604800
    match = _INTERVAL.fullmatch(cleaned)
    if match is None:
        return None
    amount = int(match.group(1))
    unit = match.group(2) or "s"
    scale = {"s": 1, "m": 60, "h": 3600, "d": 86400}[unit]
    try:
        return amount * scale
    except OverflowError:
        return None


def destinations_for(settings: Mapping[str, object]) -> List[str]:
    delivery = settings.get("delivery")
    dests: List[str] = []
    if delivery in {"forum", "both"} and settings.get("forum_channel"):
        dests.append("forum")
    if (
        delivery in {"channel", "both"}
        and settings.get("text_enabled")
        and settings.get("text_channel")
    ):
        dests.append("channel")
    return dests


def thread_name(owner: str, repo: str, tag: Optional[str] = None) -> str:
    if tag:
        base = "{} {}".format(repo, tag)
    else:
        base = "{}/{}".format(owner, repo)
    base = " ".join(base.replace("\n", " ").split())
    return (base[:100] or "github-release")
