import aiohttp
import asyncio
import logging
from typing import Dict, List, Optional, Union
from urllib.parse import urlencode

import discord
from redbot.core import Config, commands

log = logging.getLogger("red.ayasale")

GOODS_API = "https://www.ayaneo.com/store/getShopifyGoodsList"
SHOP_JSON = "https://shop.ayaneo.com/products.json"
HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
        "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36"
    ),
    "Accept": "application/json, text/plain, */*",
    "Referer": "https://www.ayaneo.com/store",
    "Accept-Language": "en-US,en;q=0.9",
}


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


class AyaSale(commands.Cog):
    """Scrape the AYANEO store and post sale updates."""

    def __init__(self, bot):
        self.bot = bot
        self.config = Config.get_conf(self, identifier=9876543210123, force_registration=True)
        self.config.register_guild(channel=None)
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
            "url": f"https://shop.ayaneo.com/products/{handle}" if handle else "https://www.ayaneo.com/store",
            "image": image,
            "sale": on_sale,
        }

    async def scrape_store(self) -> List[dict]:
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
        sales = [item for item in unique if item["sale"]]
        return (sales or unique)[:24]

    def format_newsletter_embeds(self, products: List[dict]) -> List[discord.Embed]:
        color = 0x1A1A1A
        sale_count = sum(1 for item in products if item["sale"])
        header = discord.Embed(
            title="AYANEO Store — Current Deals",
            description=(
                "**Dear AYANEO Fans,**\n"
                f"Live prices from the official store. **{sale_count or len(products)}** "
                f"{'items are on sale' if sale_count else 'products are listed'} right now. "
                "Stock moves fast — once a deal is gone, it is gone.\n\n"
                "[SHOP THE SALE](https://www.ayaneo.com/store)"
            ),
            color=color,
            url="https://www.ayaneo.com/store",
        )
        image = next((item.get("image") for item in products if item.get("image")), None)
        if image:
            header.set_image(url=image)
        header.set_footer(text="Live data from ayaneo.com/store · Prices can change")
        embeds = [header]

        deals = discord.Embed(title="Don't Miss These Deals", color=color)
        for index, item in enumerate(products, start=1):
            value = f"**{item['price']}**"
            if item.get("original_price"):
                value += f" ~~{item['original_price']}~~"
            if item.get("discount"):
                value += f" (Save {item['discount']}"
                if item.get("percent"):
                    value += f" · {item['percent']}% off"
                value += ")"
            stock = item.get("stock")
            if isinstance(stock, int) and 0 < stock <= 30:
                value += f"\nOnly **{stock}** left in stock."
            value += f"\n[View Product]({item['url']})"
            deals.add_field(name=f"{index}. {item['name']}"[:256], value=value[:1024], inline=False)
            if len(deals.fields) >= 6:
                embeds.append(deals)
                deals = discord.Embed(color=color)
        if deals.fields:
            embeds.append(deals)

        embeds.append(
            discord.Embed(
                title="Don't Miss Out",
                description=(
                    "These are the prices listed on the AYANEO store at the time of this post. "
                    "Limited stock on several models — order soon if you have been waiting.\n\n"
                    "[Explore more on the AYANEO website](https://www.ayaneo.com/)"
                ),
                color=color,
            )
        )
        return embeds

    @commands.command(name="ayasale")
    @commands.guild_only()
    @commands.admin_or_permissions(manage_guild=True)
    async def ayasale(self, ctx: commands.Context, channel: Optional[Union[discord.TextChannel, int]] = None):
        """
        Scrape the AYANEO store and post current deals.

        [p]ayasale
        [p]ayasale #announcements
        [p]ayasale 1234567890
        """
        if channel is None:
            channel_id = await self.config.guild(ctx.guild).channel()
            target = ctx.guild.get_channel(channel_id) if channel_id else ctx.channel
        elif isinstance(channel, int):
            target = ctx.guild.get_channel(channel)
        else:
            target = channel

        if not target:
            return await ctx.send("Could not find that channel.")

        perms = target.permissions_for(ctx.guild.me)
        if not perms.send_messages or not perms.embed_links:
            return await ctx.send(f"I need **Send Messages** and **Embed Links** in {target.mention}.")

        async with ctx.typing():
            products = await self.scrape_store()

        if not products:
            return await ctx.send(
                "No products found. The AYANEO store API did not return any items. "
                "You can still check https://www.ayaneo.com/store manually."
            )

        for embed in self.format_newsletter_embeds(products):
            await target.send(embed=embed)
            await asyncio.sleep(0.4)

        if target != ctx.channel:
            await ctx.send(f"Sale update posted to {target.mention} ({len(products)} items).")

    @commands.group(name="ayasaleset", invoke_without_command=True)
    @commands.guild_only()
    @commands.admin_or_permissions(manage_guild=True)
    async def ayasaleset(self, ctx: commands.Context):
        """Settings for the AYANEO sale scraper."""
        await ctx.send_help()

    @ayasaleset.command(name="channel")
    async def set_channel(self, ctx: commands.Context, channel: Optional[discord.TextChannel] = None):
        """Set the default channel for [p]ayasale. Leave empty to clear."""
        if channel is None:
            await self.config.guild(ctx.guild).channel.clear()
            await ctx.send("Default channel cleared. `[p]ayasale` will post in the current channel.")
        else:
            await self.config.guild(ctx.guild).channel.set(channel.id)
            await ctx.send(f"Default channel set to {channel.mention}.")
