# AG2 Assistant Usage Guide

## Quick Start

### 1. Install

```bash
pip install "ag2-assistant[gemini]"   # or [openai], [anthropic], [ollama], [all]
```

Model provider libraries are extras; a bare `pip install ag2-assistant` can run only the
Claude Code / Codex CLI logins until you add one.

Or from source:

```bash
git clone https://github.com/ag2ai/ag2-assistant.git
cd ag2-assistant
pip install -e ".[dev]"
```

### 2. Configure

Create a `.env` file in your project root:

```env
GEMINI_API_KEY=your-key-here
```

Other providers:

```env
OPENAI_API_KEY=sk-...
ANTHROPIC_API_KEY=sk-ant-...
```

### 3. Talk to your agent

```bash
ag2-assistant agent "What's on my calendar today?"
```

## CLI Commands

### `ag2-assistant agent <message>`

Send a message to your personal AI agent.

```bash
ag2-assistant agent "Summarize the latest news about AI"
ag2-assistant agent "Write a Python function that sorts a list"
ag2-assistant agent "What did I ask you about yesterday?"
```

### `ag2-assistant chat`

Start an interactive, multi-turn conversation in your terminal (the single-shot
`ag2-assistant agent` is better for scripting/one-offs).

```bash
ag2-assistant chat                     # talk back and forth; type 'exit' or Ctrl-D to quit
ag2-assistant chat --sandbox docker    # run shell/code in a container (needs the [docker] extra)
ag2-assistant chat --no-memory         # don't learn from this chat
```

It keeps one chat, so AG2 Assistant remembers earlier turns, asks permissions via the
desktop popup, and learns your profile as you go.

### `ag2-assistant version`

Show the installed version.

```bash
ag2-assistant version
# ag2-assistant 0.5.1
```

### `ag2-assistant gateway`

Start the AG2 Assistant gateway — a REST + WebSocket API any UI client (web, desktop, mobile) can drive.

```bash
ag2-assistant gateway                 # http://127.0.0.1:8800
ag2-assistant gateway --port 9000 --no-memory
```

**Built-in web UI.** Open `http://127.0.0.1:8800/` in a browser for a ready-made
chat client (also served by `ag2-assistant run`). It's a single self-contained page
(vanilla JS over the WebSocket) styled to match ag2.ai: streaming markdown replies,
file attachments, a stop button, light/dark following your system, and
permission/HITL prompts rendered inline as cards. The **History** button lists
past conversations and lets you resume any of them. Use it as-is or as a reference
for building your own front-end against the API below.

**Long messages.** User messages taller than twelve displayed lines start with a
compact preview; **Show full message** expands the complete text, and **Collapse
message** restores the preview. Assistant code blocks and Markdown sections with
headings have their own Expand/Collapse buttons. Long code blocks stay open while
streaming and fold after generation finishes; manual choices survive streaming
updates. Folding only changes the display, keeping the original message intact.

**Resumable conversations.** Each chat's full event history is persisted to
`~/.ag2assistant/chats.db` after every turn (via AG2's event log) and reloaded into a
fresh stream on demand — so conversations survive a gateway restart with complete
context, not just a text transcript. This applies to **every** surface (web and
all chat channels), keyed by chat id.

**Custom Cards.** Ask for a custom visual answer or template, then refine it in Chat.
The `card-author` Skill creates independent drafts with version history; experiments
stay in that Chat across restarts. Only the current version of each draft offers
**Save definition**. Choose its name and filename to save a reusable definition into the Profile's
`cards/` directory in Files. A name or filename collision requires **Replace** or
**Save as copy**; current instance values stay in Chat, separate from the saved worked
example. You can also explicitly ask the assistant to save or restore an earlier
version. Saved definitions become available on the next Turn, including in other
existing Chats. `card-author` and `rich-views` have independent switches in Settings;
turning authoring off preserves historical previews and their Save buttons.

**Saved Card instances.** Every completed rendered Card offers **Save instance**,
including older draft versions. Save as lets you choose a filename and existing
Directory in this Profile's Files space. Each confirmed Save creates a new
`.card-instance.yaml` file; an occupied destination requires a different name.
Saving an instance and saving its reusable definition are independent choices.

In Chat and Screens, Cards with a data source can refresh when displayed or through
**Refresh**. Custom Python sources require **Review source → Approve version** in
each Profile. Once approved, the review button disappears for that version, including
after a refresh error or reopening the page. Errors retain the last good values and
show the execution failure; **Refresh** remains available to retry. Changing the code
or its supporting files requires approval of the new version.

Open the file from Files for a passive Card preview: buttons and inputs are inactive.
Use **Edit** to change its UTF-8 YAML source, then **Save** and **Preview** to see the
saved values. Concurrent edits keep the existing **Reload** / **Overwrite** flow.
Malformed or unsupported files show a preview error with source editing and download
still available. Copies survive deletion of their Chat or Card definition, and use
ordinary Files rename, move, download and upload controls.

The Profile API exposes `POST /api/p/{pid}/chats/{chat_id}/card-instances/save`
with `surface_id`, captured `message`, relative `path` and stable `request_id`, and
`GET /api/p/{pid}/card-instances?path=…` for validated instance previews. Retry the same
Save payload after a lost response; start a new Save to create another copy.

Endpoints:

```
GET  /api/health                      -> {status, model, chats, ...}
GET  /api/activity                    -> {ts, idle_since, holds: [{kind, ...}]}  (see Activity)
GET  /api/chats                       -> {chats: [{chat_id, updated, preview, turns}]}
GET  /api/chats/{id}                  -> {chat_id, messages: [{role, text}]}
GET  /api/hitl/pending                -> {pending: [{id, text, options, path, ...}]}
POST /api/message   {text, chat_id}   -> {reply, chat_id}
POST /hitl/{id}/answer  {answer}       -> {ok: true}   (answer a permission prompt)
GET  /hitl/{id}                        -> styled HTML question page
WS   /api/ws                           -> send {text, chat_id};
                                          receive {type: thinking|question|reply|error};
                                          answer a question with {type:"answer", id, answer}
```

**Human-in-the-loop on the gateway.** When the agent needs permission (or asks a
question) mid-turn, the gateway surfaces it instead of blocking silently:
- **WebSocket clients** receive a `{type:"question", id, text, options, path}` frame
  and answer over the same socket with `{type:"answer", id, answer}` — the turn
  resumes and streams its `reply`.
- **REST clients** can poll `GET /api/hitl/pending` and `POST /hitl/{id}/answer`,
  or just open the styled `GET /hitl/{id}` page in a browser.

Unanswered prompts time out (default 5 min) and are treated as a denial, so a turn
never hangs forever.

Example:

```bash
curl -X POST http://127.0.0.1:8800/api/message \
  -H 'Content-Type: application/json' \
  -d '{"text":"What is the capital of Japan?","chat_id":"u1"}'
# {"reply":"The capital of Japan is Tokyo.","chat_id":"u1"}
```

Each `chat_id` keeps its own isolated multi-turn conversation. For
distributed/multi-agent deployments, the agent can also be served over WebSocket
through an AG2 Hub.

### `ag2-assistant run`

Run **everything in one process** — the REST/WebSocket gateway plus every channel
whose token is configured (Telegram/Discord/Slack), all sharing one agent and one
learned profile.

```bash
ag2-assistant run                      # REST/WS on :8800 + all configured channels
ag2-assistant run --no-rest            # channels only, no HTTP API
ag2-assistant run --port 9000          # REST/WS on a different port
ag2-assistant run --sandbox docker     # run shell/code in an isolated container
```

AG2 Assistant starts only the channels it finds tokens for, so set whichever of
`TELEGRAM_BOT_TOKEN` / `DISCORD_BOT_TOKEN` / `SLACK_BOT_TOKEN`+`SLACK_APP_TOKEN`
you want live. Press Ctrl+C to stop everything cleanly.

### `ag2-assistant onboard`

Run the first-run interview — AG2 Assistant asks your name, location, working hours, and
preferred answer style (all skippable), then seeds its profile and `AG2ASSISTANT_LOCATION`
so it starts out knowing the basics.

```bash
ag2-assistant onboard            # ask the questions (desktop popup)
ag2-assistant onboard --force    # re-run even if already onboarded
```

This runs **automatically the first time** you talk to AG2 Assistant (on the CLI or any
channel) when there's no profile yet — answered through the same surface you're on
(the desktop popup, or buttons/free-text in your chat). It's asked once; the marker
lives at `~/.ag2assistant/onboarded`.

### `ag2-assistant setup` (coming soon)

Interactive setup wizard for first-time configuration.

```bash
ag2-assistant setup
# ? Which LLM provider? (gemini / openai / anthropic)
# ? API key: ****
# ? Enable Telegram? (y/n)
# ? Telegram bot token: ****
# Configuration saved to ~/.ag2assistant/config.yaml
```

### `ag2-assistant status` (coming soon)

Check the status of the gateway, connected channels, and active chats.

```bash
ag2-assistant status
# Gateway: running (ws://127.0.0.1:8789)
# Channels:
#   telegram: connected (2 active chats)
#   discord:  connected (1 active chat)
#   slack:    not configured
# Agent: idle
# Uptime: 3h 42m
```

## Messaging Channels

AG2 Assistant connects to your favorite messaging platforms. Your agent responds to direct messages and can be mentioned in group chats.

### Attachments

Unsent chat drafts retain their text, attached files, workspace file references and
input position when you navigate between sections or chats. Each profile and thread
has its own draft, kept in the current browser tab until the page is closed or reloaded.
Sending a message clears only that thread's draft.

Drop a file into any chat (Telegram, Discord, or Slack) and AG2 Assistant reads it:
images and PDFs are understood visually, video goes to the model natively
(provider permitting), and text/code files are inlined. Voice messages and other
audio are transcribed with OpenAI (`gpt-4o-mini-transcribe`, needs `OPENAI_API_KEY`)
and the agent receives the text. Every file is also saved in the profile workspace
under `uploads/`, so the agent can read formats it cannot see directly (`.docx`,
`.xlsx`). Add a caption to ask something specific ("summarise this PDF"), or send the
file on its own. Slack needs the `files:read` scope for this to work.

### Telegram

1. Create a bot via [@BotFather](https://t.me/BotFather) (`/newbot`) and copy the token.
2. Add it to your `.env`:

```env
TELEGRAM_BOT_TOKEN=123456:ABC-DEF...
```

3. Run AG2 Assistant on Telegram:

```bash
ag2-assistant telegram
# AG2 Assistant is live on Telegram. Press Ctrl+C to stop.
```

4. Message your bot on Telegram.

**Receiving files:** Ask the bot in Telegram to send a file and it uploads it to
that chat and topic. JPEG and PNG appear as photos, and supported MP4s play in
the chat. Other formats and media Telegram rejects arrive as documents. To keep
the original file, ask for it as a document. The upload limit is 50 MB per file,
and the bot needs read access to the file. Browser messages do not trigger Telegram uploads.

**In DMs:** the agent responds to every message.

**In groups:** the agent only responds when you `@mention` it (or reply to one of its
messages). Add the bot to a group, then `@youragent what's the weather?`.

Each chat is its own isolated conversation, and AG2 Assistant tags what it learns about
you with the `telegram` platform.

**Choosing a profile:** one bot serves every profile in your install. The first time a
conversation speaks, it lands in your only profile — or, if you have several, the bot
asks which one to use before doing anything else. Send `/profile` at any time to pick
from the list, or `/profile Work` to switch straight to one by name.

Each conversation remembers its own choice across restarts, so a group can sit in one
profile while your DM sits in another. Switching moves that conversation to a fresh
chat (a chat cannot cross profiles); the one you left is untouched. `/profile` works in
DMs only — a group's profile is set from **Settings → Channels**.

### Discord

1. Create an application + bot at the [Discord Developer Portal](https://discord.com/developers/applications).
2. Under **Bot**, enable the **Message Content Intent** (required to read message text).
3. Copy the bot token into `.env`:

```env
DISCORD_BOT_TOKEN=your-token
```

4. Invite the bot to your server (OAuth2 → URL Generator → scopes `bot`, permissions: Send Messages, Read Message History).
5. Run it:

```bash
ag2-assistant discord
# AG2 Assistant is live on Discord. Press Ctrl+C to stop.
```

**In DMs:** responds to every message.

**In servers:** responds only when you `@mention` it. Discord renders Markdown,
so replies keep their formatting; long replies are split across messages.

### Slack

AG2 Assistant uses **Socket Mode**, so no public URL is needed.

1. Create a Slack app at [api.slack.com/apps](https://api.slack.com/apps) → **From scratch**.
2. **Socket Mode** (left nav) → enable it. This creates an **App-Level Token** (`xapp-…`) with `connections:write` — copy it.
3. **OAuth & Permissions** → add Bot Token Scopes: `app_mentions:read`, `chat:write`, `im:history`, `im:read`, `reactions:write`. Install to your workspace and copy the **Bot User OAuth Token** (`xoxb-…`).
4. **Event Subscriptions** → enable → **Subscribe to bot events**: `app_mention` and `message.im`. Save.
4b. **App Home** → enable the **Messages Tab** and check "Allow users to send messages" (otherwise DMs are turned off).

> After changing scopes/events you must **reinstall** the app (Slack shows a banner). The bot token may change on reinstall — update `.env` if so.
5. Add both tokens to `.env`:

```env
SLACK_BOT_TOKEN=xoxb-...
SLACK_APP_TOKEN=xapp-...
```

6. Run it:

```bash
ag2-assistant slack
# AG2 Assistant is live on Slack. Press Ctrl+C to stop.
```

**In DMs:** responds to every message.

**In channels:** responds only when you `@mention` it (invite the bot to the channel first). Replies use Slack mrkdwn formatting.

While the agent is working it adds a 👀 reaction to your message, and removes it once it replies.

### WhatsApp (coming later)

WhatsApp integration via webhook/API. Details TBD.

## Configuration

### Environment context (date, time, location)

AG2 Assistant automatically knows the **current date and time** from your system clock
(refreshed every turn). To also tell it **where you are**, set a location in `.env`:

```env
AG2ASSISTANT_LOCATION=Sydney, Australia
```

Now it can answer "what's the time here?" and reason about your local context.

### Config file & precedence

Configuration resolves in this order (later wins):

1. Built-in defaults
2. Global `~/.ag2assistant/config.yaml`
3. The active profile's `~/.ag2assistant/profiles/<id>/config.yaml` overlay
4. `AG2ASSISTANT_*` environment variables (from `.env` or the shell)

So you can keep a base global `config.yaml`, override per profile, and override
per-run with an env var. (Point the whole install root elsewhere with `--data-dir`
or `AG2ASSISTANT_DATA_DIR`.)

### `~/.ag2assistant/config.yaml`

```yaml
llm:
  provider: gemini
  model: gemini-3.6-flash
  api_key_env: GEMINI_API_KEY
  aggregate_model: gemini-2.5-flash
  compact_model: gemini-3.6-flash
  call_timeout_s: 180
  call_retries: 2
agent:
  name: ag2-assistant
  system_prompt: You are AG2 Assistant, a helpful personal AI assistant.
gateway:
  reply_timeout_s: 600
tools:
  sandbox: local
memory:
  aggregate_every_n_turns: 4
```

`aggregate_model` (optional) runs the passive memory-distillation pass on a
cheaper model than your main one — handy on long chats. On Gemini this
defaults to `gemini-4-hydrogen`; set it explicitly to override, or set it to
your main model to disable the saving.

`compact_model` (optional) summarises long history on a different model than the
turn's, with the same provider, credentials and provider options. On Gemini this
defaults to `gemini-4-hydrogen`; other providers, or a custom `base_url`, compact with
the turn's own model unless it is set. A slow thinking model can exceed the compaction time
limit (`memory.compact_timeout_s`, default 180 s, applied to each summary call; one
compaction may make several), so pick a faster one here.

`llm.call_retries` retries a failed model call after connection errors, network
timeouts, interrupted response streams, HTTP 429 and transient HTTP 500/502/503/504
errors. The default is two retries with exponential backoff; `0` disables them.
Each attempt gets a fresh `llm.call_timeout_s` window. Previously completed local
tool calls remain in the conversation. Provider SDKs can also perform their own
internal retries. Authentication, invalid requests and cancellation are not retried.

### Environment variable overrides

Every key above also has an env override (these win over `config.yaml`):

| Env var | Overrides |
|---|---|
| `AG2ASSISTANT_LLM_PROVIDER` | `llm.provider` (`gemini` / `anthropic` / `openai`) |
| `AG2ASSISTANT_MODEL` | `llm.model` |
| `AG2ASSISTANT_API_KEY_ENV` | `llm.api_key_env` |
| `AG2ASSISTANT_AGGREGATE_MODEL` | `llm.aggregate_model` |
| `AG2ASSISTANT_COMPACT_MODEL` | `llm.compact_model` |
| `AG2ASSISTANT_LLM_TIMEOUT` | `llm.call_timeout_s` |
| `AG2ASSISTANT_LLM_RETRIES` | `llm.call_retries` |
| `AG2ASSISTANT_LOCATION` | `agent.location` |
| `AG2ASSISTANT_REPLY_TIMEOUT` | `gateway.reply_timeout_s` |
| `AG2ASSISTANT_CHAT_TITLES` | `gateway.chat_titles` (`0` turns off the LLM call that names a chat) |
| `AG2ASSISTANT_TURN_SUMMARIES` | `gateway.turn_summaries` (default `false`; see [Turn summaries](#turn-summaries)) |
| `AG2ASSISTANT_CHAT_CACHE_SIZE` | `gateway.chat_cache_size` (default `16`): idle chats kept in memory; others reload from disk when opened, and task runs are always freed when they finish |
| `AG2ASSISTANT_STORE_ATTACHMENTS_ONCE` | `gateway.store_attachments_once` (default `false`; `1` to enable): see [Storing attachments once](#storing-attachments-once) |
| `AG2ASSISTANT_ACTIVITY_FILE` | a path the [activity](#activity) snapshot is mirrored to (unset: no file) |
| `AG2ASSISTANT_SANDBOX` | `tools.sandbox` (`local` / `docker` / `jailed`; see [deployment](deployment.md#jailed-sandbox)) |
| `AG2ASSISTANT_DISABLE_NATIVE_TOOLS` | `tools.disable_native` (default `false`; `true` removes the tools that only work in the native app from chat, task and ACP turns: `ask_user`, `answer_question`, `list_open_questions`, `describe_settings`, `describe_integrations`, `list_coding_agents`, `install_skill`, `remove_skill`, `search_skills`, `list_folders`) |
| `AG2ASSISTANT_WEB_FETCH_ALLOW_PRIVATE` | `tools.web_fetch_allow_private` (default `false`; `true` lets `web_fetch` and `fetch_page` reach loopback, private and link-local hosts, such as a dev server on `localhost`) |
| `AG2ASSISTANT_DOCKER_IMAGE` / `AG2ASSISTANT_DOCKER_NETWORK` | Docker sandbox |
| `AG2ASSISTANT_AGGREGATE_EVERY_N` | `memory.aggregate_every_n_turns` |
| `AG2ASSISTANT_COMPACT_TIMEOUT` | `memory.compact_timeout_s` (seconds per compaction model call, default `180`) |
| `AG2ASSISTANT_TRIM_IDLE_SECONDS` | `memory.stub_tool_results_after_idle_s` (default `0` = off; see [Trimming old tool results](#trimming-old-tool-results)) |
| `AG2ASSISTANT_TRIM_KEEP_CHARS` | `memory.stub_keep_result_chars` (default `30000`) |
| `AG2ASSISTANT_TRIM_MIN_CHARS` | `memory.stub_min_result_chars` (default `300`) |
| `AG2ASSISTANT_TRIM_EXCLUDE_TOOLS` | `memory.stub_exclude_tools` (comma-separated tool names never trimmed) |

### Uploading attachments once

A chat's attachments are part of its history, so by default every model call carries all of
them again, base64-encoded. A chat with many images or videos can outgrow the request limit
of the provider or of a proxy in front of it.

A Gemini model configuration can upload its attachments once instead, so that later calls
carry only a reference. Set `files_url` in that configuration's Advanced options:

```json
{ "files_url": "https://llm-proxy.example/v1" }
```

The value is the base URL of an OpenAI-style files API; files go to its `/files` route with
the configuration's own API key. The ids it returns must be accepted as file URIs by the
Gemini endpoint in use, as with LiteLLM managed files on a proxy that resolves them.

- The setting applies to that configuration only. Without a key of its own, the configuration
  sends attachments inline: the shared Gemini key never goes to a files endpoint unless the
  configuration references it.
- An uploaded file is reused by every model that shares the endpoint and key, so the endpoint
  must accept an id with any of them.
- Ids are remembered in `uploads.db` in the data folder and replaced before 48 hours, or
  when the model reports a file as missing or not permitted. The stored chat keeps the
  original files.
- An attachment that cannot be uploaded is replaced by a short note for that call only.
- Images and PDFs returned by tools (such as `read_file`) are still sent inline.

### Storing attachments once

A chat's attachments are saved inside its event log, which is rewritten and reread on every
turn, so a chat with several videos gets slow. With `AG2ASSISTANT_STORE_ATTACHMENTS_ONCE=1`,
attachments of 64 KB or more are saved once beside the log, in the same database.

- Only attachments added while the setting is on are stored this way. Earlier ones stay in the
  log, so an existing chat keeps its size and its present speed; new chats get the full benefit.
- With the setting off again, new attachments go back into the log. Stored ones stay stored and
  still work.
- Versions without stored-attachment support cannot read a chat that has any.
- Deleting a chat deletes its attachments. They are part of `chats.db` for backups.

### Trimming old tool results

Model providers cache a prompt's prefix, so editing old history while the cache is warm
makes the next call dearer. With `AG2ASSISTANT_TRIM_IDLE_SECONDS` set, a chat that has
been idle longer than that gets its old tool results replaced, in what is sent to the
model only, by `[tool result omitted to save tokens: <tool>, <N> chars. Call the tool
again if you need it]`. The newest `AG2ASSISTANT_TRIM_KEEP_CHARS` of results stay whole.
Results already trimmed stay trimmed, nothing is trimmed mid-run, tool-call arguments are
never touched, and the stored chat is unchanged. Off by default.

### Activity

A host that stops an idle install (a cloud pod that sleeps) needs to know when it is
safe to. `GET /api/activity` answers with the open *holds*, install-wide:

```json
{"ts": "2026-11-07T10:00:05Z", "idle_since": null,
 "holds": [{"kind": "work", "count": 1, "detail": "turn"},
           {"kind": "scheduled", "count": 2, "next": "2026-11-08T09:00:00Z"},
           {"kind": "human", "until": "2026-11-07T10:05:00Z"}]}
```

- `work` is anything running now, tallied by `detail`: a chat turn (`turn`, from any
  surface, from the moment it is accepted), a task run (`run`, including its wait in the
  queue, summary and delivery), post-turn work (`background`: chat title, turn summary,
  memory update, feedback learning), a voice call (`voice`), a channel message until its
  reply is delivered (`channel`), a web chat run until the client took its last event
  (`agui`), an ACP request until its answer is delivered (`acp_prompt`, with the agent's
  turn inside it as `acp_turn`) or queued ACP outcomes being delivered (`acp_outbox`),
  and the process booting (`startup`) or a profile booting (`boot`). `idle_since` is
  when the last `work` hold closed, and null while one is open.
- `scheduled` counts unpaused tasks with a future slot; `next` is the earliest. A slot
  that passes while the process is down is skipped, not caught up, so a host must be
  back before it. If any profile's schedule cannot be read (a failed read being
  retried, or a profile that did not boot), the hold carries neither `count` nor
  `next`, so the install never looks free of scheduled work on a guess.
- `human` is a turn parked on a question or permission prompt; `until` is when that
  prompt lapses.

With `AG2ASSISTANT_ACTIVITY_FILE=/path/activity.json` the same snapshot is written there
(atomically, tmp + rename) on every change of the holds; only the write that reports
the last `work` hold closing waits 2.5 s, so back-to-back turns do not flap. A new
process writes its state at once, holding `work/startup` until every profile is up, so a
crashed predecessor's file never outlives it. A write that fails removes the file (no
file means unknown, never idle) and is retried with backoff. The file is also rewritten
every 30 s, so `ts` is a heartbeat: a reader treats a `ts` older than a few minutes, like
a missing file, as "unknown, do not stop". An ordinary shutdown writes the settled state
at once, keeping the `scheduled` hold (the tasks stay armed on disk); archiving a profile
removes its tasks from the tally.

The file is a hint for a host that cannot poll; a host that can must confirm with
`GET /api/activity` before stopping the process. Both describe the gateway process;
`ag2-assistant acp-serve` is a separate per-client stdio process and is not included.

### Turn summaries

Off by default. With `gateway.turn_summaries: true` (or `AG2ASSISTANT_TURN_SUMMARIES=1`),
each successful chat turn is followed by one call to the cheap model
(`llm.aggregate_model`), in the background, after the reply. It emits a
`TurnSummarized` event on the chat's stream: `turn_id` (the id `TurnStarted` carried),
`title` (at most 60 characters), `outcome` (asked for at most 120 characters, cut at
150) and `parent_turn_id`. The parent is the first turn of the earlier work this turn
continues, or `null`; the model picks it from the chat's last 5 summaries. A chat's summaries run one at a time, in turn
order. Failed, empty and cancelled turns and task-run chats get none, and a call that
fails or passes `gateway.turn_summary_timeout_s` (default 30) emits nothing. Stream
observers receive the event, and AG-UI carries it as a `CUSTOM` event named
`assistant.events.TurnSummarized`. With the setting off, nothing runs.

### Switching LLM providers

AG2 1.4 defaults to Gemini's `v1` API. AG2 Assistant keeps `v1beta` as its default
so existing preview models still work. To use the stable API for a Gemini Text
model, set `{"api_version": "v1"}` in that model's **Advanced (JSON)** options.
Image generation uses the selected model configuration's API version; Gemini
voice uses `v1beta` for its preview endpoints.

AG2 1.4 removes Anthropic's `temperature`, `top_p`, and `top_k` settings.
On upgrade, the CLI and gateway remove them from saved Global and Profile configs,
including any null values saved after the 1.3 migration. New Advanced options
containing them are rejected; Anthropic still offers the output-token limit.
Each file records its own completion; Profile configs are adopted when the profile
loads, and configs that cannot be read or rewritten are retried on the next start.

Set the provider; the model and the env var holding its key follow it unless you
name them too (`openai` → `gpt-5.6-luna` / `OPENAI_API_KEY`, `anthropic` →
`claude-sonnet-5` / `ANTHROPIC_API_KEY`, `ollama` → `llama3.2`, keyless). **Every
provider needs its extra installed first** (`pip install "ag2-assistant[gemini]"`,
`[openai]`, `[anthropic]`, `[ollama]`, or `[all]`; the Docker image carries them all),
otherwise the provider fails at first use with a missing-dependency error:

```yaml
llm: { provider: openai, model: gpt-4o, api_key_env: OPENAI_API_KEY }
```
```yaml
llm: { provider: anthropic, model: claude-sonnet-4-6, api_key_env: ANTHROPIC_API_KEY }
```

A local Ollama model needs no key — pull it first with `ollama pull <model>`:

```yaml
llm: { provider: ollama, model: qwen3.5:4b, provider_options: { ollama: { host: http://localhost:11434 } } }
```

Or quickly, without a file:

```bash
AG2ASSISTANT_LLM_PROVIDER=anthropic AG2ASSISTANT_MODEL=claude-sonnet-4-6 \
  AG2ASSISTANT_API_KEY_ENV=ANTHROPIC_API_KEY ag2-assistant chat
```

## Personalizing Your Agent

### System prompt

Customize your agent's personality by editing the system prompt in `~/.ag2assistant/config.yaml`:

```yaml
agent:
  system_prompt: You are Jarvis, a witty personal assistant. You speak concisely and always suggest actionable next steps.
```

### Agent name

```json
{
  "agent": {
    "name": "jarvis"
  }
}
```

## Skills — AG2 Assistant can extend itself

AG2 Assistant can search a public skills registry ([skills.sh](https://skills.sh)),
install skills, and use them — all on its own, mid-conversation. A skill is a
`SKILL.md` instruction package (optionally with scripts/resources).

**Bundled skills.** AG2 Assistant ships with a few first-party skills available from the
first run (no install needed): `web-research` (thorough multi-source research),
`pdf-tools` (read/extract/split/merge PDFs), and `email-drafting` (drafts in your
voice). It uses them automatically when relevant, or you can ask for one by name.

Just ask:

```
"Find a skill for working with PDFs, install it, and use it to summarise report.pdf."
"What skills do you have installed?"
```

The agent searches, installs to `~/.ag2assistant/skills`, and loads instructions only
when needed (progressive disclosure, so it stays token-cheap). Optional: set
`GITHUB_TOKEN` in `.env` for higher registry rate limits.

> Skills can ship runnable scripts. AG2 Assistant blocks obviously dangerous commands,
> and with `--sandbox docker` each skill script runs inside a one-shot container
> that can see **only that skill's own folder** — not your files. Without Docker,
> scripts run on the host (blocklist only), so install skills you trust.

## Memory — AG2 Assistant learns about you

AG2 Assistant passively builds a profile of how you like to work and remembers it across conversations and platforms. It tracks how you like things done, when you like them done, what you dislike, and how you write.

```bash
# Just talk — it learns passively
ag2-assistant agent "I prefer short bulleted answers and I dislike emojis at work"

# See what it's learned
ag2-assistant profile show

# Clear it
ag2-assistant profile clear

# One-off without memory
ag2-assistant agent "..." --no-memory
```

The profile is stored locally at `~/.ag2assistant/profile.db`. See [memory.md](memory.md) for the full design.

AG2 Assistant distils the profile every few turns (an LLM call each time) rather than after
every message, so long chats stay cheap. Single-shot `ag2-assistant agent` runs always
distil their one turn. Tune the cadence with `AG2ASSISTANT_AGGREGATE_EVERY_N` (default 4).
In a chat the update runs in the background after the reply, one at a time per profile,
and `memory.aggregate_timeout_s` (default 120) limits each one. It reads only what is new
since that chat's last update, with each tool result cut to
`memory.aggregate_tool_result_chars` (default 1,000). ACP listeners still update inside the
turn and read the whole chat.

Every profile also reads and writes one shared "who the user is" document. A profile's
`memory.shared` limits that: `read_write` (default), `read` (its `remember` tool saves to
this profile only) or `off` (saves to this profile only, and the shared document is not in
its prompt). Set it in the profile's `config.yaml` or with
`POST /api/p/{pid}/settings/shared-memory` and `{"shared_memory": "read"}`; it applies from
the next turn.

## Permissions — control what AG2 Assistant can access

The first time AG2 Assistant wants to read a folder (or run a shell/code command), it asks
you: **Allow once / Always allow / Deny** — as buttons in chat, or a styled page
on the desktop. "Always allow" is remembered; denials apply for that turn only.

Manage grants from the CLI:

```bash
ag2-assistant permissions list                       # show allowed + blocked folders
ag2-assistant permissions allow ~/Documents          # pre-grant a folder
ag2-assistant permissions revoke ~/Documents         # undo a grant
ag2-assistant permissions block ~/private            # permanently deny (never asks)
ag2-assistant permissions unblock ~/private          # remove the block
```

Grants/blocks persist in `~/.ag2assistant/permissions.json`.

**Web fetch stays on the public internet.** The local `web_fetch` (and its `fetch_page`
fallback) resolves each URL's host, redirects included, and refuses it when any address is
loopback, private, link-local (including cloud metadata at `169.254.169.254`), shared,
unspecified or multicast. The request then connects to the address it checked. It does not
use `HTTP_PROXY`/`HTTPS_PROXY`. To fetch a page on your own machine or network, such as a
dev server on `localhost`, set `tools.web_fetch_allow_private: true` in `config.yaml` (or
`AG2ASSISTANT_WEB_FETCH_ALLOW_PRIVATE=true`). It is off by default; with it on, only
`http`/`https` URLs and the redirect limit still apply.

## Sandbox — where shell/code runs

AG2 Assistant can run shell commands and execute code. Two backends:

| Backend | Isolation | Prompting |
|---|---|---|
| `local` (default) | Runs on your host; a blocklist filters obvious damage | Asks approval (Allow once / Always / Deny) before each command |
| `docker` | Runs in a throwaway container with **no access to your files** | No prompt — the container is the boundary |

```bash
ag2-assistant agent "run my tests" --sandbox docker
ag2-assistant run --sandbox docker
# or set it once:
echo "AG2ASSISTANT_SANDBOX=docker" >> .env
```

The Docker backend starts a container per session (default image
`python:3.12-slim`), runs every shell/code call inside it, and removes it on exit —
nothing the model runs can touch your filesystem. Tune it via `.env`:

```env
AG2ASSISTANT_SANDBOX=docker
AG2ASSISTANT_DOCKER_IMAGE=python:3.12-slim
AG2ASSISTANT_DOCKER_NETWORK=bridge   # "none" for the strictest (offline) isolation
```

If `--sandbox docker` is requested but Docker isn't running, AG2 Assistant falls back to
the local backend (with approval prompts) and warns. `read_file` always stays
permission-gated regardless of backend, since it reads your **host** files.

## Local files — reading, updating and writing

The text tools follow Pi's line-based reads and block replacements, with smaller
read caps and an additional warning before overwriting a file.

`read_file(path)` returns complete lines, capped at **500 lines or 10 KiB
(10,240 UTF-8 bytes)**, whichever comes first. `offset` is the first line to read,
starting at `1`; `limit` requests a number of lines and cannot bypass either cap.
For example, `read_file(path="notes.md", offset=501, limit=100)` reads up to 100
lines starting at line 501. Relative paths resolve inside the assistant's workspace.

The response footer reports the file's size, returned lines/bytes/characters,
remaining lines, and the next call needed to continue. The assistant can follow
that offset to read the information it needs. The footer never modifies the source.
The tool counts the file in bounded blocks. A single line larger than 10 KiB
produces a diagnostic directing the assistant to read a bounded portion with the
shell. PDFs and images remain visual inputs and do not accept pagination arguments.

`update_file(path, edits=[{"oldText": "old block", "newText": "new block"}])`
matches all blocks against the original file. Every match must be unique, and
matches must not overlap. A failed match, ambiguous match, overlap or no-op leaves
the file untouched. Matching normalizes line endings and tolerates trailing
whitespace, Unicode quotes, dashes, spaces and compatibility characters. Untouched
lines retain their text; the file's BOM and original LF/CRLF style are preserved.
Successful updates return a numbered diff, with a unified patch and first changed
line in result metadata.

`write_file(path, content)` creates parent folders and writes UTF-8 text. If the
file exists, it returns a warning **without writing**. A deliberate second call
with `overwrite=true` replaces the whole file; use `update_file` for block edits.
Each read, update and write checks folder permission, including continuation calls
and explicitly requested overwrites.

## Google (Gmail / Calendar / Drive)

AG2 Assistant can read and search your Gmail, manage your Calendar events, and read your Drive.
**Writes are gated** — sending an email or creating an event always shows a HITL
approval card first and is denied if there's no one to ask.

This is **bring-your-own** and **local-only**: you create your *own* Google Cloud
OAuth client, and both it and the resulting token live under `~/.ag2assistant/`
(owner-only, `0600`) and are sent only to Google — never to AG2 or anywhere else.
It's entirely optional; the tools appear only after you sign in.

### One-time setup

```bash
pip install "ag2-assistant[google]"
```

1. In [Google Cloud Console](https://console.cloud.google.com): create a project
   and **enable** the Gmail API, Google Calendar API, and Google Drive API
   (APIs & Services → Library).
2. Configure the **OAuth consent screen** (called *Google Auth Platform →
   Branding/Audience* in newer consoles). Set the **App name** to whatever you
   like, then pick the user type:
   - **Workspace account** (e.g. `you@yourcompany.com`): choose **Internal** —
     no verification, no warning screens, tokens don't expire early.
     *Recommended whenever available.*
   - **Personal @gmail.com**: choose **External** and add yourself as a
     **Test user**. Google's limits for Testing apps on these scopes apply:
     an *"unverified app"* warning at sign-in (click **Advanced → Continue**)
     and **refresh tokens that expire every 7 days**, so you'll re-consent weekly.
3. **Credentials → Create OAuth client ID → Desktop app**, and click
   **Download JSON** on the confirmation dialog — newer consoles offer the
   download **only at creation time** (an existing client's secret can't be
   viewed again; you'd have to add a new secret and assemble the JSON by hand).
4. Sign in — easiest from the web app: **Settings → Google → Manage**, paste the
   JSON file's contents, **Save credentials**, then **Connect** and approve in
   the popup. Or via the CLI (save the file to
   `~/.ag2assistant/google_credentials.json` first):

```bash
ag2-assistant google login      # → "Signed in to Google as you@gmail.com."
ag2-assistant google login --no-browser   # print the consent URL instead of opening it
ag2-assistant google status     # show configured / signed-in state
ag2-assistant google logout     # remove the stored token
```

The token is cached at `~/.ag2assistant/google_token.json` (owner-only) and refreshed
automatically. Connecting or disconnecting takes effect on the agent's next turn —
no restart needed.

**From the web UI instead.** The gateway's web client has a **Google** button:
it shows the connection status, lets you **upload the OAuth client JSON** (so you
can skip the filesystem step), and a **"Open Google consent →"** button that opens
Google's page and finishes sign-in automatically. The consent redirect returns to
the gateway's `/api/google/callback`.

> The redirect completes on the **machine running the gateway** (it returns to
> `localhost:<port>`). Open the consent link there. To finish sign-in from another
> device (e.g. a phone via a chat channel), expose the gateway at a public URL and
> set `AG2ASSISTANT_PUBLIC_URL=https://your-host` so the redirect is reachable.

### What the agent can do

Once signed in, these tools appear automatically:

| Tool | Action | Gated? |
|---|---|---|
| `gmail_search` / `gmail_read` | search + read mail | no |
| `gmail_create_draft` | save a draft (never sends) | no |
| `gmail_send` | send an email | **yes — approval** |
| `calendar_list_events` | list events | no |
| `calendar_create_event` | create an event | **yes — approval** |
| `drive_search` / `drive_read` | find + read Drive files | no |

Just ask: *"summarise my unread emails from this week"*, *"what's on my calendar
tomorrow?"*, *"draft a reply to Alice's last email"*, *"find the Q3 budget doc and
summarise it"*. To actually send, the agent will ask you to approve first.

Scopes requested (least-privilege): `gmail.readonly` + `gmail.compose` (read mail,
create drafts, and send — but **not** delete or relabel existing mail),
`calendar.events` (read + create events, not calendar management), and `drive.readonly`.

## Chats

AG2 Assistant maintains conversation history per user per channel. When you message your agent on Telegram, it remembers your previous conversations on Telegram. Discord conversations are separate chats.

Chats are persisted locally in `~/.ag2assistant/chats.db`.

## Tasks — standing jobs on a schedule

A **prompt task** has a name, a prompt, an optional per-task model, and a schedule
— **manual** (on demand only), **once** (a single future run), or **cron**
(recurring), with UI presets for hourly/daily/weekly/weekdays plus a raw cron
field for anything else. Create one from the **Tasks** tab in the web app, or
ask the agent to do it from any chat or channel (see below).

Every **run** of a prompt task is a real chat, on its own stream
(`task-run:{run_id}`): open it to watch the agent work live, send a message
mid-run to steer it, hit **Stop** to end it early (keeping whatever it already
produced), or keep chatting in it after it finishes.

**Recall earlier runs** decides what each run knows about the ones before it:
*No recall* (the default — right for a task about the present, like today's
weather), *Last N runs*, or *All previous runs*. Reach for it when a run needs
to know what earlier ones did — to avoid covering the same ground (a daily
lesson on a new topic each time), or to carry work forward (a running tally, a
draft in progress). A looking-back run is handed each earlier run's one-line
outcome and can open any of them in full; a run that failed is listed too, since
it may have got work done before it stopped. What the run *does* with them is
for the task's own instructions to say.

The task page is inline-editable — change the name, prompt, model, schedule, or
what it looks back at, and save, no separate settings screen — with every run listed underneath it,
each showing a status and a one-line summary. **Run now** starts a run
immediately without touching the schedule; **Pause** stops a `once`/`cron` task
from firing again (a paused task never auto-resumes); **Delete** removes the
task, its runs, and their chats — irreversible.

If a run needs your input — a clarifying question or a permission approval —
it appears inline in that run's own chat if you're already watching it, or in
the **Needs your input** strip anywhere else in the web app. Tasks created
from Telegram, Slack, or Discord report their outcome back to the chat they
came from when the run finishes.

Just ask, from the web UI or any connected channel: *"Set up a daily task that
sends me a morning news digest at 8am"*, or *"Run my news digest task now"* —
the agent manages tasks with the same six operations (list, get, create,
update, run now, delete) the UI uses. (This is a gateway/channel capability;
the single-shot `ag2-assistant agent` CLI command doesn't carry task tools.)

### Price watches

1. Save a MarketBoard card in **Files**. The quotes source must retain the full
   MarketBoard result fields (`title`, `source`, `quotes`, `currency`, `status`,
   `asOf`). The saved file must have no hard links. The path from the install
   root through the Profile and workspace to the file must not contain symlinks.
2. In **Tasks → New task**, choose **Price watch**. Select the saved card, its
   quotes source and a ticker. Use exact ticker symbols in the source, not
   company names. Use uppercase tickers unless the saved quotes confirm the
   exact spelling. A partial set of saved quotes doesn't hide uppercase tickers.
   Enter the exact three-letter quote currency and a threshold condition, such
   as `NVDA < 150 USD`. Fractional and exponential notation are supported. Both
   the editor and the Gateway reject thresholds that would silently round to a
   different number.
3. Click **Save**. Leave the name blank to use the rule as the name.
4. Click **Check now** to fetch a fresh price. **History** shows the result and
   time of each check. The first valid price sets the baseline, even if the
   condition already holds. A failed check leaves the last valid price intact.

Checks are manual. They don't call a model, open a Chat or send alerts. Recreate
the watch to change the rule or after moving, editing or replacing the saved file.
Deleting the watch leaves the file intact.

## How It Works

1. You send a message on any connected platform (or CLI)
2. The channel adapter normalizes it to a common format
3. The gateway routes it to your chat
4. The AG2 agent processes it with your conversation history
5. The response is sent back through the same channel

Your agent runs locally on your machine. Your messages and data stay on your device. API keys are used only to call the LLM provider.

Saved Cards can be arranged outside conversations in [Screens](screens.md).
