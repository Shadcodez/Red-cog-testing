import aiohttp
import discord
from bs4 import BeautifulSoup
from redbot.core import commands, Config
from redbot.core.utils.chat_formatting import pagify
from typing import Optional, Union
import re

class AyaSale(commands.Cog):
    """Scrape AYANEO store for current sale items and post them."""

    def __init__(self, bot):
        self.bot = bot
        self.config = Config.get_conf(self, identifier=9876543210123, force_registration=True)
        self.config.register_guild(channel=None)
        self.session = aiohttp.ClientSession()

    def cog_unload(self):
        self.bot.loop.create_task(self.session.close())

    async def scrape_sales(self) -> list[dict]:
        """Scrape shop.ayaneo.com for products currently on sale."""
        url = "https://shop.ayaneo.com/"
        headers = {
            "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36"
        }

        sales = []
        try:
            async with self.session.get(url, headers=headers, timeout=20) as resp:
                if resp.status != 200:
                    return []
                html = await resp.text()
        except Exception:
            return []

        soup = BeautifulSoup(html, "html.parser")

        # Look for product cards / grid items
        products = soup.select(".grid-product, .product-card, .grid__item, [class*='product']")

        for product in products:
            # Skip if no clear sale indicator
            sale_badge = product.select_one(".badge--sale, .sale-badge, [class*='sale'], .price--on-sale")
            save_text = product.find(string=re.compile(r"Save\s*\$", re.I))
            sale_price_el = product.select_one(".price--sale, .sale-price, [class*='sale-price']")

            if not (sale_badge or save_text or sale_price_el):
                # Also check for "Sale price" text near a price
                if not product.find(string=re.compile(r"Sale price", re.I)):
                    continue

            # Title / Name
            title_el = product.select_one("a[href*='/products/'], .grid-product__title, .product-card__title, h3, h2")
            if not title_el:
                continue
            name = title_el.get_text(strip=True)
            # Clean up common trailing junk
            name = re.sub(r"—.*$", "", name).strip()
            name = re.sub(r"Sale price|Regular price", "", name, flags=re.I).strip()

            # Link
            link_el = product.select_one("a[href*='/products/']")
            href = link_el["href"] if link_el else None
            if href and not href.startswith("http"):
                href = "https://shop.ayaneo.com" + href

            # Prices
            prices = product.select(".price, .money, [class*='price']")
            price_texts = [p.get_text(strip=True) for p in prices if p.get_text(strip=True)]

            sale_price = None
            original_price = None
            discount = None

            for t in price_texts:
                if re.search(r"\$[\d,.]+", t):
                    if "Sale" in t or sale_price is None:
                        sale_price = re.search(r"\$[\d,.]+", t).group(0)
                    else:
                        original_price = re.search(r"\$[\d,.]+", t).group(0)

            if save_text:
                m = re.search(r"Save\s*(\$[\d,.]+)", str(save_text), re.I)
                if m:
                    discount = m.group(1)

            # Fallback: look for any two prices
            money_matches = re.findall(r"\$[\d,.]+", product.get_text())
            if len(money_matches) >= 2 and not sale_price:
                sale_price = money_matches[0]
                original_price = money_matches[1]
            elif money_matches and not sale_price:
                sale_price = money_matches[0]

            if not name or not sale_price:
                continue

            # Avoid duplicates
            if any(s["name"] == name for s in sales):
                continue

            sales.append({
                "name": name,
                "sale_price": sale_price,
                "original_price": original_price,
                "discount": discount,
                "url": href or "https://shop.ayaneo.com/"
            })

        return sales

    @commands.command(name="ayasale")
    @commands.guild_only()
    @commands.admin_or_permissions(manage_guild=True)
    async def ayasale(self, ctx: commands.Context, channel: Optional[Union[discord.TextChannel, int]] = None):
        """
        Scrape AYANEO store for current sale items and post them.

        Usage:
        [p]ayasale                  → post in current channel
        [p]ayasale #announcements   → post in that channel
        [p]ayasale 1234567890       → post by channel ID
        """
        target = None
        if channel is None:
            # Use configured channel or current
            ch_id = await self.config.guild(ctx.guild).channel()
            if ch_id:
                target = ctx.guild.get_channel(ch_id)
            if not target:
                target = ctx.channel
        elif isinstance(channel, int):
            target = ctx.guild.get_channel(channel)
        else:
            target = channel

        if not target:
            return await ctx.send("Could not find that channel.")

        if not target.permissions_for(ctx.guild.me).send_messages:
            return await ctx.send(f"I don't have permission to send messages in {target.mention}.")

        async with ctx.typing():
            sales = await self.scrape_sales()

        if not sales:
            return await ctx.send(
                "No sale items found (or the store page structure changed). "
                "You can still manually check https://shop.ayaneo.com/"
            )

        # Build embed(s)
        embeds = []
        current = discord.Embed(
            title="🔥 AYANEO Current Sale Items",
            description="Live scrape from the official store • [Visit Store](https://shop.ayaneo.com/)",
            color=0xE63946,
            url="https://shop.ayaneo.com/"
        )
        current.set_footer(text="Data may change • Prices shown as listed on the store")

        for item in sales:
            value = f"**{item['sale_price']}**"
            if item.get("original_price"):
                value += f" ~~{item['original_price']}~~"
            if item.get("discount"):
                value += f" (Save {item['discount']})"
            value += f"\n[View Product]({item['url']})"

            current.add_field(name=item["name"][:256], value=value, inline=False)

            if len(current.fields) >= 20:  # Discord limit
                embeds.append(current)
                current = discord.Embed(color=0xE63946)

        if current.fields:
            embeds.append(current)

        for i, emb in enumerate(embeds):
            if i == 0:
                await target.send(embed=emb)
            else:
                await target.send(embed=emb)

        if target != ctx.channel:
            await ctx.send(f"Sale list posted to {target.mention} ({len(sales)} items).")

    @commands.group(name="ayasaleset", invoke_without_command=True)
    @commands.guild_only()
    @commands.admin_or_permissions(manage_guild=True)
    async def ayasaleset(self, ctx: commands.Context):
        """Settings for the AYANEO sale scraper."""
        await ctx.send_help()

    @ayasaleset.command(name="channel")
    async def set_channel(self, ctx: commands.Context, channel: Optional[discord.TextChannel] = None):
        """Set the default channel for [p]ayasale (leave empty to clear)."""
        if channel is None:
            await self.config.guild(ctx.guild).channel.clear()
            await ctx.send("Default channel cleared. `[p]ayasale` will post in the current channel.")
        else:
            await self.config.guild(ctx.guild).channel.set(channel.id)
            await ctx.send(f"Default channel set to {channel.mention}.")
