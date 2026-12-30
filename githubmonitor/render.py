"""Discord embeds and plain release text."""

from __future__ import annotations

from datetime import datetime, timezone
from typing import Any, Dict, List, Optional

import discord

from .parsing import render_template, thread_name, trim_changelog


def _published_unix(release: Dict[str, Any]) -> Optional[int]:
    raw = release.get("published_at")
    if not raw or not isinstance(raw, str):
        return None
    try:
        return int(datetime.fromisoformat(raw.replace("Z", "+00:00")).timestamp())
    except ValueError:
        return None


def release_title(release: Dict[str, Any]) -> str:
    name = (release.get("name") or "").strip()
    tag = (release.get("tag_name") or "").strip()
    return name or tag or "Release"


def release_url(release: Dict[str, Any], repo_url: str) -> str:
    url = release.get("html_url")
    if isinstance(url, str) and url:
        return url
    tag = release.get("tag_name") or ""
    return "{}/releases/tag/{}".format(repo_url.rstrip("/"), tag)


def _colour(value: Optional[int], fallback: discord.Colour) -> discord.Colour:
    if isinstance(value, int):
        return discord.Colour(value)
    return fallback


def template_values(
    *,
    owner: str,
    repo: str,
    repo_url: str,
    release: Dict[str, Any],
    changelog: str,
) -> Dict[str, str]:
    tag = str(release.get("tag_name") or "")
    title = release_title(release)
    author = ""
    author_obj = release.get("author")
    if isinstance(author_obj, dict):
        author = str(author_obj.get("login") or "")
    url = release_url(release, repo_url)
    return {
        "name": "{}/{}".format(owner, repo),
        "owner": owner,
        "repo": repo,
        "url": url,
        "project_url": repo_url,
        "tag": tag,
        "title": title,
        "changelog": changelog,
        "author": author,
    }


def plain_release(
    *,
    template: str,
    owner: str,
    repo: str,
    repo_url: str,
    release: Dict[str, Any],
    changelog_limit: int,
    prefix: str = "",
) -> str:
    url = release_url(release, repo_url)
    changelog = trim_changelog(release.get("body"), changelog_limit, url)
    values = template_values(
        owner=owner, repo=repo, repo_url=repo_url, release=release, changelog=changelog
    )
    text = render_template(template, values)
    if prefix:
        text = prefix + text
    return text


def release_embed(
    *,
    owner: str,
    repo: str,
    repo_url: str,
    release: Dict[str, Any],
    changelog_limit: int,
    colour: discord.Colour,
    notice: str = "",
) -> discord.Embed:
    url = release_url(release, repo_url)
    title = release_title(release)
    tag = str(release.get("tag_name") or "")
    changelog = trim_changelog(release.get("body"), min(changelog_limit, 3500), url)
    embed = discord.Embed(title=title[:256], url=url, description=changelog[:4096], colour=colour)
    embed.set_author(
        name="{}/{}".format(owner, repo)[:256],
        url=repo_url,
        icon_url="https://github.githubassets.com/favicons/favicon.png",
    )
    author_obj = release.get("author") if isinstance(release.get("author"), dict) else {}
    login = author_obj.get("login") if isinstance(author_obj, dict) else None
    when = _published_unix(release)
    footer_bits = [bit for bit in (tag, str(login) if login else "", "pre-release" if release.get("prerelease") else "") if bit]
    embed.set_footer(text=" · ".join(footer_bits)[:2048] or "GitHub release")
    if when:
        embed.timestamp = datetime.fromtimestamp(when, tz=timezone.utc)
    if notice:
        embed.add_field(name="Note", value=notice[:1024], inline=False)
    assets = release.get("assets")
    if isinstance(assets, list) and assets:
        lines: List[str] = []
        for asset in assets[:5]:
            if not isinstance(asset, dict):
                continue
            name = str(asset.get("name") or "asset")
            asset_url = str(asset.get("browser_download_url") or "")
            if asset_url:
                lines.append("[{}]({})".format(name[:80], asset_url))
            else:
                lines.append(name[:80])
        extra = len(assets) - len(lines)
        if extra > 0:
            lines.append("+{} more".format(extra))
        if lines:
            embed.add_field(name="Downloads", value="\n".join(lines)[:1024], inline=False)
    return embed


def project_embed(
    *,
    owner: str,
    repo: str,
    repo_url: str,
    description: str,
    colour: discord.Colour,
    forum_mode: str,
    latest: Optional[Dict[str, Any]] = None,
    changelog_limit: int = 800,
) -> discord.Embed:
    about = (description or "No description on GitHub.").strip()
    if len(about) > 500:
        about = about[:499].rstrip() + "…"
    embed = discord.Embed(
        title="{}/{}".format(owner, repo)[:256],
        url=repo_url,
        description=about,
        colour=colour,
    )
    embed.set_author(name="GitHub release feed", icon_url="https://github.githubassets.com/favicons/favicon.png")
    if forum_mode == "edit":
        how = "This post is updated to the latest release. A message in the thread still pings activity."
    elif forum_mode == "newpost":
        how = "Each release also opens its own forum post. This thread is the project hub."
    else:
        how = "New releases are posted as messages in this thread."
    embed.add_field(name="How updates land", value=how, inline=False)
    if latest and not latest.get("draft"):
        url = release_url(latest, repo_url)
        changelog = trim_changelog(latest.get("body"), min(changelog_limit, 800), url)
        embed.add_field(
            name="Latest · {}".format(release_title(latest))[:256],
            value=changelog[:1024],
            inline=False,
        )
    return embed


def embed_content_line(owner: str, repo: str, url: str) -> str:
    return "There's a new release for [{name}]({url})".format(
        name="{}/{}".format(owner, repo), url=url
    )


def activity_line(owner: str, repo: str, repo_url: str, tag: str, release_url: str) -> str:
    label = tag or "release"
    return "New release activity for [{name}]({repo_url}): [**{label}**]({release_url})".format(
        name="{}/{}".format(owner, repo),
        repo_url=repo_url,
        label=label,
        release_url=release_url,
    )


def forum_thread_title(owner: str, repo: str, tag: Optional[str] = None) -> str:
    return thread_name(owner, repo, tag)
