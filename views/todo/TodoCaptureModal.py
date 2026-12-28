import asyncio

import discord

from classes.TodoFunctions import TodoFunctions
from services.channel_visibility import can_view_channel
from services.error_reporting import ValidationError, handle_interaction_error
from services.todo_service import MAX_CAPTURE, TodoValidationError
from views.TodoListDescriptionView import TodoListDescriptionView


class TodoCaptureModal(discord.ui.Modal):
    def __init__(self, todo_list: dict, user_id: int, ephemeral: bool) -> None:
        name = TodoFunctions.display_list_name(todo_list)
        super().__init__(title=f"Add tasks to {name}"[:45])
        self.todo_list = todo_list
        self.user_id = user_id
        self.ephemeral = ephemeral
        self.titles = discord.ui.TextInput(style=discord.TextStyle.paragraph, max_length=4000)
        self.add_item(discord.ui.Label(
            text=f"One title per line (up to {MAX_CAPTURE})",
            description="Each title can contain up to 100 characters.",
            component=self.titles,
        ))

    async def on_submit(self, interaction: discord.Interaction) -> None:
        if interaction.user.id != self.user_id:
            await interaction.response.send_message("This form belongs to another user.", ephemeral=True)
            return
        channel_id = self.todo_list.get("channel_id")
        if channel_id is not None and not can_view_channel(interaction, channel_id):
            await interaction.response.send_message("That channel is unavailable.", ephemeral=True)
            return
        await interaction.response.defer(ephemeral=self.ephemeral)
        try:
            saved, failed = await asyncio.to_thread(
                TodoFunctions.add_titles, self.todo_list, self.user_id, interaction.id,
                self.titles.value.splitlines(),
            )
        except TodoValidationError as exc:
            await handle_interaction_error(interaction, ValidationError(str(exc), ephemeral=self.ephemeral))
            return
        except Exception as exc:
            await handle_interaction_error(interaction, exc, ephemeral=self.ephemeral)
            return

        lines = [f"Saved {len(saved)} of {len(saved) + len(failed)} tasks."]
        lines.extend(f"Line {i}: {reason}" for i, reason in failed.items())
        view = TodoListDescriptionView(
            title=TodoFunctions.display_list_name(self.todo_list),
            description="\n".join(lines),
            todo_list=self.todo_list,
            user_id=self.user_id,
            response_ephemeral=self.ephemeral,
        )
        await interaction.followup.send(ephemeral=self.ephemeral, **view.response_payload())
