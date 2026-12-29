import aiohttp
import asyncio
import logging
import random
import re
from typing import List, Optional, Union
from urllib.parse import urlencode

import discord
from redbot.core import Config, commands

log = logging.getLogger("red.ayasale")

GOODS_API = "https://www.ayaneo.com/store/getShopifyGoodsList"
SHOP_JSON = "https://shop.ayaneo.com/products.json"
STORE_URL = "https://www.ayaneo.com/store"
HOME_URL = "https://www.ayaneo.com/"
HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
        "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36"
    ),
    "Accept": "application/json, text/plain, */*",
    "Referer": STORE_URL,
    "Accept-Language": "en-US,en;q=0.9",
}

DEFAULT_HEADER = (
    "**Dear AYANEO Fans,**\n"
    "Live prices from the official store. **{count}** {label} right now. "
    "Stock moves fast — once a deal is gone, it is gone.\n"
    "\n"
    "[SHOP THE SALE]({store})\n"
    "\n"
    "**Don't Miss These Deals**"
)
OLD_ITEM = (
    "**{n}. {name}**\n"
    "**{price}**{compare}{save}\n"
    "{stock_line}"
    "[View Product]({url})"
)
DEFAULT_ITEM = (
    "**{n}. {name}** **{price}**{compare}{save}\n"
    "{stock_line}"
    "[View Product]({url})"
)
DEFAULT_FOOTER = (
    "**Don't Miss Out**\n"
    "These are the prices listed on the AYANEO store at the time of this post. "
    "Limited stock on several models — order soon if you have been waiting.\n"
    "\n"
    "[Explore more on the AYANEO website](https://www.ayaneo.com/)"
)
PLACEHOLDERS = (
    "Header and footer: `{count}` `{label}` `{store}`\n"
    "Each item: `{n}` `{name}` `{price}` `{original}` `{compare}` `{discount}` "
    "`{save}` `{percent}` `{stock}` `{stock_line}` `{url}` `{image}`\n"
    "Use `\\n` for a new line."
)


class _Safe(dict):
    def __missing__(self, key):
        return "{" + key + "}"


def _money(value) -> Optional[str]:
    if value is None or value == "":
        return None
    try:
        number = float(value)
    except (TypeError, ValueError):
        return None
    if number <= 0:
        return None
    if abs(number - round(number)) < 0.001:
        return f"${int(round(number)):,}"
    return f"${number:,.2f}"


def _num(value) -> float:
    try:
        return float(value or 0)
    except (TypeError, ValueError):
        return 0.0


def _hex(value: int) -> str:
    return f"#{int(value):06X}"


def _parse_color(text: str) -> int:
    raw = text.strip().lower().removeprefix("#").removeprefix("0x")
    if not re.fullmatch(r"[0-9a-f]{6}", raw):
        raise commands.BadArgument("Use a hex color like `#E63946` or `1A1A1A`.")
    return int(raw, 16)


def _render(template: str, mapping: dict) -> str:
    try:
        return template.format_map(_Safe(mapping))
    except (ValueError, IndexError) as exc:
        raise commands.BadArgument(f"Template error: {exc}") from exc


def _pack(text: str) -> List[str]:
    lines = text.split("\n")
    messages = []
    chunk: List[str] = []
    for line in lines:
        pending = "\n".join(chunk + [line])
        if chunk and len(pending) > 1800:
            messages.append("```\n" + "\n".join(chunk).strip() + "\n```")
            chunk = [line]
        else:
            chunk.append(line)
    if chunk and "\n".join(chunk).strip():
        messages.append("```\n" + "\n".join(chunk).strip() + "\n```")
    return messages or ["```\n(empty template)\n```"]


def _text_embeds(text: str, color: int) -> List[discord.Embed]:
    blocks = [part.strip() for part in text.split("\n\n") if part.strip()]
    embeds: List[discord.Embed] = []
    buf: List[str] = []
    size = 0
    for block in blocks:
        extra = len(block) + (2 if buf else 0)
        if buf and size + extra > 3800:
            embeds.append(discord.Embed(description="\n\n".join(buf)[:4096], color=color))
            buf = [block[:4096]]
            size = len(buf[0])
        else:
            buf.append(block[:4096])
            size += extra
    if buf:
        embeds.append(discord.Embed(description="\n\n".join(buf)[:4096], color=color))
    return embeds


class AyaSale(commands.Cog):
    """Scrape the AYANEO store and post sale updates from an editable template."""

    def __init__(self, bot):
        self.bot = bot
        self.config = Config.get_conf(self, identifier=9876543210123, force_registration=True)
        self.config.register_guild(
            channel=None,
            header=DEFAULT_HEADER,
            item=DEFAULT_ITEM,
            footer=DEFAULT_FOOTER,
            title="",
            mode="send",
            ping=None,
            limit=24,
            banners=1,
            images=3,
            color=0x1A1A1A,
            banner_color=0x1A1A1A,
            image_color=0x1A1A1A,
            lowstock=30,
            minpercent=0,
        )
        self.session: Optional[aiohttp.ClientSession] = None

    def cog_unload(self):
        if self.session and not self.session.closed:
            self.bot.loop.create_task(self.session.close())

    async def _get_session(self) -> aiohttp.ClientSession:
        if self.session is None or self.session.closed:
            self.session = aiohttp.ClientSession()
        return self.session

    async def _get_json(self, url: str):
        session = await self._get_session()
        async with session.get(url, headers=HEADERS, timeout=aiohttp.ClientTimeout(total=30)) as resp:
            if resp.status != 200:
                log.warning("AYANEO request %s returned %s", url, resp.status)
                return None
            return await resp.json(content_type=None)

    def _from_node(self, node: dict) -> Optional[dict]:
        variants = ((node.get("variants") or {}).get("nodes")) or []
        if not variants:
            return None
        prices = [_num(v.get("price")) for v in variants if _num(v.get("price")) > 0]
        compares = [_num(v.get("compareAtPrice")) for v in variants if _num(v.get("compareAtPrice")) > 0]
        stock = sum(int(v.get("inventoryQuantity") or 0) for v in variants)
        available = any(v.get("availableForSale") for v in variants) or stock > 0
        if not prices or not available:
            return None
        retail = min(prices)
        market = max(compares) if compares else 0.0
        on_sale = market > retail
        raw_id = str(node.get("id") or "")
        goods_id = raw_id.rsplit("/", 1)[-1]
        image = ((node.get("featuredImage") or {}).get("src")) or ((node.get("featuredImage") or {}).get("url"))
        save = market - retail if on_sale else 0.0
        percent = round(save / market * 100) if on_sale and market else 0
        return {
            "name": (node.get("title") or "AYANEO Product").strip()[:180],
            "price": _money(retail),
            "original_price": _money(market) if on_sale else None,
            "discount": _money(save) if on_sale else None,
            "percent": percent,
            "stock": stock,
            "url": f"https://www.ayaneo.com/goods/{goods_id}" if goods_id else node.get("onlineStoreUrl"),
            "image": image,
            "sale": on_sale,
        }

    def _from_shopify_product(self, product: dict) -> Optional[dict]:
        variants = product.get("variants") or []
        available = [v for v in variants if v.get("available")]
        if not available:
            return None
        prices = [_num(v.get("price")) for v in available if _num(v.get("price")) > 0]
        compares = [_num(v.get("compare_at_price")) for v in available if _num(v.get("compare_at_price")) > 0]
        if not prices:
            return None
        retail = min(prices)
        market = max(compares) if compares else 0.0
        on_sale = market > retail
        save = market - retail if on_sale else 0.0
        percent = round(save / market * 100) if on_sale and market else 0
        images = product.get("images") or []
        image = images[0].get("src") if images else None
        handle = product.get("handle")
        return {
            "name": (product.get("title") or "AYANEO Product").strip()[:180],
            "price": _money(retail),
            "original_price": _money(market) if on_sale else None,
            "discount": _money(save) if on_sale else None,
            "percent": percent,
            "stock": None,
            "url": f"https://shop.ayaneo.com/products/{handle}" if handle else STORE_URL,
            "image": image,
            "sale": on_sale,
        }

    async def scrape_store(self, minpercent: int = 0) -> List[dict]:
        products: List[dict] = []
        after = ""
        try:
            for _ in range(8):
                url = GOODS_API + "?" + urlencode({"first": 50, "after": after, "collection_id": ""})
                body = await self._get_json(url)
                inner = (body or {}).get("data") or {}
                nodes = inner.get("nodes") or []
                for node in nodes:
                    item = self._from_node(node)
                    if item:
                        products.append(item)
                page = inner.get("pageInfo") or {}
                if not page.get("hasNextPage"):
                    break
                after = page.get("endCursor") or ""
                if not after:
                    break
        except Exception:
            log.exception("AYANEO goods API failed")

        if not products:
            try:
                for page in range(1, 4):
                    body = await self._get_json(f"{SHOP_JSON}?limit=250&page={page}")
                    batch = (body or {}).get("products") or []
                    if not batch:
                        break
                    for product in batch:
                        item = self._from_shopify_product(product)
                        if item:
                            products.append(item)
                    if len(batch) < 250:
                        break
            except Exception:
                log.exception("shop.ayaneo.com products.json failed")

        unique = []
        seen = set()
        for item in products:
            key = item["name"].lower()
            if key in seen or not item.get("price"):
                continue
            seen.add(key)
            unique.append(item)
        unique.sort(key=lambda item: (not item["sale"], -(item.get("percent") or 0), item["name"].lower()))
        sales = [item for item in unique if item["sale"] and (item.get("percent") or 0) >= minpercent]
        if minpercent <= 0:
            return sales or unique
        return sales

    async def build_text(self, guild: discord.Guild, products: List[dict]) -> str:
        conf = self.config.guild(guild)
        header = await conf.header()
        item_tpl = await conf.item()
        if item_tpl == OLD_ITEM:
            item_tpl = DEFAULT_ITEM
            await conf.item.set(DEFAULT_ITEM)
        footer = await conf.footer()
        limit = max(1, min(int(await conf.limit() or 24), 40))
        lowstock = max(0, min(int(await conf.lowstock() or 30), 500))
        products = products[:limit]
        sale_count = sum(1 for item in products if item["sale"])
        count = sale_count or len(products)
        shared = {
            "count": count,
            "label": "items are on sale" if sale_count else "products are listed",
            "store": STORE_URL,
        }
        blocks = [_render(header, shared).strip()]
        for index, item in enumerate(products, start=1):
            original = item.get("original_price") or ""
            discount = item.get("discount") or ""
            percent = item.get("percent") or 0
            stock = item.get("stock")
            stock_text = stock if isinstance(stock, int) else ""
            mapping = {
                **shared,
                "n": index,
                "name": item["name"],
                "price": item["price"],
                "original": original,
                "compare": f" ~~{original}~~" if original else "",
                "discount": discount,
                "percent": percent,
                "save": (
                    f" (Save {discount}" + (f" · {percent}% off" if percent else "") + ")"
                    if discount
                    else ""
                ),
                "stock": stock_text,
                "stock_line": (
                    f"Only **{stock}** left in stock.\n"
                    if isinstance(stock, int) and 0 < stock <= lowstock
                    else ""
                ),
                "url": item.get("url") or STORE_URL,
                "image": item.get("image") or "",
            }
            blocks.append(_render(item_tpl, mapping).strip())
        blocks.append(_render(footer, shared).strip())
        return "\n\n".join(part for part in blocks if part)

    def _resolve_channel(self, ctx: commands.Context, token: str) -> Optional[discord.TextChannel]:
        token = token.strip()
        if token.startswith("<#") and token.endswith(">"):
            token = token[2:-1]
        if token.isdigit():
            found = ctx.guild.get_channel(int(token))
            return found if isinstance(found, discord.TextChannel) else None
        name = token.lstrip("#").lower()
        for channel in ctx.guild.text_channels:
            if channel.name.lower() == name:
                return channel
        return None

    async def _ping_message(self, guild: discord.Guild):
        raw = await self.config.guild(guild).ping()
        if not raw or raw == "off":
            return None, None
        if raw == "everyone":
            return "@everyone", discord.AllowedMentions(everyone=True)
        if raw == "here":
            return "@here", discord.AllowedMentions(everyone=True)
        role = guild.get_role(int(raw))
        if role is None:
            return None, None
        return role.mention, discord.AllowedMentions(roles=[role])

    async def collect_banners(self) -> List[str]:
        try:
            session = await self._get_session()
            headers = dict(HEADERS)
            headers["Accept"] = "text/html,application/xhtml+xml"
            async with session.get(HOME_URL, headers=headers, timeout=aiohttp.ClientTimeout(total=20)) as resp:
                if resp.status != 200:
                    return []
                html = await resp.text()
        except Exception:
            log.exception("AYANEO banner fetch failed")
            return []
        found = re.findall(r"https?://[^\"'\s>]+\.(?:png|jpe?g|webp)", html, re.I)
        banners = []
        for url in found:
            low = url.lower()
            if "logo" in low or "icon" in low:
                continue
            if any(key in low for key in ("banner", "swiper", "home_page")):
                banners.append(url)
        return list(dict.fromkeys(banners))

    async def _send_embeds(self, target: discord.TextChannel, embeds: List[discord.Embed]):
        for start in range(0, len(embeds), 10):
            await target.send(embeds=embeds[start : start + 10])
            await asyncio.sleep(0.4)

    async def _deliver(self, ctx, target, products, mode: str, do_ping: bool):
        conf = self.config.guild(ctx.guild)
        text = await self.build_text(ctx.guild, products)
        note = None
        if do_ping:
            mention, allowed = await self._ping_message(ctx.guild)
            if not mention:
                note = "No ping is set. Use `[p]ayasaleset ping @role`, `here`, or `everyone`."
            else:
                await target.send(mention, allowed_mentions=allowed)
        if mode == "code":
            for block in _pack(text):
                await target.send(block, allowed_mentions=discord.AllowedMentions.none())
                await asyncio.sleep(0.4)
            return note

        banner_color = int(await conf.banner_color())
        image_color = int(await conf.image_color())
        text_color = int(await conf.color())
        banner_count = max(0, min(int(await conf.banners() or 0), 5))
        image_count = max(0, min(int(await conf.images() or 0), 10))
        title = (await conf.title() or "").strip()
        embeds: List[discord.Embed] = []

        if banner_count:
            pool = await self.collect_banners()
            if pool:
                picks = random.sample(pool, min(banner_count, len(pool)))
                for url in picks:
                    cover = discord.Embed(color=banner_color, url=STORE_URL)
                    cover.set_image(url=url)
                    embeds.append(cover)

        shown = 0
        for item in products:
            if shown >= image_count:
                break
            if not item.get("image"):
                continue
            card = discord.Embed(
                title=item["name"][:256],
                url=item.get("url") or STORE_URL,
                color=image_color,
            )
            card.set_image(url=item["image"])
            embeds.append(card)
            shown += 1

        text_embeds = _text_embeds(text, text_color)
        if title and text_embeds:
            rendered = _render(title, {"count": len(products), "store": STORE_URL, "label": "items"})
            text_embeds[0].title = rendered[:256]
            text_embeds[0].url = STORE_URL
        embeds.extend(text_embeds)
        if embeds:
            await self._send_embeds(target, embeds)
        return note

    def _is_staff(self, member: discord.Member) -> bool:
        perms = member.guild_permissions
        return perms.manage_guild or perms.manage_messages or perms.administrator

    @commands.command(name="ayasale")
    @commands.guild_only()
    async def ayasale(self, ctx: commands.Context, *, text: str = ""):
        """
        Scrape AYANEO sales and post the template.

        [p]ayasale
        [p]ayasale code
        [p]ayasale #announcements
        [p]ayasale code #announcements ping

        Posts header banners, device images, then the sale text in embeds.
        `code` posts that same text in a code block for copy and paste.
        Channel targets and pings are staff-only.
        """
        mode = "send"
        do_ping = False
        target = None
        unknown = []
        for token in text.split():
            low = token.lower()
            if low == "code":
                mode = "code"
            elif low in {"copy", "preview"}:
                mode = "code"
            elif low == "send":
                mode = "send"
            elif low == "ping":
                do_ping = True
            elif target is None:
                found = self._resolve_channel(ctx, token)
                if found is None:
                    unknown.append(token)
                else:
                    target = found
            else:
                unknown.append(token)
        if unknown:
            return await ctx.send(
                "I don't know what to do with: "
                + ", ".join(f"`{token}`" for token in unknown)
                + ". Use `code`, `ping`, or a channel."
            )

        staff = self._is_staff(ctx.author)
        if not staff and (mode == "code" or do_ping or target is not None):
            return await ctx.send("Use `[p]ayasale` for the sale post. `code`, pings, and other channels are for staff.")
        if target is None:
            if staff:
                channel_id = await self.config.guild(ctx.guild).channel()
                target = ctx.guild.get_channel(channel_id) if channel_id else ctx.channel
            else:
                target = ctx.channel
        if not isinstance(target, discord.TextChannel):
            return await ctx.send("Could not find that channel.")

        perms = target.permissions_for(ctx.guild.me)
        if not perms.send_messages or (mode != "code" and not perms.embed_links):
            return await ctx.send(f"I need **Send Messages** and **Embed Links** in {target.mention}.")

        async with ctx.typing():
            minpercent = int(await self.config.guild(ctx.guild).minpercent() or 0)
            products = await self.scrape_store(minpercent)
        if not products:
            return await ctx.send(
                "No products found. The AYANEO store API did not return any items. "
                f"You can still check {STORE_URL} manually."
            )

        note = await self._deliver(ctx, target, products, mode, do_ping)
        bits = []
        if target != ctx.channel:
            bits.append(f"Posted to {target.mention} ({mode}, {len(products)} scraped).")
        if note:
            bits.append(note)
        if bits:
            await ctx.send(" ".join(bits))

    @commands.group(name="ayasaleset", invoke_without_command=True)
    @commands.guild_only()
    @commands.admin_or_permissions(manage_guild=True)
    async def ayasaleset(self, ctx: commands.Context):
        """Configure colors, templates, banners, device images, and how many deals to post."""
        await ctx.send_help()

    @ayasaleset.command(name="show")
    async def show_template(self, ctx: commands.Context):
        """Show every current setting and template."""
        conf = self.config.guild(ctx.guild)
        ping = await conf.ping()
        channel_id = await conf.channel()
        channel = ctx.guild.get_channel(channel_id) if channel_id else None
        if ping in (None, "off"):
            ping_text = "off"
        elif ping in ("everyone", "here"):
            ping_text = f"@{ping}"
        else:
            role = ctx.guild.get_role(int(ping))
            ping_text = role.mention if role else "missing role"
        panel = discord.Embed(title="AYANEO sale settings", color=int(await conf.color()))
        panel.add_field(name="Deals to grab", value=str(await conf.limit()), inline=True)
        panel.add_field(name="Header banners", value=str(await conf.banners()), inline=True)
        panel.add_field(name="Device images", value=str(await conf.images()), inline=True)
        panel.add_field(name="Text color", value=_hex(await conf.color()), inline=True)
        panel.add_field(name="Banner color", value=_hex(await conf.banner_color()), inline=True)
        panel.add_field(name="Image color", value=_hex(await conf.image_color()), inline=True)
        panel.add_field(name="Low stock at", value=str(await conf.lowstock()), inline=True)
        panel.add_field(name="Min percent off", value=str(await conf.minpercent()), inline=True)
        panel.add_field(name="Ping", value=ping_text, inline=True)
        panel.add_field(
            name="Channel",
            value=channel.mention if channel else "current channel",
            inline=False,
        )
        panel.set_footer(text="[p]ayasale posts embeds. [p]ayasale code is the copyable version.")
        await ctx.send(embed=panel)
        title = await conf.title()
        for name, value in (
            ("title", title or "(none)"),
            ("header", await conf.header()),
            ("item", await conf.item()),
            ("footer", await conf.footer()),
        ):
            await ctx.send(f"**{name}**\n```\n{value}\n```")
        await ctx.send(PLACEHOLDERS)

    async def _sample(self):
        return {
            "count": 1,
            "label": "items are on sale",
            "store": STORE_URL,
            "n": 1,
            "name": "Sample",
            "price": "$1",
            "original": "$2",
            "compare": " ~~$2~~",
            "discount": "$1",
            "save": " (Save $1 · 50% off)",
            "percent": 50,
            "stock": 10,
            "stock_line": "Only **10** left in stock.\n",
            "url": STORE_URL,
            "image": "https://www.ayaneo.com/",
        }

    async def _set_part(self, ctx: commands.Context, part: str, text: str):
        text = text.replace("\\n", "\n").strip()
        if part != "title" and not text:
            return await ctx.send(f"Give the new {part} text, or `[p]ayasaleset show` to view it.")
        if len(text) > 1500:
            return await ctx.send("Keep that template under 1500 characters.")
        try:
            _render(text or " ", await self._sample())
        except commands.BadArgument as exc:
            return await ctx.send(str(exc))
        await getattr(self.config.guild(ctx.guild), part).set(text)
        await ctx.send(f"{part.capitalize()} saved.")

    @ayasaleset.command(name="title")
    async def set_title(self, ctx: commands.Context, *, text: str = ""):
        """Embed title on the sale text. Empty clears it. Placeholders: `{count}` `{store}`."""
        await self._set_part(ctx, "title", text)

    @ayasaleset.command(name="header")
    async def set_header(self, ctx: commands.Context, *, text: str = ""):
        """Set the header. Example: `[p]ayasaleset header 🔥 [SHOP THE SALE]({store})`"""
        await self._set_part(ctx, "header", text)

    @ayasaleset.command(name="item")
    async def set_item(self, ctx: commands.Context, *, text: str = ""):
        """Set the per-product line. Name and price sit together by default."""
        await self._set_part(ctx, "item", text)

    @ayasaleset.command(name="footer")
    async def set_footer(self, ctx: commands.Context, *, text: str = ""):
        """Set the footer."""
        await self._set_part(ctx, "footer", text)

    @ayasaleset.command(name="color")
    async def set_color(self, ctx: commands.Context, which: str, hexcode: str = ""):
        """
        Set an embed color.

        `[p]ayasaleset color text #E63946`
        `[p]ayasaleset color banner #111111`
        `[p]ayasaleset color image #222222`
        `[p]ayasaleset color all #1A1A1A`
        `[p]ayasaleset color #E63946` sets the text color.
        """
        names = {"text": "color", "banner": "banner_color", "image": "image_color", "images": "image_color"}
        if not hexcode:
            hexcode = which
            which = "text"
        which = which.lower()
        try:
            if which == "all":
                value = _parse_color(hexcode)
                conf = self.config.guild(ctx.guild)
                await conf.color.set(value)
                await conf.banner_color.set(value)
                await conf.image_color.set(value)
                return await ctx.send(f"All embed colors set to `{_hex(value)}`.")
            key = names.get(which)
            if key is None:
                return await ctx.send("Use `text`, `banner`, `image`, or `all`.")
            value = _parse_color(hexcode)
        except commands.BadArgument as exc:
            return await ctx.send(str(exc))
        await getattr(self.config.guild(ctx.guild), key).set(value)
        await ctx.send(f"{which.capitalize()} color set to `{_hex(value)}`.")

    @ayasaleset.command(name="limit")
    async def set_limit(self, ctx: commands.Context, limit: int):
        """How many deals to include, from 1 to 40."""
        if not 1 <= limit <= 40:
            return await ctx.send("Use a number from 1 to 40.")
        await self.config.guild(ctx.guild).limit.set(limit)
        await ctx.send(f"Deals to grab set to **{limit}**.")

    @ayasaleset.command(name="banners")
    async def set_banners(self, ctx: commands.Context, count: int):
        """How many random ayaneo.com header banners to post, from 0 to 5."""
        if not 0 <= count <= 5:
            return await ctx.send("Use a number from 0 to 5.")
        await self.config.guild(ctx.guild).banners.set(count)
        await ctx.send(f"Header banners to grab set to **{count}**.")

    @ayasaleset.command(name="images")
    async def set_images(self, ctx: commands.Context, count: int):
        """How many device images to post from the deals, from 0 to 10."""
        if not 0 <= count <= 10:
            return await ctx.send("Use a number from 0 to 10.")
        await self.config.guild(ctx.guild).images.set(count)
        await ctx.send(f"Device images to grab set to **{count}**.")

    @ayasaleset.command(name="lowstock")
    async def set_lowstock(self, ctx: commands.Context, count: int):
        """Show the stock line when this many or fewer are left. 0 hides it."""
        if not 0 <= count <= 500:
            return await ctx.send("Use a number from 0 to 500.")
        await self.config.guild(ctx.guild).lowstock.set(count)
        await ctx.send(f"Low-stock line shows at **{count}** or fewer.")

    @ayasaleset.command(name="minpercent")
    async def set_minpercent(self, ctx: commands.Context, percent: int):
        """Only include deals at least this percent off. 0 keeps every sale."""
        if not 0 <= percent <= 90:
            return await ctx.send("Use a number from 0 to 90.")
        await self.config.guild(ctx.guild).minpercent.set(percent)
        await ctx.send(f"Minimum discount set to **{percent}%**.")

    @ayasaleset.command(name="reset")
    async def reset_template(self, ctx: commands.Context):
        """Restore templates, colors, counts, and ping. The channel is left alone."""
        conf = self.config.guild(ctx.guild)
        await conf.header.set(DEFAULT_HEADER)
        await conf.item.set(DEFAULT_ITEM)
        await conf.footer.set(DEFAULT_FOOTER)
        await conf.title.set("")
        await conf.mode.set("send")
        await conf.ping.clear()
        await conf.limit.set(24)
        await conf.banners.set(1)
        await conf.images.set(3)
        await conf.color.set(0x1A1A1A)
        await conf.banner_color.set(0x1A1A1A)
        await conf.image_color.set(0x1A1A1A)
        await conf.lowstock.set(30)
        await conf.minpercent.set(0)
        await ctx.send("Settings reset. The default channel was left as it is.")

    @ayasaleset.command(name="ping")
    async def set_ping(self, ctx: commands.Context, target: str = ""):
        """
        Who to ping when a post includes `ping`. Off by default.

        `[p]ayasaleset ping off`
        `[p]ayasaleset ping @Deals`
        `[p]ayasaleset ping here`
        `[p]ayasaleset ping everyone`
        """
        if not target or target.lower() in {"off", "none", "clear"}:
            await self.config.guild(ctx.guild).ping.clear()
            return await ctx.send("Ping cleared. Posts will not mention anyone.")
        low = target.lower()
        if low in {"everyone", "here"}:
            await self.config.guild(ctx.guild).ping.set(low)
            return await ctx.send(f"Ping set to @{low}. It is only used when you add `ping`.")
        if not ctx.message.role_mentions:
            return await ctx.send("Mention a role, or use `here`, `everyone`, or `off`.")
        role = ctx.message.role_mentions[0]
        await self.config.guild(ctx.guild).ping.set(str(role.id))
        await ctx.send(f"Ping set to {role.mention}. It is only used when you add `ping`.")

    @ayasaleset.command(name="channel")
    async def set_channel(self, ctx: commands.Context, channel: Optional[discord.TextChannel] = None):
        """Set the default channel for `[p]ayasale`. Leave empty to clear."""
        if channel is None:
            await self.config.guild(ctx.guild).channel.clear()
            await ctx.send("Default channel cleared. `[p]ayasale` will post in the current channel.")
        else:
            await self.config.guild(ctx.guild).channel.set(channel.id)
            await ctx.send(f"Default channel set to {channel.mention}.")
