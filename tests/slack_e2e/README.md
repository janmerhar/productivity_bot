# Slack user-flow integration tests

These tests exercise the real Slack Bolt app through user-style Slack payloads:
typed `/pbot` commands, modal submissions, message shortcuts, button clicks, and
App Home events. They do not call individual handlers directly.

The test runs in one process with:

- a local stateful fake Slack Web API (`aiohttp`) that receives the real Slack
  SDK HTTP calls for views, messages, users, channels, and `response_url`;
- the real `AsyncApp` listener routing and `AsyncWebClient`;
- a disposable MongoDB database created per test.

No Slack credentials, Slack workspace, or outbound network connection are
needed.

## Run

Point `MCP_TEST_MONGO_URI` at a throwaway MongoDB instance. The tests create a
random database and drop it after each test.

```powershell
$env:MCP_TEST_MONGO_URI = "mongodb://127.0.0.1:27018/"
.\.venv\Scripts\python.exe -m unittest tests.slack_e2e.test_user_flows -v
```

Keep `MCP_TEST_MONGO_URI` limited to a disposable test database/instance. Do not
point it at production data.

## Coverage

- `/pbot add` typed command, duplicate request replay, `/pbot list`, and task
  completion from a rendered button;
- `/pbot help` acknowledgement returned over the slash-command response;
- `/pbot add` modal submission and `app_home_opened` refresh;
- `/pbot settings` modal, `/pbot remind` modal, and `/pbot reminders`;
- `/pbot shared` list creation, the `Add to Todo` message shortcut, a
  `chat.postMessage` task card, and completion through `chat.update`.

## Limits

The local fake verifies Bolt routing, outbound Slack Web API calls,
`response_url` payloads, and MongoDB effects. It does not validate full Slack
Block Kit schemas or verify Slack installation, OAuth scopes, visual rendering,
Socket Mode websocket reconnect behavior, or live Slack rate limits. Tests also
set `process_before_response=True` so handler work finishes before assertions,
so they do not measure production's three-second ack deadline. Use a throwaway
Slack developer sandbox for those checks.
