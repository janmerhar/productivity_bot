import asyncio
from typing import Awaitable, Callable, Optional

import discord

from classes.UserSettingsFunctions import UserSettingsFunctions
from views.TimezoneModal import TimezoneModal


TimezoneResolvedHandler = Callable[[discord.Interaction, str], Awaitable[None]]


async def ensure_user_timezone(
    interaction: discord.Interaction,
    on_timezone_resolved: TimezoneResolvedHandler,
    continue_message: Optional[str] = None,
    response_ephemeral: bool = True,
) -> Optional[str]:
    timezone = await asyncio.to_thread(
        UserSettingsFunctions.get_timezone,
        interaction.user.id,
    )
    if timezone:
        return timezone

    def _build_modal() -> TimezoneModal:
        return TimezoneModal(
            user_id=interaction.user.id,
            on_timezone_resolved=on_timezone_resolved,
            continue_message=continue_message,
            response_ephemeral=response_ephemeral,
        )

    if interaction.type is not discord.InteractionType.modal_submit:
        await interaction.response.send_modal(_build_modal())
        return None

    # Discord rejects MODAL responses to modal submissions; prompt with a button instead.
    async def _open_timezone_modal(button_interaction: discord.Interaction) -> None:
        if button_interaction.user.id != interaction.user.id:
            await button_interaction.response.send_message(
                "This prompt is only for the user who started the command.",
                ephemeral=True,
            )
            return
        await button_interaction.response.send_modal(_build_modal())

    view = discord.ui.View(timeout=600)
    button = discord.ui.Button(
        label="Set timezone",
        style=discord.ButtonStyle.primary,
    )
    button.callback = _open_timezone_modal
    view.add_item(button)
    await interaction.response.send_message(
        "Set your timezone to continue.",
        view=view,
        ephemeral=response_ephemeral,
    )
    return None
