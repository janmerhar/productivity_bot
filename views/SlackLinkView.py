from __future__ import annotations

import asyncio

import discord
from bson import ObjectId
from pymongo.errors import PyMongoError

from services import slack_discord_links as links
from services.todo_service import TodoValidationError, personal_lists


LIST_PAGE_SIZE = 20


def _database(db):
    if db is not None:
        return db
    from config.db import mongo_db

    return mongo_db


def _list_rows(db, owner_id: int) -> list[dict]:
    records = personal_lists(db, owner_id)
    return sorted(
        (
            {"id": str(parent["_id"]), "name": str(parent.get("name") or "Personal")}
            for parent in records.values()
            if isinstance(parent.get("_id"), ObjectId)
        ),
        key=lambda item: (item["name"].lower(), item["id"]),
    )


def _normalize_page(items: list[dict], page: int) -> tuple[int, list[dict]]:
    pages = max(1, (len(items) + LIST_PAGE_SIZE - 1) // LIST_PAGE_SIZE)
    current = max(0, min(page, pages - 1))
    start = current * LIST_PAGE_SIZE
    return current, items[start : start + LIST_PAGE_SIZE]


async def _show_list_picker(
    interaction: discord.Interaction,
    *,
    owner_id: int,
    key: ObjectId,
    team: str,
    user: str,
    page: int,
    db,
    loading_message: str | None = None,
) -> None:
    if loading_message:
        await interaction.response.defer(ephemeral=True)
        destination = interaction.edit_original_response
    else:
        destination = interaction.response.edit_message
    try:
        current = await asyncio.to_thread(links.discord_link, db, owner_id)
    except PyMongoError:
        current = None
    if (
        not isinstance(current, dict)
        or current.get("_id") != key
        or current.get("state") != "claimed"
    ):
        await destination(
            content=(
                "That connection expired or changed. Start again from "
                "Slack App Home."
            ),
            view=SlackCodeRetryView(owner_id, db=db),
        )
        return
    try:
        items = await asyncio.to_thread(_list_rows, db, owner_id)
    except PyMongoError:
        await destination(
            content="Couldn't read your Discord lists right now. Try again.",
            view=SlackRetryView(owner_id, key, team, user, db=db),
        )
        return
    if not items:
        await destination(
            content=(
                "No existing personal lists were found in Discord. "
                "Create a personal list in Discord, then retry. "
                "Nothing was created automatically."
            ),
            view=SlackRetryView(owner_id, key, team, user, db=db),
        )
        return
    current, visible = _normalize_page(items, page)
    prefix = (
        f"Code accepted for Slack workspace `{team}` and user `{user}`. "
        if loading_message
        else ""
    )
    await destination(
        content=(
            f"{prefix}Choose one existing Discord personal list. "
            "If you confirm it in Slack, Slack can see current and future "
            "task titles and statuses, add titles, and complete eligible tasks."
        ),
        view=SlackListSelectView(
            owner_id,
            key,
            team,
            user,
            items,
            page=current,
            db=db,
        ),
    )


class SlackLinkView(discord.ui.View):
    def __init__(
        self,
        owner_id: int,
        *,
        link: dict | None = None,
        db=None,
    ) -> None:
        super().__init__(timeout=None)
        self.owner_id = int(owner_id)
        self.link = link
        self.db = db
        self._rebuild()

    async def interaction_check(self, interaction: discord.Interaction) -> bool:
        if interaction.user.id == self.owner_id:
            return True
        await interaction.response.send_message(
            "This Slack connection flow belongs to another user.",
            ephemeral=True,
        )
        return False

    def _button(self, label: str, callback, style=discord.ButtonStyle.secondary) -> None:
        button = discord.ui.Button(label=label, style=style)
        button.callback = callback
        self.add_item(button)

    def _rebuild(self) -> None:
        self.clear_items()
        state = self.link.get("state") if isinstance(self.link, dict) else None
        if self.link is None:
            self._button("Enter code", self.enter_code, discord.ButtonStyle.primary)
            return
        if state == "claimed":
            self._button("Choose list", self.choose_list, discord.ButtonStyle.primary)
            self._button("Disconnect", self.disconnect, discord.ButtonStyle.danger)
            return
        self._button("Disconnect", self.disconnect, discord.ButtonStyle.danger)

    async def enter_code(self, interaction: discord.Interaction) -> None:
        await interaction.response.send_modal(
            SlackLinkCodeModal(self.owner_id, db=self.db)
        )

    async def choose_list(self, interaction: discord.Interaction) -> None:
        if not isinstance(self.link, dict):
            return
        key = self.link.get("_id")
        team = self.link.get("team")
        user = self.link.get("user")
        if not isinstance(key, ObjectId) or not isinstance(team, str) or not isinstance(user, str):
            await interaction.response.send_message(
                "That connection changed. Try again from Discord /info.",
                ephemeral=True,
            )
            return
        await _show_list_picker(
            interaction,
            owner_id=self.owner_id,
            key=key,
            team=team,
            user=user,
            page=0,
            db=_database(self.db),
            loading_message="Loading your personal lists...",
        )

    async def disconnect(self, interaction: discord.Interaction) -> None:
        key = self.link.get("_id") if isinstance(self.link, dict) else None
        if not isinstance(key, ObjectId):
            await interaction.response.send_message(
                "That connection already changed.",
                ephemeral=True,
            )
            return
        await interaction.response.defer(ephemeral=True)
        try:
            removed = await asyncio.to_thread(
                links.disconnect,
                _database(self.db),
                key,
                discord_id=self.owner_id,
            )
        except (TodoValidationError, PyMongoError):
            await interaction.edit_original_response(
                content=(
                    "The connection changed while disconnecting. "
                    "Refresh from Discord /info and try again."
                ),
                view=None,
            )
            return
        await interaction.edit_original_response(
            content=(
                "Slack connection disconnected."
                if removed
                else "That connection already changed or was disconnected."
            ),
            view=None,
        )


class SlackLinkCodeModal(discord.ui.Modal, title="Connect Slack"):
    code = discord.ui.TextInput(
        label="Connection code",
        placeholder="Paste the code from Slack App Home",
        min_length=1,
        max_length=64,
        required=True,
    )

    def __init__(self, owner_id: int, *, db=None) -> None:
        super().__init__()
        self.owner_id = int(owner_id)
        self.db = db

    async def on_submit(self, interaction: discord.Interaction) -> None:
        if interaction.user.id != self.owner_id:
            await interaction.response.send_message(
                "Only the user who opened this form can enter a code.",
                ephemeral=True,
            )
            return
        await interaction.response.defer(ephemeral=True)
        db = _database(self.db)
        raw_code = str(self.code.value or "").strip()
        try:
            claimed = await asyncio.to_thread(
                links.claim, db, raw_code, self.owner_id
            )
        except TodoValidationError as exc:
            await interaction.followup.send(
                str(exc) or "Too many attempts. Wait and try again.",
                ephemeral=True,
                view=SlackCodeRetryView(self.owner_id, db=self.db),
            )
            return
        except PyMongoError:
            await interaction.followup.send(
                "Couldn't check that code right now. Try again.",
                ephemeral=True,
                view=SlackCodeRetryView(self.owner_id, db=self.db),
            )
            return
        if claimed is None:
            await interaction.followup.send(
                "That code is invalid, expired, or already used. "
                "Return to Slack App Home and start again.",
                ephemeral=True,
                view=SlackCodeRetryView(self.owner_id, db=self.db),
            )
            return
        key = claimed["_id"]
        team = claimed["team"]
        user = claimed["user"]
        try:
            items = await asyncio.to_thread(_list_rows, db, self.owner_id)
        except PyMongoError:
            await interaction.followup.send(
                "Code accepted, but Discord lists are unavailable. Retry.",
                ephemeral=True,
                view=SlackRetryView(self.owner_id, key, team, user, db=db),
            )
            return
        if not items:
            await interaction.followup.send(
                "No existing personal lists were found in Discord. "
                "Create a personal list in Discord, then retry. "
                "Nothing was created automatically.",
                ephemeral=True,
                view=SlackRetryView(self.owner_id, key, team, user, db=db),
            )
            return
        await interaction.followup.send(
            (
                f"Code accepted for Slack workspace `{team}` and user `{user}`. "
                "Choose one existing Discord personal list. If you confirm it "
                "in Slack, Slack can see current and future task titles and "
                "statuses, add titles, and complete eligible tasks."
            ),
            ephemeral=True,
            view=SlackListSelectView(
                self.owner_id,
                key,
                team,
                user,
                items,
                page=0,
                db=db,
            ),
        )


class SlackCodeRetryView(discord.ui.View):
    def __init__(self, owner_id: int, *, db=None) -> None:
        super().__init__(timeout=None)
        self.owner_id = int(owner_id)
        self.db = db
        retry = discord.ui.Button(
            label="Retry", style=discord.ButtonStyle.primary
        )
        retry.callback = self.retry
        cancel = discord.ui.Button(
            label="Cancel", style=discord.ButtonStyle.secondary
        )
        cancel.callback = self.cancel
        self.add_item(retry)
        self.add_item(cancel)

    async def interaction_check(self, interaction: discord.Interaction) -> bool:
        if interaction.user.id == self.owner_id:
            return True
        await interaction.response.send_message(
            "This Slack connection flow belongs to another user.",
            ephemeral=True,
        )
        return False

    async def retry(self, interaction: discord.Interaction) -> None:
        await interaction.response.send_modal(
            SlackLinkCodeModal(self.owner_id, db=self.db)
        )

    async def cancel(self, interaction: discord.Interaction) -> None:
        await interaction.response.edit_message(
            content="Slack connection cancelled.",
            view=None,
        )


class SlackRetryView(discord.ui.View):
    def __init__(
        self,
        owner_id: int,
        key: ObjectId,
        team: str,
        user: str,
        *,
        db=None,
    ) -> None:
        super().__init__(timeout=None)
        self.owner_id = int(owner_id)
        self.key = key
        self.team = team
        self.user = user
        self.db = db
        retry = discord.ui.Button(
            label="Retry", style=discord.ButtonStyle.primary
        )
        retry.callback = self.retry
        cancel = discord.ui.Button(
            label="Cancel", style=discord.ButtonStyle.danger
        )
        cancel.callback = self.cancel
        self.add_item(retry)
        self.add_item(cancel)

    async def interaction_check(self, interaction: discord.Interaction) -> bool:
        if interaction.user.id == self.owner_id:
            return True
        await interaction.response.send_message(
            "This Slack connection flow belongs to another user.",
            ephemeral=True,
        )
        return False

    async def retry(self, interaction: discord.Interaction) -> None:
        await _show_list_picker(
            interaction,
            owner_id=self.owner_id,
            key=self.key,
            team=self.team,
            user=self.user,
            page=0,
            db=_database(self.db),
            loading_message="Loading your personal lists...",
        )

    async def cancel(self, interaction: discord.Interaction) -> None:
        await interaction.response.defer(ephemeral=True)
        try:
            await asyncio.to_thread(
                links.disconnect,
                _database(self.db),
                self.key,
                discord_id=self.owner_id,
            )
        except (TodoValidationError, PyMongoError):
            pass
        await interaction.edit_original_response(
            content="Slack connection cancelled.",
            view=None,
        )


class SlackListSelectView(discord.ui.View):
    def __init__(
        self,
        owner_id: int,
        key: ObjectId,
        team: str,
        user: str,
        items: list[dict],
        *,
        page: int = 0,
        db=None,
    ) -> None:
        super().__init__(timeout=None)
        self.owner_id = int(owner_id)
        self.key = key
        self.team = team
        self.user = user
        self.items = items
        self.db = db
        self.selected_id: str | None = None
        self.page, self.visible = _normalize_page(items, page)
        self._rebuild()

    async def interaction_check(self, interaction: discord.Interaction) -> bool:
        if interaction.user.id == self.owner_id:
            return True
        await interaction.response.send_message(
            "This Slack connection flow belongs to another user.",
            ephemeral=True,
        )
        return False

    def _rebuild(self) -> None:
        self.clear_items()
        options = [
            discord.SelectOption(
                label=item["name"][:100],
                value=item["id"],
            )
            for item in self.visible
        ]
        select = discord.ui.Select(
            placeholder="Choose an existing personal list",
            options=options,
            min_values=1,
            max_values=1,
        )
        select.callback = self._select
        self.add_item(select)
        self.add_item(self._button("Previous", self.previous, disabled=self.page == 0))
        self.add_item(self._button("Next", self.next, disabled=(self.page + 1) * LIST_PAGE_SIZE >= len(self.items)))
        self.add_item(self._button("Confirm list", self.confirm, style=discord.ButtonStyle.primary))
        self.add_item(self._button("Cancel", self.cancel, style=discord.ButtonStyle.danger))

    def _button(self, label, callback, *, disabled=False, style=discord.ButtonStyle.secondary):
        button = discord.ui.Button(label=label, style=style, disabled=disabled)
        button.callback = callback
        return button

    async def _select(self, interaction: discord.Interaction) -> None:
        values = self.children[0].values
        self.selected_id = str(values[0]) if values else None
        await interaction.response.defer()

    async def previous(self, interaction: discord.Interaction) -> None:
        self.page = max(0, self.page - 1)
        self.selected_id = None
        self._rebuild()
        await interaction.response.edit_message(view=self)

    async def next(self, interaction: discord.Interaction) -> None:
        self.page += 1
        self.selected_id = None
        self._rebuild()
        await interaction.response.edit_message(view=self)

    async def confirm(self, interaction: discord.Interaction) -> None:
        if not isinstance(self.selected_id, str) or not ObjectId.is_valid(self.selected_id):
            await interaction.response.send_message(
                "Choose a list first.", ephemeral=True
            )
            return
        await interaction.response.defer(ephemeral=True)
        selected = ObjectId(self.selected_id)
        db = _database(self.db)
        try:
            accepted = await asyncio.to_thread(
                links.select_list, db, self.key, self.owner_id, selected
            )
        except PyMongoError:
            accepted = False
        if accepted:
            pending = {
                "_id": self.key,
                "team": self.team,
                "user": self.user,
                "state": "awaiting",
                "discord_id": self.owner_id,
            }
            await interaction.edit_original_response(
                content=(
                    "Selection sent to Slack. Return to Slack App Home and "
                    "choose **Confirm** to activate the connection."
                ),
                view=SlackLinkView(
                    self.owner_id, link=pending, db=self.db
                ),
            )
            return
        try:
            current = await asyncio.to_thread(
                links.discord_link, db, self.owner_id
            )
        except PyMongoError:
            current = None
        if (
            not isinstance(current, dict)
            or current.get("_id") != self.key
            or current.get("state") != "claimed"
        ):
            await interaction.edit_original_response(
                content=(
                    "That connection expired or changed. Start again from "
                    "Slack App Home."
                ),
                view=SlackCodeRetryView(self.owner_id, db=self.db),
            )
            return
        try:
            refreshed = await asyncio.to_thread(
                _list_rows, db, self.owner_id
            )
        except PyMongoError:
            refreshed = []
        if not refreshed:
            await interaction.edit_original_response(
                content=(
                    "That list or connection is no longer available. "
                    "Start again from Slack App Home."
                ),
                view=SlackRetryView(
                    self.owner_id,
                    self.key,
                    self.team,
                    self.user,
                    db=self.db,
                ),
            )
            return
        self.items = refreshed
        self.page, self.visible = _normalize_page(refreshed, self.page)
        self.selected_id = None
        self._rebuild()
        await interaction.edit_original_response(
            content=(
                "That list or connection changed. Choose one of your current "
                "personal lists."
            ),
            view=self,
        )

    async def cancel(self, interaction: discord.Interaction) -> None:
        await interaction.response.defer(ephemeral=True)
        try:
            await asyncio.to_thread(
                links.disconnect,
                _database(self.db),
                self.key,
                discord_id=self.owner_id,
            )
        except (TodoValidationError, PyMongoError):
            pass
        await interaction.edit_original_response(
            content="Slack connection cancelled.",
            view=None,
        )
