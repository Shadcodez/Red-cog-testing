"""Watch GitHub releases and post them to a forum, a channel, or both.

Staff access uses Red's mod / Manage Guild checks, an optional staff role,
and the Permissions cog (allow rules still work because this cog does not add
a hard ``commands.check`` that would run first).
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
import time
from datetime import datetime, timezone
from typing import Any, Dict, List, Optional, Tuple

import aiohttp
import discord
from redbot.core import Config, commands
from redbot.core.bot import Red
from redbot.core.commands.requires import PermState, PrivilegeLevel
from redbot.core.i18n import Translator, cog_i18n, set_contextual_locales_from_guild
from redbot.core.utils.chat_formatting import box, humanize_list, pagify

from .api import GitHubError, get_releases, get_repo
from .parsing import (
    CONFIG_ID,
    DATA_STATEMENT,
    DEFAULT_CHANGELOG,
    DEFAULT_POLL,
    DEFAULT_TEMPLATE,
    DELIVERIES,
    FORUM_MODES,
    MAX_BURST,
    MAX_CHANGELOG,
    MAX_POLL,
    MIN_CHANGELOG,
    MIN_POLL,
    OLD_DEFAULT_POLL,
    SCHEMA,
    SEEN_LIMIT,
    destinations_for,
    format_interval,
    mask_secret,
    normalize_token,
    parse_interval,
    parse_repo,
    project_key,
    release_allowed,
    resolved_settings,
)
from .render import (
    activity_line,
    embed_content_line,
    forum_thread_title,
    plain_release,
    project_embed,
    release_embed,
    release_title,
    release_url,
)

_ = Translator("GitHubMonitor", __file__)
log = logging.getLogger("red.redcogtesting.githubmonitor")


def _now() -> float:
    return time.time()


def _release_sort_key(release: Dict[str, Any]) -> float:
    raw = release.get("published_at") or ""
    try:
        return datetime.fromisoformat(str(raw).replace("Z", "+00:00")).timestamp()
    except ValueError:
        return 0.0


class AddFlags(commands.FlagConverter, case_insensitive=True):
    announce: bool = commands.flag(name="announce", default=False, description="Post the current latest release now")
    prerelease: Optional[bool] = commands.flag(name="prerelease", default=None, description="Include GitHub pre-releases")


class RemoveFlags(commands.FlagConverter, case_insensitive=True):
    deletepost: bool = commands.flag(name="deletepost", default=False, description="Delete the forum post too")


CHECK_EMOJI = "\N{WHITE HEAVY CHECK MARK}"
DENY_EMOJI = "\N{CROSS MARK}"


@cog_i18n(_)
class GitHubMonitor(commands.Cog):
    """Post GitHub releases into a forum thread, a regular channel, or both."""

    __author__ = "Shadow6six"
    __version__ = "1.4.1"
    __red_end_user_data_statement__ = DATA_STATEMENT

    def __init__(self, bot: Red) -> None:
        self.bot = bot
        self.config = Config.get_conf(self, identifier=CONFIG_ID, force_registration=True)
        self.config.register_global(
            schema=SCHEMA,
            token=None,
            poll_seconds=DEFAULT_POLL,
        )
        self.config.register_guild(
            staff_role=None,
            mention_role=None,
            token=None,
            embeds=True,
            delivery="forum",
            forum_channel=None,
            forum_tag=None,
            text_channel=None,
            text_enabled=False,
            forum_mode="edit",
            include_prerelease=False,
            changelog_limit=DEFAULT_CHANGELOG,
            template=None,
            color=None,
            ignore_words=[],
            require_words=[],
            projects={},
            request_channel=None,
            watch_requests={},
        )
        self.config.register_user(github_login=None, token=None)
        self._session: Optional[aiohttp.ClientSession] = None
        self._task: Optional[asyncio.Task] = None
        self._rate_limited_until = 0.0
        self._locks: Dict[int, asyncio.Lock] = {}

    async def cog_load(self) -> None:
        self._session = aiohttp.ClientSession()
        await self._drop_stored_licenses()
        await self._apply_poll_default()
        self.bot.add_permissions_hook(self._permissions_hook)
        self._task = asyncio.create_task(self._poll_loop(), name="githubmonitor.poll")

    async def _drop_stored_licenses(self) -> None:
        """Delete license values left in config from before that gate was removed."""
        raw = await self.config.all()
        guilds = await self.config.all_guilds()
        names = ("premium", "premium_expires", "license_key")
        dirty = "licenses" in raw or "premium_required" in raw
        if not dirty:
            dirty = any(any(name in data for name in names) for data in guilds.values())
        if not dirty:
            if int(raw.get("schema") or 0) < SCHEMA:
                await self.config.schema.set(SCHEMA)
            return
        await self.config.licenses.clear()
        await self.config.premium_required.clear()
        for guild_id, data in guilds.items():
            if not any(name in data for name in names):
                continue
            group = self.config.guild_from_id(int(guild_id))
            await group.premium.clear()
            await group.premium_expires.clear()
            await group.license_key.clear()
        await self.config.schema.set(SCHEMA)

    async def _apply_poll_default(self) -> None:
        """Move installs still on the old 3-minute default to once a day."""
        raw = await self.config.poll_seconds()
        try:
            current = int(raw)
        except (TypeError, ValueError):
            await self.config.poll_seconds.set(DEFAULT_POLL)
            return
        if current == OLD_DEFAULT_POLL:
            await self.config.poll_seconds.set(DEFAULT_POLL)

    def cog_unload(self) -> None:
        with contextlib.suppress(Exception):
            self.bot.remove_permissions_hook(self._permissions_hook)
        if self._task is not None:
            self._task.cancel()
        session = self._session
        if session is not None and not session.closed:
            with contextlib.suppress(RuntimeError):
                asyncio.get_running_loop().create_task(session.close())

    async def red_delete_data_for_user(
        self,
        *,
        requester: str,
        user_id: int,
    ) -> None:
        all_guilds = await self.config.all_guilds()
        for guild_id, data in all_guilds.items():
            projects = dict(data.get("projects") or {})
            changed = False
            for project in projects.values():
                if not isinstance(project, dict):
                    continue
                if project.get("added_by") == user_id:
                    project["added_by"] = None
                    if project.get("token_source") == "user":
                        project["token_source"] = "auto"
                        project["last_error"] = _(
                            "The user whose token covered this private repository deleted their data."
                        )
                    changed = True
            if changed:
                await self.config.guild_from_id(int(guild_id)).projects.set(projects)
            requests = dict(data.get("watch_requests") or {})
            kept = {
                message_id: record
                for message_id, record in requests.items()
                if not (isinstance(record, dict) and record.get("requester_id") == user_id)
            }
            if len(kept) != len(requests):
                await self.config.guild_from_id(int(guild_id)).watch_requests.set(kept)
        await self.config.user_from_id(user_id).clear()

    def format_help_for_context(self, ctx: commands.Context) -> str:
        pre = super().format_help_for_context(ctx)
        return "{}\n\nAuthor: {}\nVersion: {}".format(pre, self.__author__, self.__version__)

    def _lock(self, guild_id: int) -> asyncio.Lock:
        lock = self._locks.get(guild_id)
        if lock is None:
            lock = asyncio.Lock()
            self._locks[guild_id] = lock
        return lock

    async def _permissions_hook(self, ctx: commands.Context) -> Optional[bool]:
        try:
            return await self._staff_hook(ctx)
        except Exception:
            log.exception("GitHubMonitor permissions hook failed")
            return None

    async def _staff_hook(self, ctx: commands.Context) -> Optional[bool]:
        """Let the configured staff role run mod-level commands.

        Explicit Permissions-cog denies are left for Red to enforce. Admin and
        owner commands are not opened by the staff role; an allow rule still can.
        """
        command = ctx.command
        guild = ctx.guild
        if command is None or guild is None or command.cog is not self:
            return None
        requires = getattr(command, "requires", None)
        level = getattr(requires, "privilege_level", PrivilegeLevel.NONE)
        if level >= PrivilegeLevel.ADMIN:
            return None
        models: List[int] = [guild.id, ctx.author.id]
        channel = ctx.channel
        if channel is not None:
            models.append(channel.id)
            parent_id = getattr(channel, "parent_id", None)
            category_id = getattr(channel, "category_id", None)
            if parent_id:
                models.append(int(parent_id))
            if category_id:
                models.append(int(category_id))
        if isinstance(ctx.author, discord.Member):
            models.extend(role.id for role in ctx.author.roles)
        if self._has_explicit_deny(requires, models, guild.id) or self._has_explicit_deny(
            getattr(self, "requires", None), models, guild.id
        ):
            return None
        staff_id = await self.config.guild(guild).staff_role()
        if not staff_id or not isinstance(ctx.author, discord.Member):
            return None
        if ctx.author.get_role(int(staff_id)):
            return True
        return None

    @staticmethod
    def _has_explicit_deny(requires: Any, models: List[int], guild_id: int) -> bool:
        if requires is None:
            return False
        for model in models:
            with contextlib.suppress(Exception):
                if requires.get_rule(model, guild_id) is PermState.ACTIVE_DENY:
                    return True
        return False

    def _session_or_raise(self) -> aiohttp.ClientSession:
        if self._session is None or self._session.closed:
            raise GitHubError(0, "The GitHub client is not ready yet. Try again in a moment.")
        return self._session

    async def _token_chain(
        self,
        guild: discord.Guild,
        project: Optional[Dict[str, Any]],
        *,
        include_user: bool,
        user_id: Optional[int] = None,
    ) -> List[Tuple[str, Optional[str]]]:
        chain: List[Tuple[str, Optional[str]]] = []
        seen = set()

        def push(source: str, token: Optional[str]) -> None:
            marker = token or ""
            if marker in seen and source != "public":
                return
            if source == "public":
                if "public" in seen:
                    return
                seen.add("public")
            else:
                if not token or token in seen:
                    return
                seen.add(token)
            chain.append((source, token))

        push("guild", await self.config.guild(guild).token())
        push("global", await self.config.token())
        push("public", None)
        if include_user:
            uid = user_id
            if uid is None and project is not None:
                uid = project.get("added_by")
            if uid:
                push("user", await self.config.user_from_id(int(uid)).token())
        return chain

    async def _call_github(
        self,
        guild: discord.Guild,
        project: Optional[Dict[str, Any]],
        caller: Any,
        *,
        include_user: bool,
        user_id: Optional[int] = None,
    ) -> Tuple[str, Any]:
        last: Optional[GitHubError] = None
        for source, token in await self._token_chain(
            guild, project, include_user=include_user, user_id=user_id
        ):
            try:
                result = await caller(token)
            except GitHubError as exc:
                last = exc
                if exc.retry_after:
                    self._rate_limited_until = _now() + float(exc.retry_after)
                    raise
                if exc.status in {401, 403, 404}:
                    continue
                raise
            else:
                return source, result
        if last is not None:
            raise last
        raise GitHubError(404, "Repository not found.")

    async def _fetch_repo(
        self,
        guild: discord.Guild,
        owner: str,
        repo: str,
        *,
        user_id: Optional[int],
        include_user: bool,
    ) -> Tuple[str, Dict[str, Any]]:
        session = self._session_or_raise()

        async def caller(token: Optional[str]) -> Dict[str, Any]:
            return await get_repo(session, owner, repo, token=token)

        return await self._call_github(
            guild, None, caller, include_user=include_user, user_id=user_id
        )

    async def _fetch_releases(
        self,
        guild: discord.Guild,
        project: Dict[str, Any],
        *,
        etag: Optional[str],
        ignore_etag: bool,
    ) -> Tuple[Optional[str], Optional[List[Dict[str, Any]]]]:
        session = self._session_or_raise()
        owner = str(project["owner"])
        repo = str(project["repo"])
        include_user = project.get("token_source") == "user"

        async def caller(token: Optional[str]) -> Tuple[Optional[str], Optional[List[Dict[str, Any]]]]:
            return await get_releases(
                session,
                owner,
                repo,
                token=token,
                etag=None if ignore_etag else etag,
            )

        _source, result = await self._call_github(
            guild, project, caller, include_user=include_user, user_id=project.get("added_by")
        )
        return result

    def _blank_project(
        self,
        data: Dict[str, Any],
        *,
        added_by: int,
        token_source: str,
        include_prerelease: Optional[bool],
    ) -> Dict[str, Any]:
        owner_obj = data.get("owner") if isinstance(data.get("owner"), dict) else {}
        owner = str(owner_obj.get("login") or "")
        repo = str(data.get("name") or "")
        return {
            "owner": owner,
            "repo": repo,
            "repo_id": data.get("id"),
            "description": str(data.get("description") or "")[:500],
            "html_url": str(data.get("html_url") or "https://github.com/{}/{}".format(owner, repo)),
            "private": bool(data.get("private")),
            "added_by": added_by,
            "added_at": _now(),
            "enabled": True,
            "thread_id": None,
            "last_release_id": None,
            "last_tag": None,
            "last_published": None,
            "seen_ids": [],
            "partial": {},
            "etag": None,
            "token_source": token_source,
            "delivery": None,
            "embeds": None,
            "forum_mode": None,
            "forum_channel": None,
            "text_channel": None,
            "include_prerelease": include_prerelease,
            "last_error": None,
            "last_checked": None,
        }

    async def _colour(self, channel: discord.abc.Messageable, settings: Dict[str, Any]) -> discord.Colour:
        custom = settings.get("color")
        if isinstance(custom, int):
            return discord.Colour(custom)
        with contextlib.suppress(Exception):
            return await self.bot.get_embed_colour(channel)  # type: ignore[arg-type]
        return discord.Colour(0x238636)

    def _role(self, guild: discord.Guild, role_id: Any) -> Optional[discord.Role]:
        if not role_id:
            return None
        role = guild.get_role(int(role_id))
        if role is None or role.is_default():
            return None
        return role

    def _forum(self, guild: discord.Guild, channel_id: Any) -> Optional[discord.ForumChannel]:
        if not channel_id:
            return None
        channel = guild.get_channel(int(channel_id))
        if isinstance(channel, discord.ForumChannel):
            return channel
        return None

    def _text(self, guild: discord.Guild, channel_id: Any) -> Optional[discord.abc.Messageable]:
        if not channel_id:
            return None
        channel = guild.get_channel(int(channel_id))
        if channel is None:
            channel = guild.get_thread(int(channel_id))
        if isinstance(channel, (discord.TextChannel, discord.Thread)):
            return channel
        return None

    async def _thread(self, guild: discord.Guild, thread_id: Any) -> Optional[discord.Thread]:
        if not thread_id:
            return None
        thread = guild.get_thread(int(thread_id))
        if thread is None:
            with contextlib.suppress(discord.HTTPException):
                fetched = await guild.fetch_channel(int(thread_id))
                if isinstance(fetched, discord.Thread):
                    thread = fetched
        return thread if isinstance(thread, discord.Thread) else None

    async def _prepare_thread(self, thread: discord.Thread) -> None:
        if thread.locked:
            raise RuntimeError("The forum thread is locked.")
        if thread.archived:
            with contextlib.suppress(discord.HTTPException):
                await thread.edit(archived=False)

    async def _open_forum_post(
        self,
        forum: discord.ForumChannel,
        *,
        name: str,
        content: str,
        embed: Optional[discord.Embed],
        tag_id: Any,
    ) -> discord.Thread:
        me = forum.guild.me
        if me is None or not forum.permissions_for(me).send_messages:
            raise RuntimeError("I need Send Messages in that forum.")
        if embed is not None and not forum.permissions_for(me).embed_links:
            raise RuntimeError("I need Embed Links in that forum.")
        applied = None
        if tag_id:
            tag = discord.utils.get(forum.available_tags, id=int(tag_id))
            if tag is not None:
                applied = [tag]
        flags = getattr(forum, "flags", None)
        if applied is None and flags is not None and getattr(flags, "require_tag", False):
            raise RuntimeError("That forum requires a tag. Set one with [p]ghmon forum tag.")
        kwargs: Dict[str, Any] = {
            "name": name[:100],
            "content": (content or "GitHub release feed")[:2000],
            "allowed_mentions": discord.AllowedMentions.none(),
        }
        if embed is not None:
            kwargs["embed"] = embed
        if applied is not None:
            kwargs["applied_tags"] = applied
        last_error: Optional[BaseException] = None
        for duration in (10080, 4320, 1440, None):
            attempt = dict(kwargs)
            if duration is not None:
                attempt["auto_archive_duration"] = duration
            try:
                created = await forum.create_thread(**attempt)
            except discord.HTTPException as exc:
                last_error = exc
                continue
            thread = getattr(created, "thread", created)
            if isinstance(thread, discord.Thread):
                return thread
            raise RuntimeError("Discord did not return a forum thread.")
        raise RuntimeError(
            "I couldn't create the forum post{}. Check the forum's post permissions and tags.".format(
                " ({})".format(last_error) if last_error else ""
            )
        )

    async def _edit_starter(
        self, thread: discord.Thread, *, content: str, embed: Optional[discord.Embed]
    ) -> bool:
        try:
            message = await thread.fetch_message(thread.id)
        except discord.HTTPException:
            return False
        try:
            await message.edit(
                content=(content or None),
                embeds=[embed] if embed is not None else [],
                allowed_mentions=discord.AllowedMentions.none(),
            )
        except discord.HTTPException:
            return False
        return True

    async def _send_chunks(
        self,
        target: discord.abc.Messageable,
        content: str,
        *,
        embed: Optional[discord.Embed],
        role: Optional[discord.Role],
    ) -> None:
        allowed = discord.AllowedMentions.none()
        text = content.strip()
        if role is not None:
            text = "{}\n{}".format(role.mention, text).strip() if text else role.mention
            allowed = discord.AllowedMentions(everyone=False, users=False, roles=[role])
        chunks = [text] if text else []
        if len(text) > 2000:
            from .parsing import split_message

            chunks = split_message(text, 2000)
        if not chunks and embed is None:
            return
        if not chunks:
            chunks = [""]
        first = True
        for chunk in chunks:
            kwargs: Dict[str, Any] = {
                "allowed_mentions": allowed if first else discord.AllowedMentions.none()
            }
            if chunk:
                kwargs["content"] = chunk
            if first and embed is not None:
                kwargs["embed"] = embed
            if "content" not in kwargs and "embed" not in kwargs:
                continue
            await target.send(**kwargs)
            first = False

    async def _matching_hub(
        self, forum: discord.ForumChannel, owner: str, repo: str
    ) -> Optional[discord.Thread]:
        title = forum_thread_title(owner, repo).casefold()
        for thread in list(forum.threads):
            if thread.name.casefold() == title:
                return thread
        with contextlib.suppress(discord.HTTPException):
            async for thread in forum.archived_threads(limit=100):
                if thread.name.casefold() == title:
                    return thread
        return None

    async def _ensure_hub(
        self,
        guild: discord.Guild,
        project: Dict[str, Any],
        settings: Dict[str, Any],
        latest: Optional[Dict[str, Any]] = None,
    ) -> Optional[discord.Thread]:
        forum = self._forum(guild, settings.get("forum_channel"))
        if forum is None:
            return None
        thread = await self._thread(guild, project.get("thread_id"))
        if thread is None or thread.parent_id != forum.id:
            thread = await self._matching_hub(forum, str(project["owner"]), str(project["repo"]))
        if thread is not None:
            project["thread_id"] = thread.id
            await self._prepare_thread(thread)
            return thread
        mode = str(settings.get("forum_mode") or "edit")
        colour = await self._colour(forum, settings)
        starter = latest if latest and not latest.get("draft") else None
        if mode == "edit" and starter is not None:
            embed = release_embed(
                owner=project["owner"],
                repo=project["repo"],
                repo_url=project["html_url"],
                release=starter,
                changelog_limit=int(settings.get("changelog_limit") or 1500),
                colour=colour,
            )
            content = release_url(starter, project["html_url"])
        else:
            embed = project_embed(
                owner=project["owner"],
                repo=project["repo"],
                repo_url=project["html_url"],
                description=str(project.get("description") or ""),
                colour=colour,
                forum_mode=mode,
                latest=starter,
            )
            content = project["html_url"]
        thread = await self._open_forum_post(
            forum,
            name=forum_thread_title(project["owner"], project["repo"]),
            content=content,
            embed=embed,
            tag_id=settings.get("forum_tag"),
        )
        project["thread_id"] = thread.id
        return thread

    async def _deliver(
        self,
        guild: discord.Guild,
        guild_data: Dict[str, Any],
        project: Dict[str, Any],
        release: Dict[str, Any],
        *,
        only: Optional[List[str]] = None,
        test: bool = False,
    ) -> Tuple[List[str], Optional[str]]:
        settings = resolved_settings(guild_data, project)
        wanted = destinations_for(settings)
        if only is not None:
            wanted = [dest for dest in wanted if dest in only]
        if not wanted:
            return [], "No forum or enabled release channel is ready for this project."
        done: List[str] = []
        owner = str(project["owner"])
        repo = str(project["repo"])
        repo_url = str(project["html_url"])
        url = release_url(release, repo_url)
        tag = str(release.get("tag_name") or "")
        role = self._role(guild, settings.get("mention_role"))
        mention_on = wanted[0]
        limit = int(settings["changelog_limit"])
        prefix = "**Test.** " if test else ""
        error: Optional[str] = None

        if "forum" in wanted:
            try:
                mode = str(settings["forum_mode"])
                hub = await self._ensure_hub(guild, project, settings, release if mode == "edit" else None)
                if hub is None:
                    raise RuntimeError("The forum channel is missing. Set it again with [p]ghmon forum set.")
                colour = await self._colour(hub, settings)
                embed = release_embed(
                    owner=owner,
                    repo=repo,
                    repo_url=repo_url,
                    release=release,
                    changelog_limit=limit,
                    colour=colour,
                    notice="Test post. GitHub was not modified." if test else "",
                )
                forum_role = role if mention_on == "forum" else None
                if mode == "edit":
                    await self._prepare_thread(hub)
                    edited = await self._edit_starter(hub, content=url, embed=embed)
                    await self._send_chunks(
                        hub,
                        prefix + activity_line(owner, repo, repo_url, tag, url),
                        embed=None if edited else embed,
                        role=forum_role,
                    )
                elif mode == "newpost":
                    forum = self._forum(guild, settings.get("forum_channel"))
                    if forum is None:
                        raise RuntimeError("The forum channel is missing.")
                    created = await self._open_forum_post(
                        forum,
                        name=forum_thread_title(owner, repo, tag),
                        content=prefix + embed_content_line(owner, repo, url),
                        embed=embed,
                        tag_id=settings.get("forum_tag"),
                    )
                    with contextlib.suppress(discord.HTTPException, RuntimeError):
                        await self._prepare_thread(hub)
                        await self._send_chunks(
                            hub,
                            prefix + "New release posted: {}".format(created.jump_url),
                            embed=None,
                            role=forum_role,
                        )
                else:
                    await self._prepare_thread(hub)
                    await self._send_chunks(
                        hub,
                        prefix + embed_content_line(owner, repo, url),
                        embed=embed,
                        role=forum_role,
                    )
                done.append("forum")
            except Exception as exc:
                error = str(exc)[:300]
                log.warning("Forum delivery failed for %s/%s: %s", owner, repo, exc)

        if "channel" in wanted:
            try:
                target = self._text(guild, settings.get("text_channel"))
                if target is None:
                    raise RuntimeError("The release channel is missing. Set it again with [p]ghmon channel set.")
                colour = await self._colour(target, settings)
                if settings.get("embeds"):
                    content = prefix + embed_content_line(owner, repo, url)
                    embed = release_embed(
                        owner=owner,
                        repo=repo,
                        repo_url=repo_url,
                        release=release,
                        changelog_limit=limit,
                        colour=colour,
                        notice="Test post. GitHub was not modified." if test else "",
                    )
                else:
                    content = plain_release(
                        template=str(settings["template"]),
                        owner=owner,
                        repo=repo,
                        repo_url=repo_url,
                        release=release,
                        changelog_limit=limit,
                        prefix=prefix,
                    )
                    embed = None
                await self._send_chunks(
                    target, content, embed=embed, role=role if mention_on == "channel" else None
                )
                done.append("channel")
            except Exception as exc:
                error = error or str(exc)[:300]
                log.warning("Channel delivery failed for %s/%s: %s", owner, repo, exc)
        return done, error

    def _select_new(
        self, project: Dict[str, Any], releases: List[Dict[str, Any]], settings: Dict[str, Any]
    ) -> List[Dict[str, Any]]:
        seen_list: List[int] = []
        seen_set = set()
        for item in project.get("seen_ids") or []:
            try:
                value = int(item)
            except (TypeError, ValueError):
                continue
            if value not in seen_set:
                seen_set.add(value)
                seen_list.append(value)
        fresh: List[Dict[str, Any]] = []
        for release in releases:
            if release.get("draft") or not release.get("id"):
                continue
            release_id = int(release["id"])
            if release_id in seen_set:
                continue
            if not release_allowed(
                str(release.get("tag_name") or ""),
                release_title(release),
                prerelease=bool(release.get("prerelease")),
                include_prerelease=bool(settings.get("include_prerelease")),
                ignore_words=list(settings.get("ignore_words") or []),
                require_words=list(settings.get("require_words") or []),
            ):
                # Remember filtered releases so turning a filter on later does not replay history.
                seen_set.add(release_id)
                seen_list.append(release_id)
                continue
            fresh.append(release)
        project["seen_ids"] = seen_list[-SEEN_LIMIT:]
        fresh.sort(key=_release_sort_key)
        return fresh

    async def _poll_guild(
        self,
        guild: discord.Guild,
        *,
        only: Optional[str] = None,
        ignore_etag: bool = False,
    ) -> int:
        if await self.bot.cog_disabled_in_guild(self, guild):
            return 0
        with contextlib.suppress(Exception):
            await set_contextual_locales_from_guild(self.bot, guild)
        async with self._lock(guild.id):
            return await self._poll_guild_unlocked(guild, only=only, ignore_etag=ignore_etag)

    async def _poll_guild_unlocked(
        self,
        guild: discord.Guild,
        *,
        only: Optional[str],
        ignore_etag: bool,
    ) -> int:
        guild_data = await self.config.guild(guild).all()
        projects: Dict[str, Dict[str, Any]] = dict(guild_data.get("projects") or {})
        posted = 0
        changed = False
        for key, project in projects.items():
            if not isinstance(project, dict):
                continue
            if only is not None and key != only:
                continue
            if not project.get("enabled", True):
                continue
            settings = resolved_settings(guild_data, project)
            if not destinations_for(settings):
                continue
            if _now() < self._rate_limited_until:
                break
            try:
                etag, releases = await self._fetch_releases(
                    guild, project, etag=project.get("etag"), ignore_etag=ignore_etag
                )
            except GitHubError as exc:
                project["last_error"] = exc.message[:300]
                project["last_checked"] = _now()
                changed = True
                if exc.retry_after:
                    break
                continue
            except Exception:
                log.exception("Release check failed for %s in %s", key, guild.id)
                project["last_error"] = "Unexpected error while checking GitHub."
                project["last_checked"] = _now()
                changed = True
                continue
            project["last_checked"] = _now()
            changed = True
            if releases is None:
                if etag:
                    project["etag"] = etag
                project["last_error"] = None
                continue
            new_releases = self._select_new(project, releases, settings)
            overflow = 0
            if len(new_releases) > MAX_BURST:
                overflow = len(new_releases) - MAX_BURST
                skipped = new_releases[:-MAX_BURST]
                new_releases = new_releases[-MAX_BURST:]
                seen = [int(item) for item in project.get("seen_ids") or []]
                for item in skipped:
                    if item.get("id"):
                        seen.append(int(item["id"]))
                project["seen_ids"] = seen[-SEEN_LIMIT:]
            all_ok = True
            for release in new_releases:
                release_id = str(int(release["id"]))
                partial = dict(project.get("partial") or {})
                already = list(partial.get(release_id) or [])
                needed = destinations_for(resolved_settings(guild_data, project))
                missing = [dest for dest in needed if dest not in already]
                done: List[str] = []
                error: Optional[str] = None
                if missing:
                    done, error = await self._deliver(guild, guild_data, project, release, only=missing)
                delivered = sorted(set(already + done))
                if set(needed).issubset(set(delivered)):
                    seen = [int(item) for item in project.get("seen_ids") or []]
                    seen.append(int(release["id"]))
                    project["seen_ids"] = seen[-SEEN_LIMIT:]
                    partial.pop(release_id, None)
                    project["last_release_id"] = int(release["id"])
                    project["last_tag"] = str(release.get("tag_name") or "")
                    project["last_published"] = release.get("published_at")
                    posted += 1
                    project["last_error"] = None
                else:
                    all_ok = False
                    partial[release_id] = delivered
                    project["last_error"] = error or "Only some destinations received the release. I will retry the rest."
                    log.warning("Delivery incomplete for %s in %s: %s", key, guild.id, project["last_error"])
                    project["partial"] = partial
                    break
                project["partial"] = partial
            if overflow and project.get("last_error") is None:
                project["last_error"] = (
                    "Skipped {} older releases while catching up. Posted the newest {}.".format(
                        overflow, len(new_releases)
                    )
                )
            if all_ok and etag:
                project["etag"] = etag
            elif not all_ok:
                project["etag"] = None
        if changed:
            await self.config.guild(guild).projects.set(projects)
        return posted

    async def _poll_loop(self) -> None:
        await self.bot.wait_until_red_ready()
        while True:
            interval = DEFAULT_POLL
            try:
                raw = await self.config.poll_seconds()
                interval = max(MIN_POLL, min(int(raw or DEFAULT_POLL), MAX_POLL))
                if _now() >= self._rate_limited_until:
                    guilds = await self.config.all_guilds()
                    for guild_id in list(guilds):
                        if _now() < self._rate_limited_until:
                            break
                        guild = self.bot.get_guild(int(guild_id))
                        if guild is None:
                            continue
                        try:
                            await self._poll_guild(guild)
                        except asyncio.CancelledError:
                            raise
                        except Exception:
                            log.exception("Poll failed in guild %s", guild_id)
            except asyncio.CancelledError:
                raise
            except Exception:
                log.exception("GitHubMonitor poll loop error")
            await asyncio.sleep(interval)

    async def _projects(self, guild: discord.Guild) -> Dict[str, Dict[str, Any]]:
        data = await self.config.guild(guild).projects()
        return dict(data or {})

    async def _save_projects(self, guild: discord.Guild, projects: Dict[str, Dict[str, Any]]) -> None:
        await self.config.guild(guild).projects.set(projects)

    def _find(self, projects: Dict[str, Dict[str, Any]], text: str, user_login: Optional[str]) -> Optional[str]:
        parsed = parse_repo(text)
        if parsed is None:
            return None
        owner, repo = parsed
        if owner.lower() == "@me":
            if not user_login:
                return None
            owner = user_login
        key = project_key(owner, repo)
        if key in projects:
            return key
        return None

    async def _prompt_secret(self, ctx: commands.Context, purpose: str) -> Optional[str]:
        try:
            await ctx.author.send(
                _(
                    "{purpose}\n\n"
                    "Create a fine-grained token at <https://github.com/settings/personal-access-tokens/new>. "
                    "Repository access: only the repositories this bot should read. "
                    "Permission: Contents = Read-only. Leave every other permission on No access.\n"
                    "This cog only uses the token to read the repository and its releases from api.github.com. "
                    "It is stored in Red's config on the bot host. Anyone who can read those files can use the token "
                    "for whatever you granted, so do not grant write. A classic token with the `repo` scope can edit "
                    "private repositories. Do not send one of those.\n\n"
                    "Reply with the token, or `cancel`. I will delete your reply."
                ).format(purpose=purpose)
            )
        except discord.HTTPException:
            await ctx.send(_("I couldn't DM you. Open your DMs and try again."))
            return None
        if ctx.guild is not None:
            await ctx.send(_("Check your DMs to finish setting the token."))

        def check(message: discord.Message) -> bool:
            return message.author.id == ctx.author.id and message.guild is None

        try:
            reply = await self.bot.wait_for("message", check=check, timeout=180)
        except asyncio.TimeoutError:
            with contextlib.suppress(discord.HTTPException):
                await ctx.author.send(_("Timed out. Nothing was saved."))
            return None
        with contextlib.suppress(discord.HTTPException):
            await reply.delete()
        token = normalize_token(reply.content)
        if token is None:
            with contextlib.suppress(discord.HTTPException):
                await ctx.author.send(_("Cancelled. Nothing was saved."))
            return None
        return token

    async def _settings_embed(self, ctx: commands.Context) -> discord.Embed:
        assert ctx.guild is not None
        guild = ctx.guild
        data = await self.config.guild(guild).all()
        embed = discord.Embed(
            title=_("GitHubMonitor"),
            colour=await ctx.embed_colour(),
            description=_("Release feeds for GitHub projects."),
        )
        embed.add_field(
            name=_("Delivery"),
            value=str(data.get("delivery") or "forum"),
            inline=True,
        )
        embed.add_field(
            name=_("Forum mode"),
            value=str(data.get("forum_mode") or "edit"),
            inline=True,
        )
        forum = self._forum(guild, data.get("forum_channel"))
        text = self._text(guild, data.get("text_channel"))
        embed.add_field(
            name=_("Forum"),
            value=forum.mention if forum else _("not set"),
            inline=True,
        )
        embed.add_field(
            name=_("Channel"),
            value="{} ({})".format(
                text.mention if isinstance(text, (discord.TextChannel, discord.Thread)) else _("not set"),
                _("on") if data.get("text_enabled") else _("off"),
            ),
            inline=True,
        )
        embed.add_field(
            name=_("Channel embeds"),
            value=_("on") if data.get("embeds", True) else _("off"),
            inline=True,
        )
        staff = self._role(guild, data.get("staff_role"))
        ping = self._role(guild, data.get("mention_role"))
        embed.add_field(name=_("Staff role"), value=staff.mention if staff else _("not set"), inline=True)
        request_channel = self._text(guild, data.get("request_channel"))
        embed.add_field(
            name=_("Request channel"),
            value=request_channel.mention if isinstance(request_channel, discord.TextChannel) else _("not set"),
            inline=True,
        )
        embed.add_field(name=_("Ping role"), value=ping.mention if ping else _("not set"), inline=True)
        embed.add_field(
            name=_("Pre-releases"),
            value=_("on") if data.get("include_prerelease") else _("off"),
            inline=True,
        )
        projects = data.get("projects") or {}
        embed.add_field(name=_("Projects"), value=str(len(projects)), inline=True)
        embed.add_field(
            name=_("Guild token"),
            value=mask_secret(data.get("token")),
            inline=True,
        )
        global_token = await self.config.token()
        embed.add_field(name=_("Global token"), value=mask_secret(global_token), inline=True)
        return embed

    async def _send_settings(self, ctx: commands.Context) -> None:
        embed = await self._settings_embed(ctx)
        if await ctx.embed_requested():
            await ctx.send(embed=embed)
            return
        lines = [embed.title or "GitHubMonitor"]
        for field in embed.fields:
            lines.append("{}: {}".format(field.name, field.value))
        await ctx.send("\n".join(lines)[:2000])

    @commands.group(name="githubmonitor", aliases=["ghmon", "ghm"])
    @commands.mod_or_permissions(manage_guild=True)
    async def githubmonitor(self, ctx: commands.Context) -> None:
        """Watch GitHub releases and post them to a forum, a channel, or both.

        ``[p]ghmon settings`` shows the current setup.
        ``[p]ghmon token`` explains the optional GitHub token.
        """

    @githubmonitor.command(name="settings")
    @commands.guild_only()
    async def gh_settings(self, ctx: commands.Context) -> None:
        """Show the current setup."""
        await self._send_settings(ctx)

    @githubmonitor.command(name="add")
    @commands.guild_only()
    @commands.cooldown(2, 20, commands.BucketType.guild)
    async def gh_add(self, ctx: commands.Context, repo: str, *, flags: AddFlags) -> None:
        """Watch a repository.

        `repo` is `owner/repo`, `@me/repo`, or a github.com URL.
        Flags: `announce: yes` posts the current release. `prerelease: yes` includes pre-releases.
        """
        assert ctx.guild is not None
        owner, name = await self._owners_from_command(ctx, repo)
        if owner is None or name is None:
            return
        async with ctx.typing():
            _ok, text = await self._add_resolved(
                ctx.guild,
                owner,
                name,
                added_by=ctx.author.id,
                announce=bool(flags.announce),
                include_prerelease=flags.prerelease,
                prefix=ctx.clean_prefix,
            )
        await ctx.send(text)

    @commands.command(name="requestwatch")
    @commands.guild_only()
    @commands.cooldown(1, 30, commands.BucketType.user)
    async def requestwatch(self, ctx: commands.Context, repo: str) -> None:
        """Ask staff to watch a GitHub repository.

        `repo` is `owner/repo` or a github.com URL. A mod, someone with
        Manage Guild, or the staff role reacts in the request channel.
        You are not told whether it was added or denied.
        """
        assert ctx.guild is not None
        owner, name = await self._owners_from_command(ctx, repo)
        if owner is None or name is None:
            return
        channel = self._text(ctx.guild, await self.config.guild(ctx.guild).request_channel())
        if not isinstance(channel, discord.TextChannel):
            await ctx.send(
                _("This server has no request channel. A mod can set one with `{prefix}ghmon set requestchannel`.").format(
                    prefix=ctx.clean_prefix
                )
            )
            return
        me = ctx.guild.me
        if me is None:
            await ctx.send(_("I could not see my own permissions in that channel."))
            return
        perms = channel.permissions_for(me)
        if not perms.send_messages or not perms.add_reactions or not perms.read_message_history:
            await ctx.send(
                _("I need Send Messages, Add Reactions, and Read Message History in {channel}.").format(
                    channel=channel.mention
                )
            )
            return
        async with ctx.typing():
            try:
                _source, data = await self._fetch_repo(
                    ctx.guild, owner, name, user_id=ctx.author.id, include_user=True
                )
            except GitHubError as exc:
                await ctx.send(_("GitHub error ({status}): {message}").format(status=exc.status, message=exc.message))
                return
        canonical_owner = str((data.get("owner") or {}).get("login") or owner)
        canonical_repo = str(data.get("name") or name)
        key = project_key(canonical_owner, canonical_repo)
        url = str(data.get("html_url") or "https://github.com/{}/{}".format(canonical_owner, canonical_repo))
        body = self._request_body(
            key=key,
            url=url,
            requester_name=ctx.author.display_name,
            requester_id=ctx.author.id,
            pending=True,
        )
        async with self._lock(ctx.guild.id):
            projects = await self._projects(ctx.guild)
            if key in projects:
                await ctx.send(_("Already watching `{key}`.").format(key=key))
                return
            pending = dict(await self.config.guild(ctx.guild).watch_requests())
            if any(isinstance(item, dict) and item.get("key") == key for item in pending.values()):
                await ctx.send(_("That project is already waiting for staff."))
                return
            if len(pending) >= 30:
                await ctx.send(_("There are too many open requests. Try again after staff clear some."))
                return
        try:
            message = await channel.send(body, allowed_mentions=discord.AllowedMentions.none())
            await message.add_reaction(CHECK_EMOJI)
            await message.add_reaction(DENY_EMOJI)
        except discord.HTTPException as exc:
            await ctx.send(_("I could not post the request: {error}").format(error=exc))
            return
        record = {
            "channel_id": channel.id,
            "requester_id": ctx.author.id,
            "requester_name": str(ctx.author.display_name)[:80],
            "owner": canonical_owner,
            "repo": canonical_repo,
            "key": key,
            "url": url,
            "created": _now(),
        }
        async with self._lock(ctx.guild.id):
            projects = await self._projects(ctx.guild)
            pending = dict(await self.config.guild(ctx.guild).watch_requests())
            if key in projects or any(isinstance(item, dict) and item.get("key") == key for item in pending.values()):
                with contextlib.suppress(discord.HTTPException):
                    await message.delete()
                await ctx.send(_("That project is already watched or already waiting for staff."))
                return
            pending[str(message.id)] = record
            await self.config.guild(ctx.guild).watch_requests.set(pending)
        await ctx.send(_("Request sent to {channel}. You will not be notified of the decision.").format(channel=channel.mention))

    async def _owners_from_command(
        self, ctx: commands.Context, repo: str
    ) -> Tuple[Optional[str], Optional[str]]:
        parsed = parse_repo(repo)
        if parsed is None:
            await ctx.send(_("Give a project as `owner/repo` or a github.com URL."))
            return None, None
        owner, name = parsed
        if owner.lower() != "@me":
            return owner, name
        login = await self.config.user(ctx.author).github_login()
        if not login:
            await ctx.send(
                _("Link your GitHub login first with `{prefix}ghaccount link <username>`.").format(
                    prefix=ctx.clean_prefix
                )
            )
            return None, None
        return str(login), name

    async def _add_resolved(
        self,
        guild: discord.Guild,
        owner: str,
        name: str,
        *,
        added_by: int,
        announce: bool,
        include_prerelease: Optional[bool],
        prefix: str,
    ) -> Tuple[bool, str]:
        try:
            source, data = await self._fetch_repo(guild, owner, name, user_id=added_by, include_user=True)
        except GitHubError as exc:
            return False, _("GitHub error ({status}): {message}").format(status=exc.status, message=exc.message)
        canonical_owner = str((data.get("owner") or {}).get("login") or owner)
        canonical_repo = str(data.get("name") or name)
        key = project_key(canonical_owner, canonical_repo)
        async with self._lock(guild.id):
            projects = await self._projects(guild)
            if key in projects:
                return False, _("Already watching `{key}`.").format(key=key)
            token_source = "user" if source == "user" else "auto"
            project = self._blank_project(
                data,
                added_by=added_by,
                token_source=token_source,
                include_prerelease=include_prerelease,
            )
            try:
                _etag, releases = await self._fetch_releases(guild, project, etag=None, ignore_etag=True)
            except GitHubError as exc:
                return False, _("GitHub error ({status}): {message}").format(status=exc.status, message=exc.message)
            releases = releases or []
            seen = [int(item["id"]) for item in releases if item.get("id") and not item.get("draft")]
            project["seen_ids"] = seen[-SEEN_LIMIT:]
            project["etag"] = _etag
            latest = next((item for item in releases if not item.get("draft")), None)
            if latest:
                project["last_release_id"] = int(latest["id"])
                project["last_tag"] = str(latest.get("tag_name") or "")
                project["last_published"] = latest.get("published_at")
            guild_data = await self.config.guild(guild).all()
            settings = resolved_settings(guild_data, project)
            note = ""
            if "forum" in destinations_for(settings):
                try:
                    hub = await self._ensure_hub(guild, project, settings, latest)
                except Exception as exc:
                    return False, _("I could not create the forum post: {error}").format(error=exc)
                if hub is not None:
                    note = _(" Forum post: {url}").format(url=hub.jump_url)
            if announce and latest:
                _done, deliver_error = await self._deliver(guild, guild_data, project, latest)
                if deliver_error:
                    note += _(" Current release was not fully posted: {error}").format(error=deliver_error)
            elif not destinations_for(settings):
                note += _(
                    " Nothing will be posted yet. Set a forum with `{prefix}ghmon forum set`"
                    " or a channel with `{prefix}ghmon channel set`."
                ).format(prefix=prefix)
            projects[key] = project
            await self._save_projects(guild, projects)
        return True, _(
            "Watching [{name}]({url}). Existing releases were marked as seen so history is not replayed.{note}"
        ).format(
            name="{}/{}".format(project["owner"], project["repo"]),
            url=project["html_url"],
            note=note,
        )

    def _request_body(
        self,
        *,
        key: str,
        url: str,
        requester_name: str,
        requester_id: Optional[int],
        pending: bool,
        detail: str = "",
    ) -> str:
        who = requester_name
        if requester_id:
            who = "{} (`{}`)".format(requester_name, requester_id)
        lines = [
            _("**Watch request:** [{name}]({url})").format(name=key, url=url),
            _("Asked by {who}. They are not notified of the decision.").format(who=who),
        ]
        if pending:
            lines.append(_("{} add it to the monitor. {} deny it.").format(CHECK_EMOJI, DENY_EMOJI))
        if detail:
            lines.append(detail)
        return "\n".join(lines)[:2000]

    async def _can_review(self, member: discord.Member) -> bool:
        if await self.bot.is_owner(member):
            return True
        if member.guild_permissions.administrator or member.guild_permissions.manage_guild:
            return True
        if await self.bot.is_mod(member):
            return True
        staff_id = await self.config.guild(member.guild).staff_role()
        return bool(staff_id and member.get_role(int(staff_id)))

    async def _close_request(self, message: discord.Message, content: str) -> None:
        with contextlib.suppress(discord.HTTPException):
            await message.edit(content=content[:2000], allowed_mentions=discord.AllowedMentions.none())
        with contextlib.suppress(discord.HTTPException):
            await message.clear_reaction(CHECK_EMOJI)
            await message.clear_reaction(DENY_EMOJI)

    @commands.Cog.listener()
    async def on_raw_reaction_add(self, payload: discord.RawReactionActionEvent) -> None:
        if payload.guild_id is None:
            return
        emoji_name = getattr(payload.emoji, "name", None) or str(payload.emoji)
        if emoji_name not in {CHECK_EMOJI, DENY_EMOJI}:
            return
        if self.bot.user is not None and payload.user_id == self.bot.user.id:
            return
        guild = self.bot.get_guild(int(payload.guild_id))
        if guild is None:
            return
        requests = await self.config.guild(guild).watch_requests()
        record = requests.get(str(payload.message_id)) if isinstance(requests, dict) else None
        if not isinstance(record, dict):
            return
        member = payload.member if isinstance(payload.member, discord.Member) else guild.get_member(payload.user_id)
        if member is None:
            with contextlib.suppress(discord.HTTPException):
                member = await guild.fetch_member(payload.user_id)
        if not isinstance(member, discord.Member) or member.bot:
            return
        channel = self._text(guild, record.get("channel_id"))
        if not isinstance(channel, discord.TextChannel):
            return
        try:
            message = await channel.fetch_message(payload.message_id)
        except discord.HTTPException:
            return
        if not await self._can_review(member):
            with contextlib.suppress(discord.HTTPException):
                await message.remove_reaction(payload.emoji, member)
            return
        await self._settle_request(guild, message, approve=emoji_name == CHECK_EMOJI)

    async def _settle_request(self, guild: discord.Guild, message: discord.Message, *, approve: bool) -> None:
        key = str(message.id)
        async with self._lock(guild.id):
            current = dict(await self.config.guild(guild).watch_requests() or {})
            record = current.get(key)
            if not isinstance(record, dict):
                return
            current.pop(key, None)
            await self.config.guild(guild).watch_requests.set(current)
        if not approve:
            await self._close_request(
                message,
                self._request_body(
                    key=str(record.get("key") or "repository"),
                    url=str(record.get("url") or ""),
                    requester_name=str(record.get("requester_name") or "someone"),
                    requester_id=record.get("requester_id"),
                    pending=False,
                    detail=_("Denied."),
                ),
            )
            return
        prefix = ""
        with contextlib.suppress(Exception):
            prefixes = await self.bot.get_valid_prefixes(guild)
            prefix = prefixes[0] if prefixes else ""
        ok, text = await self._add_resolved(
            guild,
            str(record.get("owner") or ""),
            str(record.get("repo") or ""),
            added_by=int(record.get("requester_id") or 0),
            announce=False,
            include_prerelease=None,
            prefix=prefix,
        )
        if ok:
            await self._close_request(
                message,
                self._request_body(
                    key=str(record.get("key") or "repository"),
                    url=str(record.get("url") or ""),
                    requester_name=str(record.get("requester_name") or "someone"),
                    requester_id=record.get("requester_id"),
                    pending=False,
                    detail=text,
                ),
            )
            return
        already = False
        async with self._lock(guild.id):
            projects = await self._projects(guild)
            if str(record.get("key") or "") in projects:
                already = True
            else:
                current = dict(await self.config.guild(guild).watch_requests() or {})
                current[key] = record
                await self.config.guild(guild).watch_requests.set(current)
        if already:
            await self._close_request(message, text)
            return
        await self._close_request(
            message,
            self._request_body(
                key=str(record.get("key") or "repository"),
                url=str(record.get("url") or ""),
                requester_name=str(record.get("requester_name") or "someone"),
                requester_id=record.get("requester_id"),
                pending=True,
                detail=text,
            ),
        )
        with contextlib.suppress(discord.HTTPException):
            await message.add_reaction(CHECK_EMOJI)
            await message.add_reaction(DENY_EMOJI)

    @githubmonitor.command(name="remove")
    @commands.guild_only()
    async def gh_remove(self, ctx: commands.Context, repo: str, *, flags: RemoveFlags) -> None:
        """Stop watching a project.

        The forum post is left alone unless `deletepost: yes`.
        """
        assert ctx.guild is not None
        async with self._lock(ctx.guild.id):
            projects = await self._projects(ctx.guild)
            login = await self.config.user(ctx.author).github_login()
            key = self._find(projects, repo, str(login) if login else None)
            if key is None:
                await ctx.send(_("I am not watching that project."))
                return
            project = projects.pop(key)
            await self._save_projects(ctx.guild, projects)
        if flags.deletepost and project.get("thread_id"):
            thread = await self._thread(ctx.guild, project.get("thread_id"))
            if thread is not None:
                with contextlib.suppress(discord.HTTPException):
                    await thread.delete()
        await ctx.send(_("Stopped watching `{key}`.").format(key=key))

    @githubmonitor.command(name="list")
    @commands.guild_only()
    async def gh_list(self, ctx: commands.Context) -> None:
        """List watched repositories."""
        assert ctx.guild is not None
        projects = await self._projects(ctx.guild)
        if not projects:
            await ctx.send(_("No projects yet. Add one with `{prefix}ghmon add`.").format(prefix=ctx.clean_prefix))
            return
        lines = []
        for key, project in sorted(projects.items()):
            state = "on" if project.get("enabled", True) else "paused"
            tag = project.get("last_tag") or "no release yet"
            lines.append("{} [{}] {}".format(state, tag, key))
        for page in pagify("\n".join(lines), page_length=1800):
            await ctx.send(box(page, lang="yaml"))

    @githubmonitor.command(name="show")
    @commands.guild_only()
    async def gh_show(self, ctx: commands.Context, repo: str) -> None:
        """Show one repository."""
        assert ctx.guild is not None
        projects = await self._projects(ctx.guild)
        login = await self.config.user(ctx.author).github_login()
        key = self._find(projects, repo, str(login) if login else None)
        if key is None:
            await ctx.send(_("I am not watching that project."))
            return
        project = projects[key]
        guild_data = await self.config.guild(ctx.guild).all()
        settings = resolved_settings(guild_data, project)
        thread = await self._thread(ctx.guild, project.get("thread_id"))
        lines = [
            project["html_url"],
            _("Enabled: {value}").format(value=bool(project.get("enabled", True))),
            _("Private: {value}").format(value=bool(project.get("private"))),
            _("Token: {value}").format(value=project.get("token_source") or "auto"),
            _("Delivery: {value}").format(value=settings["delivery"]),
            _("Forum mode: {value}").format(value=settings["forum_mode"]),
            _("Channel embeds: {value}").format(value=bool(settings["embeds"])),
            _("Last tag: {value}").format(value=project.get("last_tag") or "—"),
            _("Forum thread: {value}").format(value=thread.jump_url if thread else "—"),
            _("Last error: {value}").format(value=project.get("last_error") or "—"),
        ]
        await ctx.send("\n".join(lines)[:2000])

    @githubmonitor.command(name="pause")
    @commands.guild_only()
    async def gh_pause(self, ctx: commands.Context, repo: str) -> None:
        """Pause one repository."""
        await self._set_enabled(ctx, repo, False)

    @githubmonitor.command(name="resume")
    @commands.guild_only()
    async def gh_resume(self, ctx: commands.Context, repo: str) -> None:
        """Resume a paused project."""
        await self._set_enabled(ctx, repo, True)

    async def _set_enabled(self, ctx: commands.Context, repo: str, enabled: bool) -> None:
        assert ctx.guild is not None
        async with self._lock(ctx.guild.id):
            projects = await self._projects(ctx.guild)
            login = await self.config.user(ctx.author).github_login()
            key = self._find(projects, repo, str(login) if login else None)
            if key is None:
                await ctx.send(_("I am not watching that project."))
                return
            projects[key]["enabled"] = enabled
            await self._save_projects(ctx.guild, projects)
        await ctx.send(
            _("`{key}` is {state}.").format(key=key, state=_("watching") if enabled else _("paused"))
        )

    @githubmonitor.command(name="check")
    @commands.guild_only()
    async def gh_check(self, ctx: commands.Context, repo: Optional[str] = None) -> None:
        """Poll GitHub now."""
        assert ctx.guild is not None
        only = None
        if repo is not None:
            projects = await self._projects(ctx.guild)
            login = await self.config.user(ctx.author).github_login()
            only = self._find(projects, repo, str(login) if login else None)
            if only is None:
                await ctx.send(_("I am not watching that project."))
                return
        async with ctx.typing():
            try:
                count = await self._poll_guild(ctx.guild, only=only, ignore_etag=True)
            except GitHubError as exc:
                await ctx.send(_("GitHub error ({status}): {message}").format(status=exc.status, message=exc.message))
                return
        await ctx.send(_("Check finished. New releases posted: {count}.").format(count=count))

    @githubmonitor.command(name="post")
    @commands.guild_only()
    async def gh_post(self, ctx: commands.Context, repo: str) -> None:
        """Post the latest release."""
        await self._manual_post(ctx, repo, test=False)

    @githubmonitor.command(name="test")
    @commands.guild_only()
    async def gh_test(self, ctx: commands.Context, repo: str) -> None:
        """Send a test post."""
        await self._manual_post(ctx, repo, test=True)

    async def _manual_post(self, ctx: commands.Context, repo: str, *, test: bool) -> None:
        assert ctx.guild is not None
        async with self._lock(ctx.guild.id):
            projects = await self._projects(ctx.guild)
            login = await self.config.user(ctx.author).github_login()
            key = self._find(projects, repo, str(login) if login else None)
            if key is None:
                await ctx.send(_("I am not watching that project."))
                return
            project = projects[key]
            if not project.get("enabled", True):
                await ctx.send(_("That project is paused. Resume it first."))
                return
            async with ctx.typing():
                try:
                    _etag, releases = await self._fetch_releases(
                        ctx.guild, project, etag=None, ignore_etag=True
                    )
                except GitHubError as exc:
                    await ctx.send(_("GitHub error ({status}): {message}").format(status=exc.status, message=exc.message))
                    return
            latest = next((item for item in (releases or []) if not item.get("draft")), None)
            if latest is None and not test:
                await ctx.send(_("That project has no published release to post."))
                return
            if latest is None:
                latest = {
                    "id": 0,
                    "tag_name": "v0.0.0-test",
                    "name": "Test release",
                    "body": "No published GitHub release exists yet. This is only a delivery test.",
                    "html_url": project["html_url"],
                    "draft": False,
                    "prerelease": False,
                    "published_at": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
                    "author": {"login": "githubmonitor"},
                    "assets": [],
                }
            guild_data = await self.config.guild(ctx.guild).all()
            try:
                done, deliver_error = await self._deliver(ctx.guild, guild_data, project, latest, test=test)
            except Exception as exc:
                deliver_error = str(exc)
                done = []
            if deliver_error and not done:
                project["last_error"] = deliver_error[:300]
                projects[key] = project
                await self._save_projects(ctx.guild, projects)
                await ctx.send(_("Delivery failed: {error}").format(error=deliver_error))
                return
            projects[key] = project
            await self._save_projects(ctx.guild, projects)
        if deliver_error:
            await ctx.send(
                _("Posted to {where}, but something else failed: {error}").format(
                    where=humanize_list(done), error=deliver_error
                )
            )
            return
        await ctx.send(_("Posted to {where}.").format(where=humanize_list(done) if done else _("nowhere")))

    @githubmonitor.command(name="repair")
    @commands.guild_only()
    async def gh_repair(self, ctx: commands.Context, repo: str) -> None:
        """Recreate the forum post."""
        assert ctx.guild is not None
        async with self._lock(ctx.guild.id):
            projects = await self._projects(ctx.guild)
            login = await self.config.user(ctx.author).github_login()
            key = self._find(projects, repo, str(login) if login else None)
            if key is None:
                await ctx.send(_("I am not watching that project."))
                return
            project = projects[key]
            project["thread_id"] = None
            guild_data = await self.config.guild(ctx.guild).all()
            settings = resolved_settings(guild_data, project)
            try:
                hub = await self._ensure_hub(ctx.guild, project, settings, None)
            except Exception as exc:
                await ctx.send(_("Repair failed: {error}").format(error=exc))
                return
            projects[key] = project
            await self._save_projects(ctx.guild, projects)
        if hub is None:
            await ctx.send(_("Set a forum channel first."))
            return
        await ctx.send(_("Forum post ready: {url}").format(url=hub.jump_url))

    @githubmonitor.group(name="forum")
    @commands.guild_only()
    async def gh_forum(self, ctx: commands.Context) -> None:
        """Forum channel and mode.

        ``[p]ghmon forum set`` chooses the forum. ``mode`` is `thread`, `edit`, or `newpost`.
        ``tag`` and ``cleartag`` control the tag on new posts.
        """

    @gh_forum.command(name="set")
    @commands.guild_only()
    async def gh_forum_set(self, ctx: commands.Context, channel: Optional[discord.ForumChannel] = None) -> None:
        """Set the forum where each project gets a post. Omit the channel to see the current one."""
        assert ctx.guild is not None
        if channel is None:
            current = self._forum(ctx.guild, await self.config.guild(ctx.guild).forum_channel())
            await ctx.send(
                _("Forum channel: {value}").format(value=current.mention if current else _("not set"))
            )
            return
        await self.config.guild(ctx.guild).forum_channel.set(channel.id)
        await ctx.send(_("Release forum set to {channel}.").format(channel=channel.mention))

    @gh_forum.command(name="tag")
    @commands.guild_only()
    async def gh_forum_tag(self, ctx: commands.Context, *, name: str) -> None:
        """Apply this forum tag to new posts. Match a tag name or ID."""
        assert ctx.guild is not None
        forum = self._forum(ctx.guild, await self.config.guild(ctx.guild).forum_channel())
        if forum is None:
            await ctx.send(_("Set the forum channel first."))
            return
        tag = discord.utils.find(
            lambda item: item.name.lower() == name.lower() or str(item.id) == name,
            forum.available_tags,
        )
        if tag is None:
            available = humanize_list([item.name for item in forum.available_tags]) or _("none")
            await ctx.send(_("Unknown tag. Available: {tags}").format(tags=available))
            return
        await self.config.guild(ctx.guild).forum_tag.set(tag.id)
        await ctx.send(_("Forum tag set to {name}.").format(name=tag.name))

    @gh_forum.command(name="cleartag")
    @commands.guild_only()
    async def gh_forum_cleartag(self, ctx: commands.Context) -> None:
        """Stop applying a forum tag."""
        assert ctx.guild is not None
        await self.config.guild(ctx.guild).forum_tag.set(None)
        await ctx.send(_("Forum tag cleared."))

    @gh_forum.command(name="mode")
    @commands.guild_only()
    async def gh_forummode(self, ctx: commands.Context, mode: str) -> None:
        """Choose how a release updates the project post. Default is edit.

        `edit` rewrites that repo's forum post and leaves a short note in it.
        `thread` adds a message in the same post instead of rewriting it.
        `newpost` opens a separate forum post per release.
        """
        assert ctx.guild is not None
        cleaned = mode.lower()
        if cleaned not in FORUM_MODES:
            await ctx.send(_("Mode must be one of: {modes}.").format(modes=humanize_list(list(FORUM_MODES))))
            return
        await self.config.guild(ctx.guild).forum_mode.set(cleaned)
        await ctx.send(_("Forum mode set to `{mode}`.").format(mode=cleaned))

    @githubmonitor.group(name="channel")
    @commands.guild_only()
    async def gh_channel(self, ctx: commands.Context) -> None:
        """Channel posts and embeds.

        ``[p]ghmon channel set`` chooses the channel. ``toggle`` turns posts
        on or off. ``embeds`` is for this channel only. ``clear`` forgets it.
        """

    @gh_channel.command(name="set")
    @commands.guild_only()
    async def gh_channel_set(
        self, ctx: commands.Context, channel: Optional[discord.TextChannel] = None
    ) -> None:
        """Set the regular release channel. Omit the channel to see the current one."""
        assert ctx.guild is not None
        if channel is None:
            current = self._text(ctx.guild, await self.config.guild(ctx.guild).text_channel())
            enabled = await self.config.guild(ctx.guild).text_enabled()
            mention = current.mention if isinstance(current, (discord.TextChannel, discord.Thread)) else _("not set")
            await ctx.send(
                _("Release channel: {channel} ({state}).").format(
                    channel=mention, state=_("on") if enabled else _("off")
                )
            )
            return
        await self.config.guild(ctx.guild).text_channel.set(channel.id)
        await ctx.send(
            _("Release channel set to {channel}. Turn posts on with `{prefix}ghmon channel toggle on`.").format(
                channel=channel.mention, prefix=ctx.clean_prefix
            )
        )

    @gh_channel.command(name="toggle")
    @commands.guild_only()
    async def gh_channel_toggle(self, ctx: commands.Context, enabled: Optional[bool] = None) -> None:
        """Turn regular-channel release posts on or off. Omit to switch."""
        assert ctx.guild is not None
        current = bool(await self.config.guild(ctx.guild).text_enabled())
        new_value = (not current) if enabled is None else enabled
        await self.config.guild(ctx.guild).text_enabled.set(new_value)
        await ctx.send(
            _("Regular channel posts are now {state}.").format(state=_("on") if new_value else _("off"))
        )

    @gh_channel.command(name="clear")
    @commands.guild_only()
    async def gh_channel_clear(self, ctx: commands.Context) -> None:
        """Forget the regular release channel and turn those posts off."""
        assert ctx.guild is not None
        await self.config.guild(ctx.guild).text_channel.set(None)
        await self.config.guild(ctx.guild).text_enabled.set(False)
        await ctx.send(_("Release channel cleared."))

    @githubmonitor.group(name="set")
    @commands.guild_only()
    async def gh_set(self, ctx: commands.Context) -> None:
        """Server defaults.

        Delivery, pre-releases, mention role, staff role, request channel, colour, changelog limit, and the text template.
        """

    @gh_set.command(name="delivery")
    @commands.guild_only()
    async def gh_delivery(self, ctx: commands.Context, mode: str) -> None:
        """Send updates to `forum`, `channel`, or `both`.

        Channel posts also need the channel toggle on. Choosing `channel` or
        `both` turns that toggle on.
        """
        assert ctx.guild is not None
        cleaned = mode.lower()
        if cleaned not in DELIVERIES:
            await ctx.send(_("Delivery must be one of: {modes}.").format(modes=humanize_list(list(DELIVERIES))))
            return
        await self.config.guild(ctx.guild).delivery.set(cleaned)
        if cleaned in {"channel", "both"}:
            await self.config.guild(ctx.guild).text_enabled.set(True)
        await ctx.send(_("Delivery set to `{mode}`.").format(mode=cleaned))

    @gh_channel.command(name="embeds")
    @commands.guild_only()
    async def gh_embeds(self, ctx: commands.Context, enabled: Optional[bool] = None) -> None:
        """Toggle embeds for the regular channel. Omit to switch.

        Forum posts stay as embeds either way. Off uses the text template:
        a project link, the tag, and the changelog.
        """
        assert ctx.guild is not None
        current = bool(await self.config.guild(ctx.guild).embeds())
        new_value = (not current) if enabled is None else enabled
        await self.config.guild(ctx.guild).embeds.set(new_value)
        await ctx.send(
            _("Regular-channel embeds are now {state}.").format(state=_("on") if new_value else _("off"))
        )

    @gh_set.command(name="prerelease")
    @commands.guild_only()
    async def gh_prerelease(self, ctx: commands.Context, enabled: Optional[bool] = None) -> None:
        """Include GitHub pre-releases. Omit to switch. Drafts are always ignored."""
        assert ctx.guild is not None
        current = bool(await self.config.guild(ctx.guild).include_prerelease())
        new_value = (not current) if enabled is None else enabled
        await self.config.guild(ctx.guild).include_prerelease.set(new_value)
        await ctx.send(_("Pre-releases are now {state}.").format(state=_("on") if new_value else _("off")))

    @gh_set.command(name="pingrole")
    @commands.guild_only()
    async def gh_pingrole(self, ctx: commands.Context, role: Optional[discord.Role] = None) -> None:
        """Role mentioned on new releases. Omit to clear. Never mentions everyone."""
        assert ctx.guild is not None
        if role is None or role.is_default():
            await self.config.guild(ctx.guild).mention_role.set(None)
            await ctx.send(_("Release pings cleared."))
            return
        await self.config.guild(ctx.guild).mention_role.set(role.id)
        await ctx.send(_("I will mention {role} on new releases.").format(role=role.mention))

    @gh_set.command(name="staffrole")
    @commands.guild_only()
    @commands.admin_or_permissions(manage_guild=True)
    async def gh_staffrole(self, ctx: commands.Context, role: Optional[discord.Role] = None) -> None:
        """Extra role allowed to run mod-level GitHubMonitor commands.

        This does not replace the Permissions cog. Deny rules still win, and
        admin commands (the server token, template, filters, and the staff role) stay admin
        unless a Permissions allow rule says otherwise.
        """
        assert ctx.guild is not None
        if role is None or role.is_default() or role.managed:
            await self.config.guild(ctx.guild).staff_role.set(None)
            await ctx.send(_("Staff role cleared."))
            return
        await self.config.guild(ctx.guild).staff_role.set(role.id)
        await ctx.send(_("Staff role set to {role}.").format(role=role.mention))

    @gh_set.command(name="requestchannel")
    @commands.guild_only()
    async def gh_requestchannel(self, ctx: commands.Context, channel: Optional[discord.TextChannel] = None) -> None:
        """Channel where watch requests are posted. Omit to clear."""
        assert ctx.guild is not None
        if channel is None:
            await self.config.guild(ctx.guild).request_channel.set(None)
            await ctx.send(_("Request channel cleared."))
            return
        await self.config.guild(ctx.guild).request_channel.set(channel.id)
        await ctx.send(_("Watch requests will be posted in {channel}.").format(channel=channel.mention))

    @gh_set.command(name="color", aliases=["colour"])
    @commands.guild_only()
    async def gh_color(self, ctx: commands.Context, color: Optional[discord.Colour] = None) -> None:
        """Set the release embed colour. Omit to use the bot's embed colour."""
        assert ctx.guild is not None
        await self.config.guild(ctx.guild).color.set(color.value if color else None)
        await ctx.send(_("Embed colour updated."))

    @gh_set.command(name="limit")
    @commands.guild_only()
    async def gh_limit(self, ctx: commands.Context, length: commands.Range[int, MIN_CHANGELOG, MAX_CHANGELOG]) -> None:
        """How much of the changelog to include (100-3500 characters)."""
        assert ctx.guild is not None
        await self.config.guild(ctx.guild).changelog_limit.set(int(length))
        await ctx.send(_("Changelog limit set to {length}.").format(length=int(length)))

    @gh_set.command(name="template")
    @commands.guild_only()
    @commands.admin_or_permissions(manage_guild=True)
    async def gh_template(self, ctx: commands.Context, *, template: Optional[str] = None) -> None:
        """Show or replace the plain-text channel template. `reset` restores the default.

        Placeholders: `{name}` `{owner}` `{repo}` `{url}` `{project_url}` `{tag}` `{title}` `{changelog}` `{author}`.
        Used only when regular-channel embeds are off. Mentions inside the changelog are not pinged.
        """
        assert ctx.guild is not None
        if template is None:
            current = await self.config.guild(ctx.guild).template()
            shown = current or DEFAULT_TEMPLATE
            await ctx.send(_("Current template:\n{template}").format(template=box(shown[:1500])))
            return
        if template.lower().strip() == "reset":
            await self.config.guild(ctx.guild).template.set(None)
            await ctx.send(_("Template reset."))
            return
        if len(template) > 1000:
            await ctx.send(_("Keep the template under 1000 characters."))
            return
        await self.config.guild(ctx.guild).template.set(template)
        await ctx.send(_("Template saved."))

    @githubmonitor.group(name="filter")
    @commands.guild_only()
    @commands.admin_or_permissions(manage_guild=True)
    async def gh_filter(self, ctx: commands.Context) -> None:
        """Ignore or require words.

        ``[p]ghmon filter show`` lists the words. ``add``, ``remove``, and
        ``clear`` change them.
        """

    @gh_filter.command(name="show")
    @commands.guild_only()
    @commands.admin_or_permissions(manage_guild=True)
    async def gh_filter_show(self, ctx: commands.Context) -> None:
        """Show title and tag words that skip or require a release."""
        assert ctx.guild is not None
        ignored = await self.config.guild(ctx.guild).ignore_words()
        required = await self.config.guild(ctx.guild).require_words()
        await ctx.send(
            _("Ignore: {ignore}\nRequire one of: {require}").format(
                ignore=humanize_list(ignored) if ignored else _("none"),
                require=humanize_list(required) if required else _("none"),
            )
        )

    @gh_filter.command(name="add")
    @commands.guild_only()
    @commands.admin_or_permissions(manage_guild=True)
    async def gh_filter_add(self, ctx: commands.Context, kind: str, *, word: str) -> None:
        """Add an `ignore` or `require` word matched against the tag and title."""
        await self._filter_edit(ctx, kind, word, add=True)

    @gh_filter.command(name="remove")
    @commands.guild_only()
    @commands.admin_or_permissions(manage_guild=True)
    async def gh_filter_remove(self, ctx: commands.Context, kind: str, *, word: str) -> None:
        """Remove an `ignore` or `require` word."""
        await self._filter_edit(ctx, kind, word, add=False)

    async def _filter_edit(self, ctx: commands.Context, kind: str, word: str, *, add: bool) -> None:
        assert ctx.guild is not None
        kind_clean = kind.lower()
        if kind_clean not in {"ignore", "require"}:
            await ctx.send(_("Kind must be `ignore` or `require`."))
            return
        cleaned = " ".join(word.lower().split())
        if not cleaned or len(cleaned) > 40:
            await ctx.send(_("Use a word or short phrase up to 40 characters."))
            return
        attr = "ignore_words" if kind_clean == "ignore" else "require_words"
        current = list(await getattr(self.config.guild(ctx.guild), attr)())
        if add:
            if cleaned in current:
                await ctx.send(_("That word is already on the list."))
                return
            if len(current) >= 20:
                await ctx.send(_("That list is full (20)."))
                return
            current.append(cleaned)
        else:
            if cleaned not in current:
                await ctx.send(_("That word is not on the list."))
                return
            current.remove(cleaned)
        await getattr(self.config.guild(ctx.guild), attr).set(current)
        await ctx.send(_("Filter updated."))

    @gh_filter.command(name="clear")
    @commands.guild_only()
    @commands.admin_or_permissions(manage_guild=True)
    async def gh_filter_clear(self, ctx: commands.Context) -> None:
        """Clear ignore and require words."""
        assert ctx.guild is not None
        await self.config.guild(ctx.guild).ignore_words.set([])
        await self.config.guild(ctx.guild).require_words.set([])
        await ctx.send(_("Filters cleared."))

    @githubmonitor.group(name="project")
    @commands.guild_only()
    async def gh_project(self, ctx: commands.Context) -> None:
        """Per-repository overrides.

        `inherit` uses the server default again.
        """

    @gh_project.command(name="delivery")
    @commands.guild_only()
    async def gh_project_delivery(self, ctx: commands.Context, repo: str, mode: str) -> None:
        """Override one project: `forum`, `channel`, `both`, or `inherit`."""
        await self._project_option(ctx, repo, "delivery", mode, set(DELIVERIES))

    @gh_project.command(name="mode")
    @commands.guild_only()
    async def gh_project_mode(self, ctx: commands.Context, repo: str, mode: str) -> None:
        """Override one project's forum mode: `thread`, `edit`, `newpost`, or `inherit`."""
        await self._project_option(ctx, repo, "forum_mode", mode, set(FORUM_MODES))

    @gh_project.command(name="embeds")
    @commands.guild_only()
    async def gh_project_embeds(self, ctx: commands.Context, repo: str, setting: str) -> None:
        """Per-project regular-channel embeds: `on`, `off`, or `inherit`."""
        assert ctx.guild is not None
        cleaned = setting.lower()
        if cleaned not in {"on", "off", "inherit"}:
            await ctx.send(_("Use `on`, `off`, or `inherit`."))
            return
        value: Any = None if cleaned == "inherit" else cleaned == "on"
        await self._write_project_option(ctx, repo, "embeds", value)

    async def _project_option(
        self, ctx: commands.Context, repo: str, field: str, mode: str, allowed: set
    ) -> None:
        cleaned = mode.lower()
        if cleaned == "inherit":
            await self._write_project_option(ctx, repo, field, None)
            return
        if cleaned not in allowed:
            await ctx.send(
                _("Use one of {allowed}, or `inherit`.").format(allowed=humanize_list(sorted(allowed)))
            )
            return
        await self._write_project_option(ctx, repo, field, cleaned)

    async def _write_project_option(self, ctx: commands.Context, repo: str, field: str, value: Any) -> None:
        assert ctx.guild is not None
        async with self._lock(ctx.guild.id):
            projects = await self._projects(ctx.guild)
            login = await self.config.user(ctx.author).github_login()
            key = self._find(projects, repo, str(login) if login else None)
            if key is None:
                await ctx.send(_("I am not watching that project."))
                return
            projects[key][field] = value
            await self._save_projects(ctx.guild, projects)
        await ctx.send(_("Updated `{key}`.").format(key=key))

    @gh_project.command(name="channel")
    @commands.guild_only()
    async def gh_project_channel(
        self, ctx: commands.Context, repo: str, channel: Optional[discord.TextChannel] = None
    ) -> None:
        """Send one project to a different channel. Omit the channel to inherit."""
        await self._write_project_option(ctx, repo, "text_channel", channel.id if channel else None)

    @gh_project.command(name="forum")
    @commands.guild_only()
    async def gh_project_forum(
        self, ctx: commands.Context, repo: str, channel: Optional[discord.ForumChannel] = None
    ) -> None:
        """Send one project to a different forum. Omit the forum to inherit."""
        await self._write_project_option(ctx, repo, "forum_channel", channel.id if channel else None)

    @githubmonitor.group(name="token")
    @commands.guild_only()
    async def gh_token(self, ctx: commands.Context) -> None:
        """Optional GitHub token.

        Create a fine-grained token, not a classic token:
        https://github.com/settings/personal-access-tokens/new

        Resource owner: you, or the organization that owns the repositories.
        Repository access: Only select repositories. Pick only the ones this
        server should read.
        Permissions: Contents = Read-only. Leave every other permission on
        No access. Contents read is what allows release notes to be fetched.

        A token is not required for a few public repositories. GitHub allows
        about 60 anonymous requests an hour from the bot's address. A read
        token raises that to 5,000. A private repository always needs a token
        that can see that repository.

        Risk: this cog sends the token only to api.github.com, and only to
        read the repository and its releases. It does not push code, open
        issues, or delete anything. The token is stored in Red's config on
        the bot host. Anyone who can read those files can use the token for
        whatever you granted, so write access must stay off. Set an expiration
        and revoke the token on GitHub if you stop using it or you do not
        trust the host. A classic token with the ``repo`` scope is the wrong
        kind: that scope can edit private repositories, not just read releases.

        ``[p]ghmon token set`` asks for the token in a DM so it is not posted
        in this channel. ``[p]ghmon owner token`` is the token every server
        falls back to. ``[p]ghaccount token`` is your own token, used only for
        repositories you add.
        """

    @gh_token.command(name="set")
    @commands.guild_only()
    @commands.admin_or_permissions(manage_guild=True)
    async def gh_guildtoken(self, ctx: commands.Context) -> None:
        """Save this server's GitHub token. The bot DMs you so it is not posted here."""
        assert ctx.guild is not None
        token = await self._prompt_secret(
            ctx,
            _("Send the GitHub token this server should use for GitHubMonitor."),
        )
        if token is None:
            return
        await self.config.guild(ctx.guild).token.set(token)
        with contextlib.suppress(discord.HTTPException):
            await ctx.author.send(_("Server token saved ({masked}).").format(masked=mask_secret(token)))

    @gh_token.command(name="clear")
    @commands.guild_only()
    @commands.admin_or_permissions(manage_guild=True)
    async def gh_guildtoken_clear(self, ctx: commands.Context) -> None:
        """Remove this server's GitHub token."""
        assert ctx.guild is not None
        await self.config.guild(ctx.guild).token.set(None)
        await ctx.send(_("Server GitHub token removed."))

    @githubmonitor.group(name="owner")
    @commands.is_owner()
    async def gh_owner(self, ctx: commands.Context) -> None:
        """Shared token and poll speed.

        With no subcommand this opens Red's help menu.
        ``[p]ghmon owner settings`` shows the current owner config.
        """

    @gh_owner.command(name="settings")
    async def gh_owner_settings(self, ctx: commands.Context) -> None:
        """Show the shared token and poll interval."""
        token = await self.config.token()
        seconds = await self.config.poll_seconds()
        await ctx.send(
            _("Shared token: {token}\nChecking GitHub every {interval}.").format(
                token=mask_secret(token),
                interval=format_interval(int(seconds)),
            )
        )

    @gh_owner.command(name="token")
    async def gh_owner_token(self, ctx: commands.Context) -> None:
        """Set the shared GitHub token via DM. Do not paste it in the command.

        Same kind of token as ``[p]ghmon token``: fine-grained, Contents
        read-only, only the repositories the bot should see. This copy is
        used by every server that does not have its own token. It is stored
        in Red's config. Do not use a classic token with the ``repo`` scope.
        """
        token = await self._prompt_secret(
            ctx, _("Send the GitHub token every server should fall back to when it has no server token.")
        )
        if token is None:
            return
        await self.config.token.set(token)
        with contextlib.suppress(discord.HTTPException):
            await ctx.author.send(_("Shared token saved ({masked}).").format(masked=mask_secret(token)))

    @gh_owner.command(name="tokenclear")
    async def gh_owner_tokenclear(self, ctx: commands.Context) -> None:
        """Remove the shared GitHub token."""
        await self.config.token.set(None)
        await ctx.send(_("Shared GitHub token removed."))

    @gh_owner.command(name="interval")
    async def gh_owner_interval(self, ctx: commands.Context, interval: str) -> None:
        """How often to check GitHub. Default is once a day.

        ``1d``, ``12h``, ``30m``, ``daily``, or a number of seconds.
        Minimum 1 minute. Maximum 7 days.
        """
        parsed = parse_interval(interval)
        if parsed is None or parsed < MIN_POLL or parsed > MAX_POLL:
            await ctx.send(
                _("Use `1d`, `12h`, `30m`, or seconds. Minimum {minimum}. Maximum {maximum}.").format(
                    minimum=format_interval(MIN_POLL),
                    maximum=format_interval(MAX_POLL),
                )
            )
            return
        await self.config.poll_seconds.set(parsed)
        await ctx.send(_("Checking GitHub every {interval}.").format(interval=format_interval(parsed)))

    @commands.group(name="ghaccount")
    async def ghaccount(self, ctx: commands.Context) -> None:
        """Link your GitHub login and, optionally, a personal token.

        With no subcommand this opens Red's help menu.
        ``[p]ghaccount settings`` shows what is saved for you.
        """

    @ghaccount.command(name="settings")
    async def gh_account_settings(self, ctx: commands.Context) -> None:
        """Show your linked GitHub login and whether a personal token is saved."""
        login = await self.config.user(ctx.author).github_login()
        token = await self.config.user(ctx.author).token()
        await ctx.send(
            _("GitHub login: {login}\nPersonal token: {token}").format(
                login=login or _("not linked"),
                token=mask_secret(token),
            )
        )

    @ghaccount.command(name="link")
    async def gh_link(self, ctx: commands.Context, username: str) -> None:
        """Remember your GitHub username so you can add `@me/repo`."""
        cleaned = username.strip().lstrip("@")
        if not cleaned or "/" in cleaned or len(cleaned) > 39:
            await ctx.send(_("That doesn't look like a GitHub username."))
            return
        await self.config.user(ctx.author).github_login.set(cleaned)
        await ctx.send(_("Linked GitHub login `{login}`.").format(login=cleaned))

    @ghaccount.command(name="unlink")
    async def gh_unlink(self, ctx: commands.Context) -> None:
        """Forget your GitHub username. Your token, if any, is kept until you clear it."""
        await self.config.user(ctx.author).github_login.set(None)
        await ctx.send(_("GitHub login removed."))

    @ghaccount.command(name="token")
    async def gh_user_token(self, ctx: commands.Context, action: Optional[str] = None) -> None:
        """Set your GitHub token via DM, or `clear` it.

        Used only for private repositories you add. Same rules as
        ``[p]ghmon token``: fine-grained, Contents read-only, only those
        repositories. ``[p]mydata forgetme`` deletes this token.
        A classic ``repo`` token can edit your private repositories. Do not send one.
        """
        if action and action.lower() == "clear":
            await self.config.user(ctx.author).token.set(None)
            await ctx.send(_("Personal GitHub token removed."))
            return
        if action:
            await ctx.send(_("Use the command alone to set a token, or `clear` to remove it."))
            return
        token = await self._prompt_secret(
            ctx, _("Send a GitHub token for repositories you personally add with GitHubMonitor.")
        )
        if token is None:
            return
        await self.config.user(ctx.author).token.set(token)
        with contextlib.suppress(discord.HTTPException):
            await ctx.author.send(_("Personal token saved ({masked}).").format(masked=mask_secret(token)))

    @ghaccount.command(name="forget")
    async def gh_forget(self, ctx: commands.Context) -> None:
        """Delete your linked login and personal token."""
        await self.red_delete_data_for_user(requester="user", user_id=ctx.author.id)
        await ctx.send(_("Your GitHubMonitor user data was deleted."))
