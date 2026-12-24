# Productivity Tasks for ChatGPT

Run `mcp_server.py` as a standalone service. MCP uses the Discord bot's MongoDB database by default. Local and unlinked accounts keep their own tasks. Sharing a user's Personal lists requires a verified Discord login and the storage settings below. The directory package in `plugins/productivity-tasks` is a draft with example URLs.

## Try it locally

Use Python 3.12 or newer and a running MongoDB instance. In PowerShell from the repository root, activate the environment and install the MCP dependencies.

```powershell
.\.venv\Scripts\Activate.ps1
python -m pip install -r packages-mcp.pip
python -m pip check
```

If you don't have a `.env.mcp` file yet, copy `.env.mcp.example` to `.env.mcp` in the repository root. Keep MCP-specific settings there. Both apps read `MONGO_URI` and `MONGO_DB` from the root `.env` or process environment. The database name defaults to `productivity_bot` in `config/mongo_env.py`. MCP needs no Discord token or OpenAI key.

For a separate credential, set `MCP_MONGO_URI` in `.env.mcp`. The database name comes from `MONGO_DB` in `.env` (default: `productivity_bot`); use a process-level `MONGO_DB` to select an isolated test database. Process variables take precedence over their file equivalents. Changing databases does not move existing tasks. Startup creates indexes on `todo_lists` and `todos` in the selected database.

Leave `MCP_BASE_URL` and `MCP_AUTH0_ISSUER` blank for development. All tools use the shared `development` account without sign-in. Set `MCP_LOCAL_USER_ID` to override that name. Never expose or tunnel this mode. Anyone who can reach the port can modify this user's tasks.

Setting either remote value requires both and activates Auth0. Use `--local` to force local mode on a development machine with remote settings configured.

```powershell
python mcp_server.py
# In another terminal
npx @modelcontextprotocol/inspector --cli http://127.0.0.1:8000/mcp --transport http --method tools/list
```

For automated tests, set `MCP_TEST_MONGO_URI` only to a disposable instance with permission to create and drop temporary databases. Each test deletes its own generated database.

```powershell
python -m compileall main.py cogs classes services views embeds config cli_args mcp_server.py mcp_tools
python -m unittest discover -s tests -p "test_*.py" -v
```

## Configure Auth0

1. Choose a stable public origin, for example `https://tasks.example.com`. Set `MCP_BASE_URL` to that origin without a path. Set `MCP_AUTH0_ISSUER` to the canonical Auth0 HTTPS origin used to issue tokens. Keep it stable. Discovery uses `/.well-known/openid-configuration`.
2. Follow [Auth0 Auth for MCP](https://auth0.com/ai/docs/mcp/overview). Enable the Resource Parameter Compatibility Profile. Create a user-authorized API with RS256 and the exact identifier `https://tasks.example.com/mcp`. Define `read:todos` and `write:todos`. Grant the ChatGPT client delegated access to those scopes. Disable machine-to-machine grants for this API.
3. Enable Universal Login with a database connection for email/password and a production Google connection. Enable sign-up and both connections for the approved client. Configure the Google callback shown by Auth0. Keep credentials in Auth0.
4. Configure Client ID Metadata Documents (CIMD) in Auth0. Approve the exact ChatGPT client metadata URL and redirect URI shown during connection. The [OpenAI OAuth guide](https://developers.openai.com/plugins/build/auth) explains callback-specific URLs. Check the tenant advertises CIMD and S256 PKCE. Use the same issuer for discovery and token validation. No OAuth callback or signing key is hosted in this Python process.

An Auth0 login is identified by its verified issuer and subject. The first creation maps the login to an internal MongoDB ObjectId in `account_identities` and creates a Personal list. Reads on an empty account have no side effects. Using another login method can produce a separate account even with the same email. Future clients can reuse the same Auth0 account. Linking separate identities requires proof of both logins. Never merge by email.

## Serve the remote endpoint

For remote deployments, use a dedicated credential with limited permissions. For a separate Discord import target, configure an isolated MCP database with `MCP_MONGO_URI` and `MONGO_DB`. The process needs find, insert and update on `account_identities`, `todo_lists` and `todos`, plus remove and createIndex on `todo_lists` and `todos`. Startup ensures one default list per account, unique personal list names per account and unique create request IDs per list.

Run `python mcp_server.py` under a process supervisor on the proxy host. Supply the MongoDB and Auth0 settings through a private environment. Never pass `--local`. Keep MongoDB and port 8000 private. Use a dedicated hostname with HTTPS. For example, with Caddy and DNS pointing to that host, the following route preserves Host and forwards MCP and discovery requests.

```caddyfile
tasks.example.com {
    reverse_proxy 127.0.0.1:8000
}
```

Keep authorization headers, request bodies and task content out of logs. Apply rate limits at the edge. For domain verification, serve the portal challenge as plain text at the exact URL OpenAI specifies before the proxy route.

- A signed-out POST to `/mcp` should return 401 with a Bearer challenge. Follow its resource metadata URL and verify the resource ends in `/mcp`, the authorization server is your tenant and both scopes are advertised.
- For a 401 after login, check the exact issuer, API identifier, resource parameter, signature algorithm, token expiration and read scope. For denied writes, reconnect with `write:todos`. Auth0 permissions alone do not grant writes.
- On startup failure check the issuer discovery URL, MongoDB access and index permissions. Never switch production to local mode to diagnose a failure.
- To roll back, remove public routing, disable the connection and stop the process. Preserve the database.

## Verify the ChatGPT experience

Follow [Connect and test](https://developers.openai.com/plugins/deploy/connect-chatgpt). In ChatGPT Plugins select **+**, **Add custom MCP server**, the public URL ending in `/mcp` and OAuth. Install privately and invoke the plugin with `@`. Refresh tool metadata after changes. Test in new chats on desktop and mobile.

| Prompt or check | Expected behavior |
| --- | --- |
| Add a task to renew my library card. | `create_todo` creates one Personal task. Generate one fresh request ID per intended creation and reuse it only for retries. |
| Show my open tasks in a new chat. | `list_todos` includes the task. Results are newest first. Increase `offset` by the number returned to page past the first 50. |
| Create a list called Travel and show my lists. | `create_todo_list` creates a custom list. `browse_todo_lists` returns Personal first, then custom lists with IDs and task counts including completed tasks. |
| Add a packing task to Travel and show just that list. | Use the Travel `list_id` in `create_todo` and `list_todos`. Omitting the ID creates in Personal or reads across all personal lists. |
| Rename Travel to Trips. | `edit_todo_list` keeps the list ID and tasks. Names allow 1 to 80 characters and must be unique regardless of case. |
| Move the packing task to Personal and rename it to Pack bags. | Pass the destination `list_id` from `browse_todo_lists` and the new title to `update_todo`. Verify the same task ID appears only in Personal. Omit `list_id` to keep a task in its current list. |
| Clear Trips, then delete it. | Confirm each operation separately with the list name and task count. Pass the latest revision from `browse_todo_lists` and `confirm=true`. `clear_todo_list` keeps the list. `delete_todo_list` removes the list and any remaining tasks. Reconfirm after changes. Personal can only be cleared. |
| Add the note “Bring ID” and set the due date to January 15, 2027 at 10:00 UTC. | `update_todo` edits that task. `get_todo` returns the note and UTC time. There is no reminder delivery. |
| Mark the library task as in progress. | `set_todo_status` sets `in_progress`. The task stays in the open list. |
| Complete the library task. | `complete_todo` or `set_todo_status` with `done` moves it from the open list to the done list. |
| Reopen the library task, then complete it again. | `set_todo_status` with `todo` returns the task to the open list. Completing it again restores it to the done list. |
| Delete that completed task. | Verify a human confirmation prompt names the task. Only then call `delete_todo` with the confirmed revision. A stale revision must fail. Verify the confirmed task is gone. |
| Read or change another account's task by ID. | Same missing-task error as an unknown ID. Verify the owner still sees the original. |
| Cancel deletion when asked to confirm. | No deletion. Check the original task remains. |
| Send the task to another person. | No messaging or sharing tool is available. |

Repeat with a second login and reconnect after a restart. Verify each account recovers only its own tasks. The deletion flag communicates confirmation to the tool. Verify the actual host prompt before public release.

## Private event test (Stage 1)

**Local only.** The `development` CLI serves tools on loopback without an outbound worker or subscription methods. Tests use a disposable database, an in-process authenticated HTTP endpoint and a fake receiver. Todo reminders require an explicit reminder time and a verified `todo.due` subscription.

For private authenticated staging, use a separate database ending in `_staging` and grant find, insert, update and remove on `mcp_subscriptions`. MongoDB's unique `_id` is the account ID. The protocol subscription ID is stored separately so a new chat can replace an expired one atomically. Supply a persistent `MCP_WEBHOOK_KEY` generated by `cryptography.fernet.Fernet.generate_key()` through your secret manager. It protects callback URLs and signing keys. Every process must use the same key. Without it, discovery offers only the existing tools. Keep debug and request-body logging disabled.

One chat can monitor `todo.due` per account. A read grant is sufficient. Refresh keeps the generation, with five minutes of overlapping signatures on key rotation. Expiry is the earliest of 24 hours, the requested TTL and the verified access token's expiry. Unsubscribe removes the matching record. A missing or changed identity mapping blocks delivery. Database and key failures interrupt verification. The current Auth0 integration has no independent signal for disconnects before token expiry. **Keep real todo delivery disabled until revocation has been verified.**

1. Follow [OpenAI's MCP Events test](https://developers.openai.com/plugins/build/mcp-events#test-in-chatgpt) on a private HTTPS endpoint. Rescan, confirm all three events and 29 tools, then ask a cloud chat to monitor todo reminders. Check for one verified subscription.
2. Set `MCP_STAGING_MONGO_URI`, `MCP_STAGING_MONGO_DB` and `MCP_WEBHOOK_KEY` in the probe process environment for that dedicated database. Run `python -m tests.probe_mcp_reminder`. After 60 seconds it rechecks the subscription and sends one synthetic event. Record event ID, UTC time and HTTP status separately from the time and content of any chat reply.
3. Repeat and stop monitoring during the wait. Verify no event is sent. Check account disconnection separately. Keep the next stage on hold until the synthetic title appears once in the intended chat and cancellation passes.

Local checks on 2026-12-22 covered Streamable HTTP initialization (`2025-11-25`), MCP 2.0 discovery (`2026-07-28`), a simulated HTTP 200, cancellation and replacement during the wait. No authenticated staging endpoint was configured for this run. Plugin discovery, live callback acceptance, account disconnection and chat responses remain unverified.

## Personal standalone reminders

The nine reminder tools create, list, retrieve, update, delete, pause and resume personal reminders. Separate bulk pause and resume tools apply only to the caller's reminders. They use the existing read and write grants. Local calls use `development`. Dates are returned in UTC with the interpreted schedule, status and revision.

Ask ChatGPT to monitor standalone reminders in the intended chat. It must subscribe to `reminder.due` before accepting a new schedule. Todo monitoring uses a separate `todo.due` subscription. Each event allows one active destination per account. Stopping either subscription leaves the other unchanged. A new subscription generation cannot inherit old reminders. Create new reminders for the new conversation.

For example, “Remind me to renew my card on January 15, 2027 at 10:00 in Ljubljana” becomes `create_reminder(title="Renew card", request_id="<fresh UUID>", remind_at="2027-01-15T10:00:00+01:00")`. ChatGPT should clarify ambiguous dates and timezones before calling a tool.

“Remind me to stretch at 09:00 every weekday in Ljubljana” becomes `create_reminder(title="Stretch", request_id="<fresh UUID>", cron="0 9 * * 1-5", timezone="Europe/Ljubljana")`. Cron uses exactly five fields. The next matching local wall time is converted to UTC. Nonexistent spring times are skipped. Ambiguous autumn times run once at the earlier UTC instant. A valid schedule must have a matching occurrence within eight years. Windows installs timezone data through `tzdata`.

Use either `remind_at` or `cron` with `timezone`. An optional offset-aware `expires_at` excludes occurrences at or after that instant. An identical create retry with the same request ID returns the existing reminder, including after delivery. Use a fresh request ID for each new reminder. Updates preserve omitted fields. An empty description clears it and an empty `expires_at` clears expiry. A schedule change replaces the occurrence ID. Confirm permanent deletion using the latest revision.

Pause one reminder with `pause_reminder`, optionally supplying a future ISO `until`. Use `resume_reminder` for manual resumption. `pause_all_reminders` and `resume_all_reminders` affect only the current account. Bulk resume returns `skipped_count` for reminders with changed monitoring or a concurrent edit and continues with the remaining reminders. A timed pause resumes in the worker after the pause end. Schedule calculation uses the pause boundary, so an occurrence just after the pause can still run when the next scan arrives. Older recurring occurrences outside the lateness window are skipped. A one-time reminder whose time passed during the pause expires.

The authenticated server with a webhook key runs one worker for all three event types. It scans immediately and every 30 seconds. Each batch claims at most 50 records per stream with a 60-second lease. For an initial recurring attempt, a 60-second lateness window accommodates scanning delays. Older recurring occurrences are skipped and the first future occurrence is selected. One-time reminders remain due through downtime until delivered, paused, cancelled or expired.

Network failures, HTTP 408, 429 and 5xx retry after 30, 60 and 120 seconds, at most four attempts. Retries keep the occurrence event ID and use fresh signatures. A crash after acceptance can produce a duplicate with that ID. A successful recurring occurrence advances to the first future time with a new event ID. A failed occurrence remains failed for diagnosis until explicitly rescheduled or deleted. HTTP 410 disables only the matching event subscription and generation.

The `reminder.due` payload contains only `reminder_id`, `title` and `scheduled_at`. Descriptions and account details are excluded. Before each attempt the worker checks ownership, status, expiry, claim and subscription generation. Changes made before dispatch can prevent delivery. A request already in flight cannot be recalled.

The dedicated MCP credential needs find, insert, update and remove on `mcp_reminders` and `mcp_reminder_subscriptions`, and createIndex on `mcp_reminders`. The unique creation index is `(owner, request_id)`. Worker indexes cover `(status, delivery.next_attempt_at)` and `(status, paused_until)`. Reminder subscriptions use the account as their unique MongoDB key in a separate collection. Existing todo subscriptions require no migration. Use the same persistent `MCP_WEBHOOK_KEY` for all processes and keep request bodies and callback credentials out of logs.

The local final run passed 88 tests, compilation and dependency checks. Independent review identified four issues in worker isolation, timed resumption, bulk resume and text edits during verification. Each was reproduced by a failing test and fixed. One minor remains deferred. The `croniter` random `r` extension is accepted, so use fixed cron fields when a deterministic schedule is required.

Ask ChatGPT to stop monitoring standalone reminders to unsubscribe `reminder.due`. Existing personal records remain manageable. Future delivery attempts are cancelled when the worker finds no active matching subscription. The existing grant expiry and identity mapping checks apply. Immediate external account-disconnect revocation is still unverified.

### Local verification and remaining staging checks

Local tests use disposable MongoDB, the dummy account, verified fake subscriptions and a fake HTTPS receiver. They cover management, recurrence, DST, pauses, expiry, claim races, restart, bounded retries, both event types and account isolation.

Live checks are blocked in this checkout by missing `MCP_BASE_URL`, `MCP_AUTH0_ISSUER` and `MCP_WEBHOOK_KEY`. No endpoint was deployed or plugin rescanned. ChatGPT account eligibility, live callback acceptance, chat replies, external revocation and device notifications remain unverified. A simulated HTTP acceptance does not prove a chat reply.

When private authenticated staging is configured, rescan and verify all three events. In two isolated accounts, test one-time and recurring delivery, an edit before dispatch, timed pause, manual resume and deletion. Keep a todo subscription active and confirm it continues delivering independently. Repeat after a server restart and unsubscribe each event separately. Record HTTP status and acceptance time separately from actual chat response time and content. ChatGPT may batch events, and exact device notification timing is not guaranteed. See the [MCP Events testing guide](https://developers.openai.com/plugins/build/mcp-events#test-in-chatgpt).

## Personal Pomodoro

MCP Pomodoros are personal, with one running or paused session per account. They use the existing read/write grants and local `development` identity. Discord timers, streaks, shared channels, voice and scheduler jobs are independent and unchanged.

| Tool | Behavior |
| --- | --- |
| `start_pomodoro(request_id, mode="focus", duration_minutes=None)` | Start focus (30 minutes) or break (5 minutes). Custom durations must be positive whole minutes. Generate one fresh UUID per intended start and reuse it only for identical retries. |
| `get_pomodoro()` | Return the current phase, UTC end, remaining seconds, cycle settings, streaks and notification states. Return `state="empty"` before the first session. |
| `pause_pomodoro()` | Save exact remaining time and clear the active end. |
| `resume_pomodoro()` | Set the end to now plus saved time and validate monitoring again. |
| `extend_pomodoro(minutes=5)` | Add 1–240 whole minutes to a running phase. |
| `stop_pomodoro()` | Stop a running or paused phase, reset its current streak and retain the best. |
| `restart_pomodoro(mode, duration_minutes=None)` | Start a new focus or break phase in a completed session, retaining the current streak. Defaults remain 30/5 minutes. |
| `set_pomodoro_auto_cycle(enabled, focus_minutes=30, break_minutes=5)` | Configure automatic cycles while running or paused. Keep the current phase end unchanged. |

Status and controls reconcile elapsed phases using the scheduled UTC end. A completed focus increments the current streak once and updates the personal best; a completed break preserves both. Paused time never elapses. Restarting a completed phase retains its streak, while starting after stop begins at zero. Completed phases cannot be resumed, paused, extended or stopped. Conditional session, phase and revision checks reject stale controls with a refresh error.

An identical start retry returns its original start result even after transitions or a later session. Use `get_pomodoro` for current status. Reusing the request ID with different arguments fails. The unique account document prevents simultaneous active sessions. Before replacing a terminal session, its immutable request/result is archived in `mcp_pomodoro_requests`; retry history has no automatic expiry.

Auto-cycle starts the next phase at the preceding scheduled end using configured focus/break lengths. If that next phase would already have ended when reconciliation runs, only the recorded phase completes. Auto-cycle switches off and the session becomes completed. No missed focus sessions or streaks are invented and no backlog of phase completions is generated. Configuration validates durations from the current phase's projected end. If an already stored next end cannot be represented, the recorded phase still completes and cycling switches off so controls remain usable.

For remote starts, restarts and resumes, first ask ChatGPT to monitor `pomodoro.completed` in the intended chat. Each new/resumed phase binds to that subscription ID and generation. Auto-cycle retains that binding. Pending events never move to a replacement generation; they become cancelled if monitoring expires, is removed or changes. Todo and standalone reminders retain their separate subscriptions. The event payload contains only `session_id`, `mode` and scheduled UTC `completed_at`.

Completion and its notification append are atomic in the same owner document. Notifications survive later phases, stop, manual restart, a new session and process restarts. Delivery failure never rolls back completion or blocks auto-cycle. The worker reconciles up to 50 due owner documents and claims up to 50 notifications per scan, with a 60-second lease and the existing 30/60/120-second retry delays (four attempts total). Retry IDs stay fixed and signatures are refreshed. A crash after sending can cause a duplicate with that ID. A request already in flight cannot be recalled. HTTP 2xx means accepted, without guaranteeing a visible or audible ChatGPT notification; HTTP 410 removes only the matching Pomodoro subscription generation.

The queue allows 32 pending notifications per account. Completion prunes terminal history to 20 before appending, so at most 52 records remain between cleanups. Pending events are never evicted. At capacity, the phase still completes, auto-cycle stops, and `notification_failure.reason="queue_full"` plus `notification_failure_count` exposes the unsent completion. Notification states are `pending`, `accepted`, `failed` and `cancelled`; status includes attempts without callback credentials. Terminal failures are not retried automatically.

Local mode can run and inspect timers without monitoring, but has no background worker or outbound delivery. Status/control calls reconcile local elapsed phases. The disposable tests use verified fake subscriptions and a fake HTTPS receiver to exercise real persistence, signing and delivery. They also verify all three event streams after server recreation. This proves local behavior, not a live chat notification.

The dedicated MCP credential additionally needs find, insert and update on `mcp_pomodoros` and `mcp_pomodoro_requests`, plus find, insert, update and remove on `mcp_pomodoro_subscriptions`. Allow createIndex on `mcp_pomodoros` for `(state, end_at)` and `(notifications.state, notifications.next_attempt_at)`. Owner `_id` and archived `(owner, request_id)` document keys are unique without extra indexes. No Discord collection or scheduler is used.

Live Pomodoro validation is unverified. This checkout lacks `MCP_BASE_URL`, `MCP_AUTH0_ISSUER` and `MCP_WEBHOOK_KEY`. No endpoint was deployed or plugin rescanned. In eligible private staging, subscribe to `pomodoro.completed`, run a short focus phase, and record webhook acceptance separately from the actual chat result. Exercise pause/resume, extend, stop, custom and automatic cycles, restart the service, and verify another account plus both older event types. Immediate external account-disconnect revocation remains a release gate. See the [MCP Events guide](https://developers.openai.com/plugins/build/mcp-events).

Independent review found stale controls/start retries after a lost reconciliation, an extra scan delay with a real advancing clock, and overflow in a future cycle boundary. Local regression tests reproduced each issue before its fix. One minor remains deferred: an unreadable stored subscription after changing the webhook encryption key produces a generic masked start/resume error, while preventing the timer write.

Final local verification on 2026-12-22 passed 114 tests, compilation and `pip check`. The disposable MongoDB fixture databases and container were removed. All five task commits exclude tests and Markdown; those files remain local. Live staging remains unchecked.

## Discord sign-in and default Personal sharing

Verified logins through the configured Discord Auth0 client share Personal lists automatically with the standard delegated `read:todos` and optional `write:todos` grants. No separate sharing scope or opt-in step is required. Existing private clients and local `development` retain private tasks. Before authorization explain: "Connect your Discord Personal workspace. Reads, edits, completion and confirmed deletions affect the same tasks in Discord and ChatGPT. Existing private MCP tasks require a separate consented import." Keep the Discord claim restricted to the approved client. Complete the live release gates before deploying this default.

Configure an Auth0 Discord social connection with Discord `identify` only. Copy the exact callback URI displayed by that connection into the Discord developer portal and keep the Discord client secret in Auth0. Enable this connection only for the approved staging client. Keep the existing ChatGPT redirect URI, PKCE and MCP resource/audience configuration. No bot invitation or server permission is required for this sign-in.

Deploy `scripts/auth0_discord_action.js` as a Post Login Action with `MCP_CLIENT_ID` (approved Auth0 client), `MCP_AUDIENCE` (exact public URL ending `/mcp`) and `DISCORD_CONNECTION` (the exact verified connection name) in its secrets. Attach it to the login flow. It reads a single matching provider identity, never editable metadata or the Auth0 subject. Confirm the provider's `user_id` is the user's decimal Discord ID before enabling sharing. The Action denies ambiguous/nondecimal matches and skips other clients/audiences. Provider layout and refresh behavior must be checked in your tenant; do not loosen validation to guess an ID.

Set server `MCP_DISCORD_CLIENT_ID` to the same approved client. Remote startup passes the `<MCP_BASE_URL>/discord_user_id` claim name into identity extraction. The existing provider verifies signatures, issuer, audience and expiry first. Identity extraction additionally requires the approved `azp` and a canonical decimal string in positive BSON int64 range. JSON numbers are rejected to preserve snowflakes above JavaScript's safe integer limit. Existing local/private constructors work unchanged. A missing or invalid claim does not grant Discord access. Tokens retaining the old sharing scope are still accepted, but that scope no longer controls linking.

Reference the [Discord OAuth2 guide](https://docs.discord.com/developers/topics/oauth2), [Auth0 Post Login event](https://auth0.com/docs/actions/reference/post-login/post-login-event-object) and [namespaced claims](https://auth0.com/docs/secure/tokens/json-web-tokens/create-custom-claims). Local tests verify parsing, Action restrictions and valid/expired/wrong-audience/tampered JWTs at an HTTP boundary. Auth0 connection configuration, fresh consent, token refresh and two real Discord logins remain unverified; no provider configuration was changed.

Configure `MCP_DISCORD_MONGO_URI` and `MCP_DISCORD_MONGO_DB` together only in authenticated staging. Local startup ignores both. The import script requires distinct source and target databases. Configure a separate MCP database before using that workflow. The shared credential needs find/insert/update/remove and createIndex on `todo_lists` and `todos` only. Keep the bot's unique `(scope,user_id,name_key)` personal index and the partial unique `(list_id,request_id)` index for MCP-created tasks. Index creation fails on existing collisions; resolve them explicitly rather than deleting records. The full MCP index initializer runs on the primary MCP database, which defaults to the bot database.

The approved signed identity creates an optional unique Discord binding in `account_identities`. New empty accounts activate sharing; established accounts remain pending with their private view until import. Local identities are never linked or imported. An active link requires the same verified Discord ID on every task/list request, including other aliases of that internal account. Missing claims, unavailable shared storage or a migrating link fail closed. They never select a stale private workspace. All existing task and list tools use the same routes and schemas; standalone reminders and Pomodoro keep their internal account ownership.

Only scalar, personally owned list parents qualify. No task creator field, guild/channel parent or orphan can grant access. `create_todo` without a list selects the bot's Personal list; custom lists are shared too. Text keys, numeric creator, statuses, timestamps and unrelated Discord fields survive edits. Both clients use database guards for the relevant personal mutations. Discord edits increment task revisions and invalidate stale confirmations; completion and due changes clear MCP reminders. The Discord scheduler remains independent. Shared MCP alerts bind the numeric owner to the internal account's `todo.due` subscription.

Account and list guards do not expire automatically: a crashed writer must not resume after another writer takes over. A busy response is safe to retry. For a persistent guard, stop/drain both services before an operator clears the matching `task_lock` guard record or `mcp_write_token` list field. Never clear a guard while its process may still write. Deploy both updated runtimes together before enabling shared credentials.

For established accounts, run `python -m scripts.link_discord_todos <internal-account-id>` with the MCP and shared settings. The default report contains only counts and conflicts. Obtain explicit import consent, stop both clients and workers, drain outstanding webhook requests/leases, and use a private backup directory. Apply with `--apply --consent --maintenance --backup-path <directory>`. The script saves a BSON backup and a persistent `mcp_todo_imports` journal, pauses the link, maps Personal to the existing Personal list, suffixes colliding custom names, copies tasks, verifies target/source state and archives source data in the journal before activation. Task IDs and pending event IDs are retained; only one live schedule remains. A single import journal is limited to 12 MiB; larger accounts require an operator migration.

Rerunning an interrupted import uses its journal. Pending alerts require renewed, verified monitoring through the approved Discord sharing client before apply or resume; an old private-client callback is never silently upgraded. Failures before activation undo only journaled inserts and restore the pending/private view. An interrupted migration can also use the same apply flags with `--rollback`. Once active, shared storage is authoritative: automatic rollback is rejected. Disable new links independently by withdrawing the approved client/consent flow, retaining configured storage for active users. On a shared failure pause MCP access/delivery while Discord remains available; reconcile all newer shared changes before planning a reverse migration. General merging of separate Auth0 accounts requires proof of both identities and remains deferred.

Local verification uses two disposable databases, signed test JWTs, injected Discord identities and the real bot persistence methods with scheduler imports isolated. It does not prove live OAuth. Before release, two real staging users must each create groceries through MCP with no destination, read it through Discord Personal, complete it in Discord and read done through MCP, create through Discord and edit through MCP, test custom lists, a reminder and confirmed deletion, reconnect and refresh, try foreign/server IDs, import existing tasks, and rehearse rollback. Record callback acceptance separately from actual ChatGPT output. Sharing remains disabled in production until these gates pass; no production provider settings, databases or imports were changed here.

Independent review reproduced malformed default/retry selection, unsafe import activation and mapped-parent handling, stale fixed reminder snapshots, unrelated schedule claims, subscription authorization and stale Discord moves. Regression tests reproduced these before fixes. Import recovery now pauses requests when a journal precedes the binding transition, and an uncertain activation acknowledgement never triggers automatic deletion of shared data. Keep both services stopped and inspect the binding/journal before recovery in that case.

Deferred minor differences remain in whitespace normalization of `title_key`, population of derived fields on older imported records, and `updated_at` on MCP text/date edits. These do not replace the live release gates.

Final local verification passed 141 tests, compilation and `pip check`. This includes an approved pending-alert import retaining its original event ID and delivering once. Seven stage-prefixed local commits exclude tests and Markdown. Live Auth0, two-user cross-client release and real-account migration/rollback remain unverified. Staging is blocked by missing MCP MongoDB/origin/Auth0 configuration and webhook key.

## Directory submission

1. Follow the [plugin guidelines](https://developers.openai.com/plugins/plugin-guidelines) and [submission checklist](https://developers.openai.com/plugins/deploy/submission). Verify the publisher, provide support contact information, publish the privacy policy covering actual data use, retention and deletion, and complete listing details and artwork.
2. Replace the example MCP and Auth0 URLs in `plugins/productivity-tasks/mcp.json` with the deployed endpoint and discovery values. Add the publisher, website and policy details to `plugin.json`. Keep secrets and reviewer credentials out of both files.
3. The [OpenAI package format](https://developers.openai.com/plugins/build/plugins) requires the server's `extensions.com.openai.auth` block. The [generic 1.0.0 MCP schema](https://agent-plugins.org/schemas/1.0.0/mcp.schema.json) rejects this extension. Keep the required OAuth block and verify the package in the OpenAI portal.
4. From the repository root, run `Compress-Archive -Path plugins/productivity-tasks/* -DestinationPath productivity-tasks.zip` after inspecting the package contents. Upload the ZIP, verify the domain, connect the server and resolve scan findings.
5. Supply a dedicated sample account with password login and no interactive second factor for reviewers. Record the verified scenarios above, provide a walkthrough video and release notes, and submit for review. Publish only after approval.
