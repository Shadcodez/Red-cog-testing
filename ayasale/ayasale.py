import aiohttp
import discord
from bs4 import BeautifulSoup
from redbot.core import commands, Config
from typing import Optional, Union, List, Dict
import re
import asyncio

class AyaSale(commands.Cog):
    """Scrape AYANEO store for current products/sales and post rich Discord updates in newsletter style."""

    def __init__(self, bot):
        self.bot = bot
        self.config = Config.get_conf(self, identifier=9876543210123, force_registration=True)
        self.config.register_guild(channel=None)
        self.session = aiohttp.ClientSession()

    def cog_unload(self):
        self.bot.loop.create_task(self.session.close())

    async def scrape_store(self) -> List[Dict]:
        """Scrape both the main store and shop.ayaneo.com for products and sales."""
        headers = {
            "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36",
            "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
            "Accept-Language": "en-US,en;q=0.9",
        }
        products: List[Dict] = []

        # --- Main store: https://www.ayaneo.com/store ---
        try:
            async with self.session.get("https://www.ayaneo.com/store", headers=headers, timeout=30) as resp:
                if resp.status == 200:
                    html = await resp.text()
                    soup = BeautifulSoup(html, "html.parser")

                    # Pattern: <a href="/goods/ID"> then name text then price
                    for a in soup.find_all("a", href=re.compile(r"/goods/\d+")):
                        href = a.get("href", "")
                        full_url = "https://www.ayaneo.com" + href if href.startswith("/") else href

                        # Walk siblings / parent text for name + price
                        parent = a.parent
                        text_blob = parent.get_text(" ", strip=True) if parent else a.get_text(" ", strip=True)
                        # Also check next siblings
                        next_texts = []
                        sib = a.next_sibling
                        for _ in range(6):
                            if sib is None:
                                break
                            if isinstance(sib, str):
                                t = sib.strip()
                                if t:
                                    next_texts.append(t)
                            elif hasattr(sib, "get_text"):
                                t = sib.get_text(strip=True)
                                if t:
                                    next_texts.append(t)
                            sib = sib.next_sibling

                        combined = " ".join([text_blob] + next_texts)
                        # Extract name (longest non-price line) and price
                        lines = [ln.strip() for ln in re.split(r"[\n•*]", combined) if ln.strip()]
                        name = ""
                        price = None
                        for ln in lines:
                            if re.search(r"\$\s*[\d,.]+", ln) and not price:
                                price = re.search(r"\$\s*[\d,]+", ln).group(0).replace(" ", "")
                            elif len(ln) > 4 and not re.search(r"\$|goods|http", ln, re.I) and not name:
                                name = re.sub(r"\s*\+\s*$", "", ln).strip()

                        if not name:
                            # Fallback: use link text or nearby
                            name = a.get_text(strip=True) or "AYANEO Product"
                            name = re.sub(r"\s*\+\s*$", "", name).strip()

                        if name and price and len(name) > 2:
                            # Clean name
                            name = re.sub(r"\s+", " ", name)[:180]
                            if not any(p["name"].lower() == name.lower() for p in products):
                                products.append({
                                    "name": name,
                                    "price": price,
                                    "url": full_url,
                                    "sale": False,  # main store rarely marks sales clearly
                                    "source": "main",
                                    "original_price": None,
                                    "discount": None,
                                })
        except Exception:
            pass

        # --- Shopify shop for clearer sale data ---
        try:
            async with self.session.get("https://shop.ayaneo.com/", headers=headers, timeout=30) as resp:
                if resp.status == 200:
                    html = await resp.text()
                    soup = BeautifulSoup(html, "html.parser")
                    for card in soup.select(".grid-product, .product-card, [class*='grid-product']"):
                        title_el = card.select_one("a[href*='/products/']")
                        if not title_el:
                            continue
                        name = title_el.get_text(strip=True)
                        name = re.sub(r"—.*$|Sale price|Regular price", "", name, flags=re.I).strip()
                        name = re.sub(r"\s+", " ", name)[:180]
                        if not name or len(name) < 3:
                            continue

                        href = title_el.get("href", "")
                        if href and not href.startswith("http"):
                            href = "https://shop.ayaneo.com" + href

                        text = card.get_text(" ", strip=True)
                        prices = re.findall(r"\$[\d,]+", text)
                        sale_price = prices[0] if prices else None
                        original = prices[1] if len(prices) > 1 else None
                        save_m = re.search(r"Save\s*(\$[\d,]+)", text, re.I)
                        discount = save_m.group(1) if save_m else None
                        is_sale = bool(re.search(r"Sale price|Save\s*\$", text, re.I))

                        if name and sale_price and not any(p["name"].lower() == name.lower() for p in products):
                            products.append({
                                "name": name,
                                "price": sale_price,
                                "original_price": original,
                                "discount": discount,
                                "url": href or "https://shop.ayaneo.com/",
                                "sale": is_sale,
                                "source": "shop",
                            })
        except Exception:
            pass

        # Deduplicate, prioritize sales
        unique = []
        seen = set()
        for p in products:
            key = p["name"].lower().strip()
            if key and key not in seen:
                seen.add(key)
                unique.append(p)
        unique.sort(key=lambda x: (not x.get("sale", False), x["name"].lower()))
        return unique[:30]

    async def format_newsletter_embeds(self, products: List[Dict]) -> List[discord.Embed]:
        """Build multi-embed posts matching the AYANEO newsletter style."""
        embeds: List[discord.Embed] = []
        color = 0x1a1a1a  # dark like the email

        # Header
        header = discord.Embed(
            title="Only 3 Days Left! AYANEO's Final Sale of 2026 Ends Soon!",
            description=(
                "**Dear AYANEO Fans,**\n"
                "The countdown is on! AYANEO's Christmas & New Year Sale is coming to an end, and there are **ONLY 3 DAYS LEFT!**\n"
                "Running from December 12, 2026, through January 1, 2027, this is officially **AYANEO's FINAL SALE OF 2026!**\n\n"
                "\U0001f6d2 [SHOP THE SALE](https://www.ayaneo.com/store)\n\n"
                "Some deals are already running low on stock, and several products are down to their final units. "
                "If you've been waiting for the right moment to grab your favorite AYANEO device, now is the time. Don't let this last chance slip away!"
            ),
            color=color,
            url="https://www.ayaneo.com/store",
        )
        header.set_footer(text="AYANEO Newsletter · Live store data")
        embeds.append(header)

        # Deals
        deals = discord.Embed(title="\U0001f525 Don't Miss These Final Deals!", color=color)
        count = 1
        for item in products[:12]:
            name = item["name"]
            value = f"**{item['price']}**"
            if item.get("original_price") and item["original_price"] != item["price"]:
                value += f" ~~{item['original_price']}~~"
            if item.get("discount"):
                value += f" (Save {item['discount']})"
            if item.get("sale"):
                value += " • Sale"
            value += f"\n[View Product]({item['url']})"
            deals.add_field(name=f"{count}. {name}", value=value, inline=False)
            count += 1
            if len(deals.fields) >= 6:
                embeds.append(deals)
                deals = discord.Embed(color=color)
        if deals.fields:
            embeds.append(deals)

        # Footer
        footer = discord.Embed(
            title="\u23f0 Final 3 Days – Don't Miss Out!",
            description=(
                "This is your last opportunity to enjoy these special prices before our 2026 sale comes to a close on **January 1, 2027**.\n"
                "With limited stock remaining on several models, we strongly recommend placing your order as soon as possible.\n\n"
                "Thank you for being part of the AYANEO community throughout 2026. Your support means a lot to us, and we're looking forward to bringing you even more exciting gaming devices in 2027!\n\n"
                "**Wishing everyone a Happy New Year!** \U0001f384\U0001f389\n"
                "[Explore more on AYANEO official website](https://www.ayaneo.com/)"
            ),
            color=color,
        )
        embeds.append(footer)
        return embeds

    @commands.command(name="ayasale")
    @commands.guild_only()
    @commands.admin_or_permissions(manage_guild=True)
    async def ayasale(self, ctx: commands.Context, channel: Optional[Union[discord.TextChannel, int]] = None, *, flags: str = ""):
        """
        Scrape AYANEO store and post a full featured sale update in the requested channel.

        Usage:
        [p]ayasale                     → post in current or default channel
        [p]ayasale #announcements      → post in that channel
        [p]ayasale 1234567890          → post by channel ID
        [p]ayasale #channel ai         → optional AI flag (uses rich scrape formatting)

        Works with or without AI. Pure scraping is the reliable path.
        """
        target = None
        if channel is None:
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

        me = ctx.guild.me
        perms = target.permissions_for(me)
        if not perms.send_messages or not perms.embed_links:
            return await ctx.send(f"I need **Send Messages** and **Embed Links** in {target.mention}.")

        async with ctx.typing():
            products = await self.scrape_store()

        if not products:
            return await ctx.send(
                "No products found (store page structure may have changed or the request was blocked). "
                "You can still check https://www.ayaneo.com/store manually."
            )

        embeds = await self.format_newsletter_embeds(products)

        for emb in embeds:
            await target.send(embed=emb)
            await asyncio.sleep(0.4)

        if target != ctx.channel:
            await ctx.send(f"Full sale update posted to {target.mention} ({len(products)} products scraped).")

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
