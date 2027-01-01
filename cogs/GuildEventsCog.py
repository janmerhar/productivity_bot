import discord
from discord.ext import commands

from embeds.SettingsEmbeds import SettingsEmbeds


class GuildEventsCog(commands.Cog):
    def __init__(self, client: commands.Bot) -> None:
        self.client = client

    @commands.Cog.listener()
    async def on_ready(self) -> None:
        print("GuildEventsCog cog loaded")

    async def _find_inviter(self, guild: discord.Guild) -> discord.Member | None:
        try:
            async for entry in guild.audit_logs(
                action=discord.AuditLogAction.bot_add, limit=5
            ):
                if entry.target.id == self.client.user.id:
                    return entry.user
        except discord.Forbidden:
            pass
        return guild.owner

    async def _send_info_embed(self, guild: discord.Guild) -> None:
        channels = [guild.system_channel, *guild.text_channels]
        tried_channel_ids: set[int] = set()
        for channel in channels:
            if channel is None or channel.id in tried_channel_ids:
                continue
            tried_channel_ids.add(channel.id)
            permissions = channel.permissions_for(guild.me)
            if not (
                permissions.view_channel
                and permissions.send_messages
                and permissions.embed_links
            ):
                continue
            try:
                await channel.send(embed=SettingsEmbeds.info_embed())
                return
            except discord.Forbidden:
                continue

    @commands.Cog.listener()
    async def on_guild_join(self, guild: discord.Guild) -> None:
        await self._send_info_embed(guild)

        inviter = await self._find_inviter(guild)
        if inviter is None:
            return
        try:
            await inviter.send(embed=SettingsEmbeds.info_embed())
        except discord.Forbidden:
            pass


async def setup(client: commands.Bot) -> None:
    await client.add_cog(GuildEventsCog(client))
