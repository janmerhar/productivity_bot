"""Slack buttons with emoji labels, matching the Discord bot's icon buttons."""

from __future__ import annotations

# Original button text stays as the accessibility label for screen readers.
BUTTON_EMOJI = {
    # navigation and views
    "Previous": "◀️",
    "Back": "◀️",
    "Return to task": "◀️",
    "Next": "▶️",
    "Previous date": "⏪",
    "Refresh": "🔄",
    "Show": "📄",
    "Details/Edit": "✏️",
    "Edit": "✏️",
    "Rename": "✏️",
    "Open": "📂",
    "Open task": "📋",
    "Open shared lists": "📋",
    "Open reminder": "⏰",
    "Open habit": "🔁",
    "Open timer": "🍅",
    "Preview schedule": "👀",
    "Set timezone": "🌐",
    "Search tasks": "🔎",
    # add and create
    "Add habit": "➕",
    "Add task here": "➕",
    "Create list": "➕",
    "New reminder": "➕",
    "New shared task": "📝",
    # task and reminder state
    "Complete": "✅",
    "Reopen": "↩️",
    "Back to To do": "↩️",
    "Skip": "⏭️",
    "Incomplete": "⬜",
    "Start": "▶️",
    "Start focus": "▶️",
    "Start break": "☕",
    "Pause": "⏸️",
    "Pause until": "⏳",
    "Resume": "▶️",
    "Stop": "⏹️",
    "Restart": "🔄",
    "Auto-cycle": "🔁",
    "Extend +5": "⏩",
    "Move": "🔀",
    "Assign": "👤",
    "Duplicate": "📋",
    "Clear": "🧹",
    "Delete": "🗑️",
    # task filters
    "All open": "📋",
    "All personal tasks": "📋",
    "Due today": "📅",
    "Overdue": "⚠️",
    "Completed today": "✅",
    "Completed history": "📚",
    # reminder filters
    "All": "📋",
    "Active": "🟢",
    "Paused": "⏸️",
    "Finished": "🏁",
    # App Home
    "Tasks": "📋",
    "Habits": "🔁",
    "Timer": "🍅",
    "Assigned to me": "👤",
    "Workspace settings": "⚙️",
}


def button(
    text: str,
    action_id: str,
    value: str | None = None,
    *,
    style: str | None = None,
) -> dict:
    emoji = BUTTON_EMOJI.get(text)
    result: dict = {
        "type": "button",
        "text": {"type": "plain_text", "text": emoji or text},
        "action_id": action_id,
    }
    if emoji is not None:
        result["text"]["emoji"] = True
        result["accessibility_label"] = text
    if value is not None:
        result["value"] = value
    if style is not None:
        result["style"] = style
    return result
