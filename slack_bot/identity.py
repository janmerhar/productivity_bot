from __future__ import annotations

import asyncio

from bson import ObjectId
from pymongo.database import Database

from services.account_service import account_id


def verified_slack_identity(context) -> tuple[str, str]:
    authorize_result = getattr(context, "authorize_result", None)
    team = getattr(context, "team_id", None)
    user = getattr(context, "user_id", None)
    if (
        not isinstance(team, str)
        or not team.strip()
        or not isinstance(user, str)
        or not user.strip()
        or authorize_result is None
        or getattr(authorize_result, "team_id", None) != team
        or getattr(authorize_result, "user_id", None) != user
    ):
        raise ValueError("Verified Slack team and user context is required.")
    return team, user


async def owner(db: Database, team: str, user: str, *, create: bool) -> ObjectId | None:
    if (
        not isinstance(team, str)
        or not team.strip()
        or not isinstance(user, str)
        or not user.strip()
    ):
        raise ValueError("Verified Slack team and user IDs are required.")
    return await asyncio.to_thread(
        account_id,
        db,
        "slack",
        f"{team}:{user}",
        create=create,
    )
