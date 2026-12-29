from redbot.core.bot import Red

from .githubmonitor import GitHubMonitor

async def setup(bot: Red) -> None:
    await bot.add_cog(GitHubMonitor(bot))
