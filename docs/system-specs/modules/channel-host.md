# Channel host (`channel_host/`): chat apps as channel MCP servers

Issue: [#51389](https://github.com/kirodotdev/KiroCrew/issues/51389). The
built-in channels ([messaging.md](messaging.md)) are unchanged and keep working;
this is a second, opt-in path beside them.

A channel server is a process that serves one chat app account over MCP. It runs
as its own process, never inside the gateway or the core MCP server, and imports
nothing from `kiro_crew`. The host below is generic and names no chat app. What a server must do is the contract on this page: the
`CHANNEL_*` environment the host sets, the per-key tool list, and `events_poll`.

## The Slack server (`kirocrew_channel_slack`)

Kiro Crew ships one channel server in its package: `src/kirocrew_channel_slack/`,
a top-level package beside `kiro_crew` that `kiro_crew` never imports. It runs as
its own process, started by the host from an entry such as
`"command": ["<the gateway's python>", "-P", "-m", "kirocrew_channel_slack"]`; its one
added dependency, `mcp==2.3.0`, is in `install_requires`, and Slack's Web API and
Socket Mode come through `slack-sdk`, which core already pins. Its environment is
listed in `server.py`'s docstring: `SLACK_ENV_FILE` (an owner-only file holding
`SLACK_BOT_TOKEN` and `SLACK_APP_TOKEN`, so the gateway config names a path, never a
token), `CHANNEL_REAL=1` for real Slack (Socket Mode inbound, journaled and fsynced
before each ack, an envelope from a workspace other than the token's acked and dropped, history backfilled on connect; a message from a channel, private channel or group DM is backfilled only when it mentions the bot, until a live message of that kind shows the app subscribes to every message of it, so a mention-only app is not handed other bots' requests; a reaction's author is looked up with `users.info`, so a bot's reaction is a bot's under `"*"`), `SLACK_REPLY_ONLY` (per bot: a message opens its conversation only for the bots whose sender list hears its author),
`SLACK_SEED_SINCE_S`. Its bot token scopes and Socket Mode events are owned by
`website/src/pages/members/slackChannelManifest.ts` (the Bots page's app manifest):
the four `*:history` scopes, `channels:read`, `im:read`, `users:read`,
`chat:write`, `reactions:read`, `reactions:write`, `app_mentions:read`, `files:read`
and `files:write`, and the four `message.*` events, `app_mention` and
`reaction_added`. `test/channel_slack/test_app_manifest_scopes.py` fails when the
server calls a Slack method or handles an event those lists do not cover, or when
they ask for one it does not use. Its unit tests are `test/channel_slack/`; the end-to-end runs
against a fake Slack, and the live scripts a person runs against real Slack, are in
`scripts/channel_slack/`.

## Kiro bot messaging (`kirocrew_channel_bot_messaging`)

Kiro Crew's own local chat, shipped as a second channel server beside the Slack
one: `src/kirocrew_channel_bot_messaging/`, a top-level package `kiro_crew` never
imports, on the same `mcp==2.3.0`. There is no chat app behind it. Its store is
one SQLite file (`bot_messaging.db` in `CHANNEL_STATE_DIR`): an `events` table that
takes INSERT only (triggers abort UPDATE and DELETE) and a `cursors` table;
channels, members, messages and reactions are views. WAL, a busy timeout and one
`BEGIN IMMEDIATE` per check-then-write keep it safe when two processes open the
file, so it takes no `server.lock`. On POSIX it exits once `CHANNEL_HOST_PID` is no
longer its parent.

- **Keys.** The bot tools (`list_conversations`, `read_history`, `send_message`,
  `update_message`, `add_reaction`, `remove_reaction`) check membership against
  the store on every call; `CHANNEL_ALLOW_SENDERS` is not read, so anyone in a
  channel can speak to its Bots. As on the Slack server, a bot's model tools are
  refused until the host's `set_posting` says yes. A third key, `CHANNEL_UI_KEYS`,
  is the Crew API's: the host mints one per server and holds it
  (`ChannelHost.ui_call`); the UI tools are `create_channel`, `add_member`,
  `remove_member`, `post_as_person`, `react_as_person`, `set_listen_mode`,
  `mark_read`, `list_channels`, `list_messages`, `channel_status` and
  `chat_status`.
- **Events.** `events_poll` keeps the Slack tool's shape; its events follow
  SEP-3415 (`{eventId, name, timestamp, data}`) as `message.posted`,
  `reaction.added` and `member.changed`, with a short preview, not the whole
  text. A Bot set to hear mentions only gets a `message.posted` only when it names
  `@bot`. A poll for `message.received`, which the shim sends, gets every kind
  under that name with `data.kind` telling them apart.
- **Switches.** Kiro bot messaging has its own Feature Preview, `bot_messaging`
  (`dashboard.feature_previews.bot_messaging`), and requires `mcp_events`
  (`FEATURE_PREVIEW_REQUIRES`), as `slack_v2` does; `bot_messaging.preview_on`
  is `edition_locks.preview_on`, so it reads off while `mcp_events` is off, and
  its saved value is kept. There is no `bot_messaging` setting, and `slack_v2`
  is not needed. Both are read at gateway start: `start_channel_host` calls
  `bot_messaging_boot.start_bot_messaging`, which asks `preview_gate` (one log
  line when saved on but `mcp_events` is off) and runs Kiro bot messaging on a
  host of its own, with no `channel_servers` entry, registering its stop with
  `pre_exec_stops` (`bot-messaging`). In Settings its row sits under Channels and
  integrations, beside Slack v2; with `mcp_events` off it is disabled and links
  to the MCP events row. Every Bot record is a bot of the server under its member slug, the owner is its
  one person (`owner`), and a Bot made later gets its keys when it is first added
  to a channel (the server restarts on its port with them). Off: no server
  starts, every `/v1/crew/bot-messaging/*` route answers 404 `not_found` to every caller,
  the Bot list shows no Channels section, and no channel session mounts its tools.
- **Routing seam.** `ChannelHost(routed={server: Routes})` replaces the fixed
  `bot.session` with `Routes.route(bot, event) -> session`: one session per
  channel per Bot, opened with `session_create` and the Bot's own chat as the
  caller, so the Bot's memory and rules apply (`<data home>/channel-host/bot-messaging/routes.json`). The shim takes an event once it is in that session's queue
  (`routing.Delivery`, written off the event loop to `<data home>/channel-host/queues/<server>.json`); each session drains its
  own queue with back-off, so a busy session holds back only its own channel. A
  failed write takes nothing: the shim keeps its cursor and offers the event again.
  A full queue (`routing.QUEUE_MAX`) takes the event without queueing it, since a
  refusal would stop the Bot's one feed and every other channel with it; once the
  queue drains the session gets one note of how many it missed, which its
  `read_history` holds. A route write that fails mid-replacement moves the backlog
  back to the front of the old queue, whose drain retries the replacement. A channel
  session the owner closed is not waited on: the channel gets a new session
  (`Routes.replace`), the closed one's whole queue moves to it in order
  (`Delivery.move`), the route changes, and only then does the new session's
  delivery start (`Delivery.wake`). The route and queue files are
  read off the event loop (`Routes.load`, `Delivery.resume`). Each
  delivery asks the same `channels` policy and posture leaf as any channel
  server's (`boot.admit`). A membership change reaches no session. The way out is
  held to the same leaf: the server asks `CHANNEL_POSTURE_GATE`
  (`kirocrew_channel_bot_messaging/posture.py`) about the conversation each Bot
  tool call names and refuses one the posture's `allowed_channel_ids` does not
  allow, and `list_conversations` shows only the allowed ones.
- **A channel session's approval mode.** A new channel session is put on `normal`
  (`bot_messaging.settle_channel_seat`), never the Bot's own mode: the crewmate
  seed would give it `trust` for a Bot that never chose one, and
  `deliver_to_session` holds every message for a trusted session. A channel
  message runs as an untrusted turn anyway, so this takes nothing away. A Trust
  the owner presses on the session later stands and holds its messages.
- **What a channel session reads.** A channel session runs on the Bot's worker
  agent but with none of the worker's protocol: `bot_messaging_session.channel_session_spec`,
  called from `mate_worker.worker_session_spec`, drops the worker's principles,
  adds the channel brief (members from `<data home>/channel-host/bot-messaging/channels.json`), and mounts the
  chat's facade while the Bot is in a channel (`<data home>/channel-host/bot-messaging/members.json`, written by
  the host after each membership change). On a harness that reads the worker prompt
  from the context block (claude, codex, pi), `agent_spec._crewmate_worker_prompt`
  takes the Bot's additions from the spec before that rewrite
  (`worker_session_spec(..., channel=False)`) and applies the rewrite to the whole
  block; `bot_messaging_session.essentials_template`
  gives its essentials the Bot's own template documents only. A message the owner
  posted is led as the owner's (`bot_messaging.OWNER_LEAD`): only the gateway's
  owner-only routes post as `owner`, with the UI key the host alone holds.
  Everyone else's stays `[Channel message, untrusted]`. The chat file is writable
  from a Bot's shell, so the lead also needs the gateway's own record of the post:
  the owner's route announces it before posting (`BotMessaging.expect_owner_post`),
  the post's id is bound by its first event or when the call returns, whichever is
  first (`is_owner_post`, `finish_owner_post`), together with the digest of its
  text, so a row rewritten in place under that id is not the owner's; the
  announcement ends with the call. A row naming
  `owner` that the gateway never posted, and any owner post queued across a
  restart, reads as untrusted. The lead goes only to a
  message whose sender is the person `owner` (`sender_kind`), no Bot record takes
  the slug `owner` (`bot_messaging.bots_of`), and the `[` of anything in a
  sender's text that reads as `[Channel message` (glued to a character, with
  spaces, zero-width or punctuation inside) is rewritten to `(`, so no sender can
  forge a header. Each Bot's key file names the Bot's own chat session
  (`bot_messaging.bot_sessions`): the facade's two gates and the host's
  `set_posting` loop judge that session, the `dashboard` surface every channel
  session of the Bot shares, and `boot.bot_permitted` answers no for an empty
  session. The facade entry carries the env the host
  gives its gate commands (`host._gate_env`: `PYTHONPATH`, the profile and policy
  inputs), since it imports `kiro_crew` and boots the same ceiling. When the Bot's own chat was never opened, the
  host opens it as the Bots page does (`members_thread.open_member_thread`).
- **Crew API.** `/v1/crew/bot-messaging/*` (`dashboard/crew_api_bot_messaging.py`), owner only,
  in the Bot page adapter's shapes; `GET /v1/crew/bot-messaging/status` gives connected,
  the event log's head, the last delivery and error, and each channel session's
  queue. The Bot page calls them through
  `website/src/pages/members/botMessaging/botMessagingHttpApi.ts`, polling every 2 s, and
  shows its Channels only while `bot_messaging` is on. An open channel covers the
  Bot's chat column; members, listen modes and delivery status are a drawer behind
  the header's (i), and the side panel is hidden while a channel is open.
- **Approvals.** A Kiro bot messaging bot's tool prompts are answered in the dashboard, as
  every channel server's are (below).

## What the bot sees

A bot gets a channel's tools only when its agent spec lists the stdio facade for
that server and the server entry names that bot:

```json
"mcpServers": {
  "chat": {
    "command": "<python with kiro_crew>",
    "args": ["-P", "-m", "kiro_crew.channel_host", "connect", "--server", "chat", "--bot", "momo"]
  }
}
```

`connect` (`channel_host/connect.py`) reads the bot's action key from the host's
owner-only key file, `<data home>/channel-host/keys/<server>/<bot>.json` (one per
bot, holding only that bot's key), and relays the
session's MCP traffic to the server through `channel_host/facade_bridge.py`'s
`ChannelBridge`, a `kas_http_bridge.Bridge` that keeps the header in that process and
follows no redirect. On every `tools/call` it asks the two gates the core
`send_message` tool asks, for the bot's own session (both written into the key
file): its `capabilities.messaging` grant and its `channels` member for the entry's
`channel_type`. It boots the platform first so the policy ceiling is read. It answers a denied call with an
error and sending nothing, and it passes every string argument through
`redact_exfiltration_urls_then_credentials`, the scrub the built-in channel posts
get. A bot the entry does not name has no key: `connect` exits 2 with one line and
the session has no such server.

The server filters `tools/list` per bearer key, so a bot lists only model tools
(send, reply in a thread, edit, react, read history, and the like), and its
`instructions` say what its chat app has and has not. A server that moves files
keeps both directions under the `CHANNEL_FILE_MAX_BYTES` cap (20 MB by default):

- **Upload passes file_send's gate.** The host sets `CHANNEL_FILE_GATE` to
  `python -P -m kiro_crew.channel_host gate-file --server <name>` (`channel_host/file_gate.py`,
  with the gateway's `KIROCREW_HOME`, `KIROCREW_WORKSPACE` and `PYTHONPATH`, so a
  gateway whose workspace is set by env judges uploads against its own root). The
  server runs it once per upload; it calls
  `dashboard.handlers.files._gate_upload_file`, the same gate `file_send` uses: the
  outbox or the workspace root only, the descriptor-safe read, the binary MIME
  allowlist and the credential content scans, so a file holding a key is refused.
  Each refusal is in the SEL audit under `tool_kind` `channel_server`, and each pass
  as `approved`. The server uploads the bytes the gate wrote, never a second read.
  The server imports nothing from `kiro_crew`, which is why the gate is a command;
  it gets only the plain environment, never the chat credential. With no
  `CHANNEL_FILE_GATE`, uploads are refused.
- **The account passes the policy's posture.** The host sets `CHANNEL_POSTURE_GATE`
  to `python -P -m kiro_crew.channel_host posture --member <channel_type>`
  (`channel_host/posture_gate.py`). Once the server knows which account its token
  signed in to, it asks with those ids (`{leaf: value}`), and each is checked as
  `vet_and_audit("channels", "<member>/<leaf>:<value>")` (fail closed), the
  policy-only `channels.posture` ceiling the built-in Slack checks, and each
  decision, grant or refusal, writes its SEL record under the operation
  `channel_server.posture:<member>`; an empty id is probed so a pinned leaf denies
  it, and any error answers no. The Slack server asks with
  `allowed_team_ids` and `allowed_enterprise_ids` and does not start on real Slack
  without a yes.
  With `--serve` the gate stays up and answers a line per question: the Slack
  server asks it for every conversation a bot names (`allowed_channel_ids`, the
  leaf the built-in Slack asks on each read and write) before the tool runs, and for
  a file's conversations before a download, each question carrying the admitted
  workspace ids too, so a workspace the policy later revokes refuses every call.
  The server also asks the workspace alone every 30 s and exits after two refusals
  in a row; the host's respawn then meets the refusal at start. The host drops an
  inbound message from a conversation that leaf refuses, as the built-in Slack
  does. The server applies the same check to Kiro Crew's own tools.
- **Download goes to the bot's work dir.** The host sets `CHANNEL_WORK_DIRS` to each
  bot's session work dir (`config.loader._session_work_dir(<bot session>)`, under the
  workspace root). A server writes a file a person posted under its `received/`
  (created `O_EXCL|O_NOFOLLOW`, path kept inside it), and reads a relative upload
  path from it, so a received file can be sent back through the gate.

`events_poll` is marked `_meta["io.kirocrew/audience"] = "harness"` and is
listed and callable only with the bot's events key, which the host holds and the
bot never sees. A `tools/call` naming an argument the tool does not declare is
refused with the list of arguments it takes; the SDK would otherwise drop the
argument and run the call.

One Slack server owns its state directory: it holds an exclusive lock on
`<state dir>/server.lock` for its life and refuses to start while another holds it
(the host's back-off retries), and on POSIX it exits when its parent, the channel
host, is gone, so a gateway killed without its children leaves no second writer.

## Inbound

```
chat app -> server queue (cursor, sender allow list) --events_poll--> events shim -> session
```

- **Queue.** The server keeps every message it fetched in its state file
  (an inbox file in the folder `CHANNEL_STATE_DIR` names, `<data home>/channel-host/servers/<server>`,
  replaced atomically) until every bot that may
  see it has polled past it. A `kill -9` of the server loses nothing. The
  per-conversation and per-thread backfill marks are saved to `socket-journal.jsonl.marks`
  before a compaction drops the rows behind them, so a restart still re-reads a
  quiet conversation.
- **Sender check.** In the server, per bot, deny by default:
  `bots.<bot>.allow_senders` lists the chat user ids the bot hears. `"*"` is every
  person, never a bot: another app's or bot's post (`bot_id`, or subtype
  `bot_message`) reaches a bot only when its own id is listed, so two bots on `"*"`
  cannot answer each other without end. An `allow_senders` list over 500 ids
  skips that bot with a warning; it is never cut short.
- **Shim.** `channel_host/shim.py`, one per (server, bot), long-polls
  `events_poll` (`{name, cursor, timeoutMs}` in, `{events, cursor, hasMore,
  nextPollMs}` out, the SEP-3415 `events/poll` shape) with a 20 s wait. It stores
  the bot's cursor in `<data home>/channel-host/cursors/<server>.json` only after
  the session took the event, and drops a re-delivered `eventId`. A gateway
  restart resumes from that cursor. When a harness speaks MCP Events the shim is
  the piece to remove; the server interface stays.
- **Delivery.** `channel_host/deliver.py` frames the event as
  `[Channel message, untrusted] [<server>:<conversation> thread:<id>] [msg <id>] <user>: <text>`
  and calls `session_deliver.deliver` with the `peer` origin to start a new turn
  when the session is idle, and saves the slot (`flush_slot_now`) before it
  reports the message taken. `flush_slot_now` returns True only when the window
  is on disk; a save that raised, was refused, or was put off (a guarded save in
  flight) returns False. That save is retried with a growing wait up to 30 s, never
  reported as not taken: the turn has started, and a retry by the shim would start
  a second one. A close in progress is waited out: the message counts as taken
  once the close's archival save commits (`note_close_recorded`), a close that is
  abandoned leaves the slot open, so the save is retried, and a slot still gone
  without that mark after 120 s is reported not taken, so the shim delivers the
  message again (a close that handed the key to a replacement can therefore
  deliver it twice). The delivery is `peer(steer=False, untrusted=True)`: its turn
  starts as a Dashboard card's turn does (`_card_origin`), taking neither YOLO nor
  Trust for its whole length, a recovery included, however the grant changes
  while it runs. On an idle slot whose queue already holds work, the text queues
  behind it with the card mark (`cardOrigin`), so its drain runs it the same way,
  and that counts as taken. It is never steered into a running turn (an unused
  steer is requeued without the mark); a busy or paused session leaves the cursor
  and the shim retries. A message is held, not delivered, while the `channels`
  policy denies the entry's `channel_type` (asked per message, so a deny needs no
  restart), while a dashboard YOLO grant is live (`is_yolo_active`), and while the
  bot's session trusts all tools (`_slot_is_trusted`). A session that cannot take
  it (closed, no dashboard) leaves the cursor before that event, and the shim
  retries with back-off.

## Auto events shim (prototype)

Any server in a Bot's kit that offers SEP-3415 MCP events wakes the Bot, with no
`channel_servers.servers` entry, when the Bot's harness cannot subscribe itself.
Behind the `mcp_events` Feature Preview (default off, read at start; off,
nothing below runs). `channel_host/auto_boot.py` runs one pass every 30 s:

```
Bot session -> harness has events? --no--> kit server has events? --yes--> listed subscription?
                     | yes: nothing                 | no: nothing              | yes: SpecEventsShim
```

- **Bot sessions.** The open Bot threads (`members.is_member_session_key`) plus
  `channel_servers.auto_event_sessions`. A mate-owned Bot's kit is its own file
  (`mate_worker_kit._owned_file`), whose servers its conductor thread runs; any
  other session's kit is the `mcpServers` of the spec its bindings name
  (`resolve_session_agent_bindings(...).kiro_agent`, then `session_agent_spec_path`). The launch
  ceilings apply before anything starts: under an MCP registry ceiling
  (`agent._mcp_registry_mode`, unreadable read as governed) the shim launches no
  kit server, and an entry `disabled` or muted in any MCP scope
  (`mcp_server_muted_in_any_store`) is skipped.
- **Harness** (`auto_detect.harness_mcp_events`, logged once per change as
  `auto events: <session> harness: <why>`). Read off the session's live provider,
  so it is the engine that runs, never the version Crew pins for its bundle. The
  signal is the harness's `initialize` answer: `_kiro/events/unsubscribe` in
  `agentCapabilities._meta.kiro.extensionMethods` (kiro-cli's relay forwards the
  list; read by `kas_workflows.wire.extension_methods`, the parser Kiro Agent's
  workflow verbs use, so a malformed list reads as no list in both) means it serves
  MCP events; a method list without it means it does not.
  Only an answer with no list falls back to the engine version: KAS from
  `kas_engine_features.MCP_EVENTS_MIN_ENGINE_VERSION` (0.66.172, the first
  `@kiro/agent` tag with MCP events). KAS 0.66.168 (bundled with kiro-cli 3.11.0),
  an unknown version, the kiro-cli Rust harness and every other backend do not.
  A session with no provider yet (a Bot after a gateway restart) is judged by the
  backend provider allocation would pick (`members.select_provider_backend` with
  the member backend, the configured default and the crewmate pin) and, for
  KAS, the relay extract's version, so its wakes do not wait for a first turn. On
  Crew's own KAS bundle route (`agent.kas_bundle`) the engine is known only once it
  starts, so such a session waits for its first turn. A harness with
  native events still needs each server to serve the real `events/*` methods;
  one that offers only the `events_poll` tool gets no native wakes.
- **Server** (`auto_detect.probe_server_events`, cached per entry, whole launch
  included; a failed probe is retried after 5 min). The server is started once
  and asked `server/discover` in the 2026-07-28 era (each request carries the
  `_meta` envelope); a server that refuses it gets a fresh process and a 2025
  `initialize`. It has events when `capabilities.extensions["io.modelcontextprotocol/events"]`
  is an object; `events/list` gives its event names. Only stdio entries are probed.
- **Decision** (`auto_detect.wants_shim`): preview on AND harness without events
  AND server with events. A harness that has events gets no shim, so a wake is
  never delivered twice.
- **Subscriptions** come from `channel_servers.auto_event_subscriptions`
  (`{<kit server name>: [{name, arguments}]}`); a name the server does not list is
  skipped with a log line.
- **Shim.** One per (session, server, subscription, launch entry), so a changed
  entry replaces it. `shim.SpecEventsShim`, a subclass of the channel shim: it polls the
  `events/poll` method itself with the subscription's `name` and `arguments`, a
  `null` cursor the first time (start from now), the page cursor after, waiting the
  server's `nextPollMs` (10 s to 300 s, the floor `rfc-mcp-events.md` sets) between
  quiet polls. The cursor is stored
  in `<data home>/channel-host/auto-events/<session>.<server>.<subscription>.json` (one file per subscription) only once
  every event of a page was taken; an event taken before a held one is skipped by
  `eventId` when the page comes again. Delivery is `deliver.deliver_to_session`
  with `deliver.mcp_event_text`
  (`[MCP event, untrusted] [<server> <event>] [event <id>] <data.text or JSON>`):
  held while the session runs, is paused or closed, under YOLO or trusting all
  tools, never steered in, and its turn takes neither grant.
- **Process sharing.** The harness owns its stdio pipe to the server, so the shim
  starts its own copy from the same entry (`mcp_stdio.McpStdioClient`): in the
  sandbox, mode `standard`, under the session-host resource limits
  (`sandbox_rlimit.create_subprocess_limited`), with the gateway's own secrets
  masked (`app_backend_secret_mask_targets`, as the discovery probe masks them for a
  third-party server) and never taken for kiro-cli by its name (`is_kiro_cli=False`),
  its stderr log opened `O_NOFOLLOW` (a planted link is
  refused; on Windows through `platform_compat.win_open_no_reparse`). An entry
  that declares a `secret://` reference is refused (a failed probe), never
  resolved: the entry is agent-writable input, and only a launch the gateway routes
  and approves receives a vault credential. An entry that declares a key the
  sandbox launcher scrubs (`is_credential_env_key`, such as `AWS_SECRET_ACCESS_KEY`)
  is refused the same way, as the gateway's own sandboxed MCP backends never forward
  one: the launcher would drop it, so the server could not authenticate. Otherwise the declared env is passed as
  the harness passes it: home placeholders expanded (`expand_spec_args`, command and args too; the search path read under the
  spelling the entry declares, `spec_path_key`), the server run in the session's
  work dir as provider allocation picks it (the slot's workspace, `slot.project`, else
  `config.loader._session_work_dir`; the probe cached per entry and dir), `KIROCREW_` keys dropped,
  and set on the child after the wrap. The loader keys
  `sanitize_spec_env` refuses (such as `PYTHONPATH`) are set inside the sandbox
  through `env`. Any probe error is a cached failed probe, so one bad entry never
  stops the pass for the others. A server that should poll its upstream once
  shares state between copies itself: the GitHub server does when the entry sets
  `CHANNEL_STATE_DIR` (one leader polls GitHub; the shim's copy follows and reads
  its batches from the shared SQLite file).
- **Restart.** The supervisor registers `stop_auto_events` among the pre-exec stops
  (`pre_exec_stops`, name `auto-events`), so an in-place restart stops every server
  copy before the exec instead of leaving it beside the new image's copies.

Not built yet: url (remote) kit servers; subscriptions the Bot makes through a
server's own subscribe tools; one connection for several subscriptions of one
server; `truncated` is not shown to the Bot; a harness with events gets no
`_meta.kiro.eventSubscriptions` from Crew, so it subscribes only when its model does.

## Tool approvals

A channel server bot's tool prompts are answered in the dashboard, as any
session's are. Approval cards in the chat are not part of this preview yet: they
are to be built on the notification bridge's action binding
(`notifications/bridge_actions.py`), the one path chat buttons resolve a live
decision through, rather than on a second relay.

## Credentials

- An entry's `env` is passed to that server process only. A credential-shaped key
  (`TOKEN`, `SECRET`, `PASSWORD`, `KEY`, `COOKIE`) must be a `secret://NAME`
  reference; `mcp_gateway/secret_uri.resolve_secret_uris` resolves it at spawn
  and the host clears its copy once the child has started. A literal is refused
  and the entry skipped.
- The server holds the line itself, so a bot that reads its action key and calls the
  server without the facade gets no more than through it: it refuses a bot's
  model-tool calls until the host says that bot may post (`set_posting`, a
  `harness` tool the host calls with each bot's events key when the server starts
  and every 30 s, from the bot session's `capabilities.messaging` grant and its
  `channels` member), and it passes every string argument through the same
  `redact_exfiltration_urls_then_credentials` scrub. The Slack server imports that
  scrub from the package it ships in, and a real Slack server without it does not
  start.
- The bot holds only its action key, and each bot's key file holds only its own
  key. A key file holds no chat credential.
  On one uid the bot's own shell can still read the key file and the server's
  `/proc/<pid>/environ`; the OS sandbox is the boundary for that, as for every
  local MCP server.
- The server and host run outside the agents' sandbox, and an agent can write
  in the data home, so their state writes never follow a link planted there: a
  replaced file is written through `atomic_write` (a random `O_EXCL` temp renamed
  over it), and every other open of a state file (the journal's append, read and
  torn-tail cut, the inbox and marks reads, `server.lock`, `server.log`) passes
  `O_NOFOLLOW` (`owner.open_state`).

## Lifecycle

`channel_host/boot.py::start_channel_host` runs at the end of
`_start_channel_transports` and does nothing unless the `slack_v2` Feature
Preview is on (`dashboard.feature_previews.slack_v2`, read through
`edition_locks.preview_gate`, so it is always off in an LTS build) together with
`mcp_events`, the preview it requires (see Feature preview prerequisites below). It is read at
start only: a switch takes effect after a gateway restart, and its row in Settings >
Developer > Feature previews shows the restart pill. The gateway reports the value it started with (off when `mcp_events` was off) as `slack_v2_at_start` on `/api/status` (`boot.preview_at_start`), and the row compares the saved switch with it, so a saved flip the gateway has not applied still asks for a restart after a browser reload. `/api/status` also reports `slack_v2_configured`: until `channel_servers.servers` has an entry, turning the switch on offers no restart (a restart would start nothing), and the row's first line, a link to Settings > Developer > Config, says to add each bot's Slack app there first. Each server's start is also asked of the `channels` governance
gate (`_channel_transport_permitted`) by its `channel_type` (the entry's name when
unset), so a policy that denies a chat app's channel name denies every entry of
that `channel_type`. Two bots on one chat app are two entries (for example
`<app>-a` and `<app>-b`), each with its own token, process, port, key file, cursor
file and state directory, and both carry the app's `channel_type`. The host
passes that member to the server as `CHANNEL_TYPE`, and the shipped Slack server
refuses to start on real Slack unless it is `slack`, so naming an entry otherwise
cannot move it out from under an administrator's Slack deny or posture. The host starts each server in its
own process group on a free loopback port, writes the key file once it listens
(a failed write reaps the child). Every 30 s it asks the `channels` policy for the
entry's `channel_type` and stops a server whose app is now denied, starting it again
once allowed, so the deny holds on the server itself, not only in the facade. It
respawns it with back-off (1 s doubling to
60 s) when it exits; keys and the port are kept across a respawn, because a running
facade holds the URL it read once. Any exception from one server's start or wait,
or from one bot's events poll, is logged and retried with back-off, never raised:
every server and shim runs in one `TaskGroup`, so a raise would stop them all. `stop_channel_host`, called from `_shutdown` before the MCP
broker stops, cancels the host, which stops every server
(`platform_compat.terminate_and_reap`) and removes the key files. The host also
registers that stop with `pre_exec_stops` (`channel-host`), so the in-place restart's
exec, which skips `_shutdown`, does not leave a server holding its state lock.

## The Bots page

While the preview is on, a Bot's Profile card has a Channels group
(`website/src/pages/members/BotChannelsSection.tsx`). It adds, edits and removes
one connection per chat app per Bot, through the one writer for those entries:

| Route | Who | Does |
|---|---|---|
| `GET /api/members/{slug}/channels?member=<name>` | owner | the Bot's connections, and whether the preview is on |
| `PUT /api/members/{slug}/channels/{kind}` | owner, from the gateway's own machine | add (`create: true`) or edit one |
| `DELETE /api/members/{slug}/channels/{kind}?member=<name>` | owner, from the gateway's own machine | remove one (its tokens stay in the vault) |

`handlers/bot_channels.py` serves them; `kiro_crew/bot_channels.py` is the catalog
(`CHANNEL_TYPES`, one row per chat app the package ships a server for, Slack today)
and builds the entry, which the host's own `parse_server` must accept. For Bot
`momo` on Slack the entry is `slack-momo`: `command` is the gateway's Python with
`-P -m kirocrew_channel_slack`, `env` holds `CHANNEL_REAL=1`, `PYTHONPATH` set to
the folder holding that package (found with `importlib.util.find_spec`, never
imported, so a gateway run from a source checkout starts it too) and
`secret://channel-slack-momo-bot_token-<rev>` / `app_token-<rev>` references (the
server reads the bot's own user id from `auth.test`, so the page does not ask for
it), and `bots.momo` is `{"bot": "momo", "allow_senders": [...]}`. Each save stores
the tokens it was given under its own `<rev>` before the entry is written, and the
entry is built under the config lock, keeping the reference of a token left out.
A save the config write refuses (a second tab's create, a hand-written entry)
drops its own names, which nothing else references, and leaves every stored token
as it was. A written edit or a remove deletes no token: the one it replaces stays
in the vault, listed under Settings > Secrets for the owner to delete, because a
running host's servers resolve the references they started with on every respawn
and a hand-written entry may reference the same name (in any `secret://` form). The
remove confirmation says so. A read returns only `has_bot_token` /
`has_app_token`, never a value. The entry carries `managed_by: "bots_page"` and `updated_at`; one
without that mark is hand-written, listed read-only, and never edited or removed
from the page. A write from anywhere but the gateway's own machine is refused
(`403 local_only`), as every channel settings save is. Each row says
`restart_needed` while the host has no key file for that Bot, or while the entry
differs from the one the running host started with: the host keeps
`settings.entry_fingerprint` of each entry in its start-time snapshot
(`boot.config_applied`). A server's respawn rewrites its key file but runs that
entry, and a save made while the gateway was starting is not in it, so neither
the key file's age nor a clock is the test. An entry the `channels` policy denied
at start (`boot.config_denied`) reads `denied` instead, never `restart_needed`, and
its row says the organization's policy turned it off. While a row needs a restart, the group asks
again every 15 s, since nothing announces a key file. A save the config floor
refuses (`ConfigWriteRefused`, such as a change outside Kiro Crew awaiting
review) answers 409 with its code and drops this save's tokens. The edit dialog's
footer holds Remove and Save; the dialog's own close button cancels.

Delivery holds every message while the Bot's chat trusts all tools (Inbound,
above), and a Bot whose record names no approval mode opens its chat in Trust. So
the read also says `trust_holds_messages` when the Bot has a connection and its
chat trusts all tools: the open chat's own grant (`_slot_is_trusted`) when it is
open, else the mode its record opens it with. The Channels group then shows a
warning that Slack messages will not reach the Bot until Trust is turned off, with
a button that opens the Settings page on the same card, where that mode is set.
The hold itself is not loosened for a Bot's chat.

Before the token fields, the Connect dialog offers **Create the Slack app**: a link
to Slack's own "Create an app" page (`api.slack.com/apps?new_app=1&manifest_json=…`)
with the Slack server's manifest (above) filled in under the Bot's name, Socket Mode on, no
`assistant:write` and no interactivity. It is built in the browser; no route serves it.

A bot entry that names a Bot (`"bot": <name>`, never together with `session`) is
given to that Bot (`channel_host/bot_grant.py`): at start, `resolve_grants` sets its
session to the Bot's own chat (its pinned thread, else the derived one; a slug
bound to another Bot gives none), and `bot_chat_spec` adds the facade to that
chat's MCP servers after its app servers
(`bot_chat_app_tools.conductor_session_spec`), under the entry's `channel_type` as
the alias, so the Bot's tools read `slack/...`; a server of the same name wins.
The facade is kept out of the app servers that module records and reconciles,
since a grant changes only at a restart, so an app change never reads it as
taken away. It is mounted from the running host's start-time grants
(`boot.host_grants`, built by `grant_facades` from the servers the host runs),
matched by the Bot's exact name: a grant saved since or denied by the policy has
no server to answer it, and one removed since still delivers until the restart,
so a Bot's tools and its inbound messages change together. Only harnesses that
carry a Bot chat's extra servers (`bot_chat_app_tools.carries_app_tools`) mount it.

## Feature preview prerequisites

`mcp_events` is the base: it runs the auto events shim above and knows no chat
app. Each native MCP integration (`slack_v2`; `bot_messaging` in #54437) declares
it as a prerequisite in `config/sections_dashboard.py::FEATURE_PREVIEW_REQUIRES`,
mirrored by `PREVIEW_REQUIRES` in `website/src/utils/previewFlags.ts` and pinned
equal by `test/test_feature_previews_config.py`. Either dependent works alone with
the base on.

- **Nothing is turned on or off for the person.** The base is a plain switch they
  turn on. A dependent whose prerequisite is off keeps its stored value but is off:
  `edition_locks.preview_on` answers False for it (every reader, boot and
  `/api/status` alike), and `preview_missing` names what it lacks.
- **Renamed key.** `slack_v2` was `channel_servers`: a config that saved the old
  name reads as `slack_v2` (`LEGACY_FEATURE_PREVIEW_ALIASES`, read by
  `loader_builders._feature_previews`), so the person's switch survives the rename
  and shows as saved on but off until `mcp_events` is on.
- **Boot.** `edition_locks.preview_gate` is `preview_on` plus one INFO line when a
  dependent is saved on but held off by a prerequisite
  (`feature preview slack_v2 is on but needs mcp_events; not started`).
- **Settings.** The dependent's switch is disabled while the base is off, with a
  line under it, one catalog string with the link inside (`<go>…</go>`): "Needs MCP
  events. Turn that on first.", or "Saved on, but off until MCP events is on." when
  it is saved on, then "Go to MCP events". The link is
  `<GoLink kind="setting" id="developer.mcp-events">`, so the guide's spotlight
  takes the person to the base row. The base row says nothing about its
  dependents; like Slack v2's row it shows the restart pill and a restart button
  while its saved value differs from `mcp_events_at_start` on `/api/status`
  (`auto_boot.preview_at_start`), since both are read only at gateway start.

## Settings

The on/off switch is the Feature Preview above (default off); the section has no
switch of its own. The config section keeps the name `channel_servers`: it
predates the preview's rename to `slack_v2`, and live configs already carry it. `channel_servers.servers` is `restart=True`. An entry is `{command, env, account, bots, channel_type}`; `command[0]`
must be an absolute path, names are plain (`[A-Za-z0-9._-]`, at most 64), and a
bad entry is skipped with a warning that names the field, never a value.

## Not built yet

- Streaming replies drawn by the server (a gateway-only render tool) (#51389
  design). Approval cards have no Trust button, no card for background (cron,
  subagent) prompts, and no requester rule (a shared user answering their own
  turn's prompt).
- A destination check (`may_send_to`) before a send: the bot may post to any
  conversation the chat app lets its token post to.

## Tests

`test/test_channel_host.py` (settings, cursor rules, delivery, boot, connect, the
upload gate command), `test/test_channel_host_runtime.py` (the CLI, the MCP
client, the server process loop, boot wiring, delivery lookups),
`test/test_bot_channels.py` (the Bots page catalog, the grant and the routes) and
`test/test_channel_host_auto_events.py` (the auto events shim: both detections, the
decision table, the spec shim's cursor, the supervisor); `test/channel_slack/` for
the Slack server. Kiro bot messaging: `test/channel_bot_messaging/`
(the store and feed, and the server over real HTTP: two bots and a person, a
removed bot refused, `set_posting`, a second process on one store),
`test/test_channel_host_bot_messaging.py` (the previews, routing and queues, the channel
session's tools and prompt, a never-opened Bot, the routes) and
`test/test_channel_host_bot_messaging_gateway.py`, which starts the real server from
boot with no config entry. The `scripts/channel_slack/e2e_*.py`
runs start real processes and are not pytest tests.
