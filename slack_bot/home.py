from __future__ import annotations

import asyncio

from pymongo.database import Database

from slack_bot.identity import owner
from slack_bot.todos import SOURCE_HOME, open_tasks_page, todo_blocks

MAX_HOME_BLOCKS = 100


async def publish_home(
    client,
    db: Database,
    team: str,
    user: str,
    page: int = 0,
) -> None:
    owner_id = await owner(db, team, user, create=False)
    if owner_id is None:
        rows, current_page, has_more = [], 0, False
    else:
        rows, current_page, has_more = await asyncio.to_thread(
            open_tasks_page,
            db,
            owner_id,
            page,
        )
    # Slack allows at most 100 Home blocks; each page is bounded well below that.
    blocks = todo_blocks(
        rows,
        source=SOURCE_HOME,
        page=current_page,
        has_more=has_more,
    )[:MAX_HOME_BLOCKS]
    await client.views_publish(
        user_id=user,
        view={"type": "home", "blocks": blocks},
    )
