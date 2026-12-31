import asyncio
from typing import Optional

import discord
from discord.ext import commands


async def register_help_dynamic_items(bot: commands.Bot) -> None:
    items = [HelpCategorySelect]
    from config.env import settings

    if settings.slack_discord_linking:
        from config.db import mongo_db
        from services.slack_discord_links import ensure_link_indexes

        await asyncio.to_thread(ensure_link_indexes, mongo_db)
        items.append(SlackConnectionButton)
    bot.add_dynamic_items(*items)


class HelpCategorySelect(
    discord.ui.DynamicItem[discord.ui.Select],
    template=r"help:category",
):
    def __init__(
        self,
        current_value: str,
        *,
        select: Optional[discord.ui.Select] = None,
    ) -> None:
        from views.HelpView import _CATEGORY_OPTIONS

        if select is None:
            options = [
                discord.SelectOption(
                    label=option.label,
                    value=option.value,
                    description=option.description,
                    emoji=option.emoji,
                    default=option.value == current_value,
                )
                for option in _CATEGORY_OPTIONS
            ]
            select = discord.ui.Select(
                placeholder="Browse a category...",
                min_values=1,
                max_values=1,
                options=options,
                custom_id="help:category",
            )

        super().__init__(select)

    @classmethod
    async def from_custom_id(
        cls,
        interaction: discord.Interaction,
        item: discord.ui.Item,
        match,
        /,
    ) -> "HelpCategorySelect":
        del interaction, match
        if not isinstance(item, discord.ui.Select):
            raise TypeError("Help categories must use a select component.")
        return cls("", select=item)

    async def callback(self, interaction: discord.Interaction) -> None:
        from embeds.SettingsEmbeds import SettingsEmbeds
        from views.HelpView import HelpView, _EMBED_FOR_CATEGORY

        values = self.item.values
        selected = values[0] if values else "quick_start"
        builder = _EMBED_FOR_CATEGORY.get(
            selected,
            SettingsEmbeds.help_welcome_embed,
        )
        await interaction.response.edit_message(
            embed=builder(),
            view=HelpView(category=selected),
        )


class SlackConnectionButton(
    discord.ui.DynamicItem[discord.ui.Button],
    template=r"slack:connection",
):
    def __init__(self) -> None:
        super().__init__(
            discord.ui.Button(
                label="Slack connection",
                style=discord.ButtonStyle.secondary,
                custom_id="slack:connection",
            )
        )

    @classmethod
    async def from_custom_id(
        cls,
        interaction: discord.Interaction,
        item: discord.ui.Item,
        match,
        /,
    ) -> "SlackConnectionButton":
        del interaction, item, match
        return cls()

    async def callback(self, interaction: discord.Interaction) -> None:
        from config.env import settings
        from services.slack_discord_links import discord_link
        from views.SlackLinkView import SlackLinkView

        await interaction.response.defer(ephemeral=True)
        if not settings.slack_discord_linking:
            await interaction.followup.send(
                "Slack connection is not enabled on this bot.",
                ephemeral=True,
            )
            return
        try:
            from config.db import mongo_db

            link = await asyncio.to_thread(
                discord_link, mongo_db, interaction.user.id
            )
        except Exception:
            await interaction.followup.send(
                "Slack connection is unavailable right now. Try again later.",
                ephemeral=True,
            )
            return
        if link is None:
            content = (
                "Connect one Discord personal list to Slack. "
                "Choose **Enter code** and paste the private code from "
                "Slack App Home."
            )
            view = SlackLinkView(interaction.user.id, db=mongo_db)
        elif link.get("state") == "active":
            content = (
                "Slack connection is active for workspace "
                f"`{link.get('team')}` and user `{link.get('user')}`."
            )
            view = SlackLinkView(interaction.user.id, link=link, db=mongo_db)
        elif link.get("state") == "awaiting":
            content = (
                "Waiting for Slack confirmation for workspace "
                f"`{link.get('team')}` and user `{link.get('user')}`. "
                "Return to Slack App Home and choose **Confirm**."
            )
            view = SlackLinkView(interaction.user.id, link=link, db=mongo_db)
        else:
            content = (
                "Slack connection is pending for workspace "
                f"`{link.get('team')}` and user `{link.get('user')}`. "
                "Choose **Choose list** to continue."
            )
            view = SlackLinkView(interaction.user.id, link=link, db=mongo_db)
        await interaction.followup.send(
            content=content,
            view=view,
            ephemeral=True,
        )
