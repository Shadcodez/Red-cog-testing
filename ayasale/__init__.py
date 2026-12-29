from .ayasale import AyaSale

async def setup(bot):
    await bot.add_cog(AyaSale(bot))
