from __future__ import annotations

from pymongo.database import Database

from slack_bot.identity import owner

MAX_HOME_BLOCKS = 100


def _home_blocks() -> list[dict]:
    return [
        {
            "type": "header",
            "text": {"type": "plain_text", "text": "Productivity Bot"},
        },
        {
            "type": "section",
            "text": {
                "type": "mrkdwn",
                "text": "*Your private home*\nNo personal tasks yet.",
            },
        },
        {
            "type": "context",
            "elements": [
                {
                    "type": "mrkdwn",
                    "text": "Use `/pbot help` to see available commands.",
                }
            ],
        },
    ]


async def publish_home(client, db: Database, team: str, user: str) -> None:
    await owner(db, team, user, create=False)
    # Slack allows at most 100 Home blocks; later task sections must page.
    blocks = _home_blocks()[:MAX_HOME_BLOCKS]
    await client.views_publish(
        user_id=user,
        view={"type": "home", "blocks": blocks},
    )
