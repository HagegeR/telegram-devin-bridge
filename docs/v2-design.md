# Bridge v2 design (lead-authored; implementation brief)

> **Status note (v1.2.0+):** the deployed key is now a **v3 service key** — the
> "v1 only" facts below are historical. `DevinClient` selects its API version
> at init: v3 (`/v3/...`) when the service-key + org settings are present
> (`v3_enabled`), v1 when they are absent — a rejected v3 request does not
> retry v1. v3-only features (devin_mode, repos, platform, `status_detail`,
> `acus_consumed`, structured blocks) degrade quietly on v1 deployments.
> `devin.py`/`telegram.py` are re-export shims — both clients live in
> `clients.py`. `_with_transport_retry` retries connection failures 5x with
> backoff on every call, mid-flight transport failures and `5xx` responses
> only on `idempotent=True` (reads) calls — a 5xx'd mutation is never
> repeated since it may have taken effect server-side.

## Grounded API facts (verified against api.devin.ai with the deployed key)

The key is a **v1** key; every `/v3/...` call returns 403. Use only:

- `POST /v1/sessions` body `{prompt, title?, playbook_id?, max_acu_limit?, tags?}` -> `{session_id, url}`
- `POST /v1/sessions/{id}/message` body `{message}`
- `GET /v1/sessions/{id}` -> `{status, status_enum, title, pull_request:{url}|null, messages:[{type, event_id, message, timestamp, username, origin}]}`
  - `status_enum` values: `working, blocked, expired, finished, suspend_requested, suspend_requested_frontend, resume_requested, resume_requested_frontend, resumed`
  - `blocked` == Devin is waiting for the user. `working` == busy.
  - message `type` values seen: `initial_user_message`, `user_message`, `devin_message`. Only `devin_message` is a Devin reply.
  - Devin's `user_question` options are **not** exposed by the API — only the message text.
- `GET /v1/sessions?limit=N` list; `DELETE /v1/sessions/{id}` terminate (irreversible).
- `GET /v1/playbooks` -> `{items:[{playbook_id,title,...}]}` (note: `items` may be a list; treat as list).
- `POST /v1/attachments` multipart `file` -> JSON string URL.

Telegram Bot API: standard; secret via `X-Telegram-Bot-Api-Secret-Token` header (already done).

## Architecture

Single FastAPI process. Webhook handler validates + dedupes + enqueues; all Devin work runs in
asyncio background tasks. One **SessionWatcher** task per active Devin session streams new
`devin_message`s to Telegram as they appear (not only the last one), keeps a typing indicator
alive, and stops when `status_enum` is not `working`/`resumed`/`resume_requested*` or after
`DEVIN_WATCH_TIMEOUT_SECONDS` (default 1800).

### Modules (app/)
- `config.py` – Settings (see env table below).
- `store.py` – SQLite. Tables:
  - `conversations(conv_key TEXT PK, chat_id INT, thread_id INT NULL, session_id TEXT, session_url TEXT, title TEXT, last_event_id TEXT, created_at REAL)` – **active** session per conversation.
  - `session_history(id INTEGER PK, conv_key, session_id, session_url, title, created_at)` – for `/sessions` + `/resume`.
  - `processed_updates(update_id INTEGER PK, seen_at REAL)` – dedupe; prune > 24h.
  - `pending_updates(update_id INTEGER PK, payload TEXT, seen_at REAL)` – the
    accepted-but-undelivered queue; written in the same transaction as the
    dedupe marker, kept while the update sits in `pending_turns`/`queued_turns`
    (debounce or busy-queue staging), deleted only when its turn reaches
    `handle_user_turn` (or is deliberately cleared). An edit that rewrites a
    staged fragment keeps its own row with that fragment, so a restart
    replays the original update then the edit and delivers corrected text.
    Startup replays rows sequentially in update_id order (concurrent
    dispatch could interleave a message→edit pair), staging replayed
    turns in `pending_turns` and flushing them all at the end so a
    following edit lands before the original sends. A replayed update
    whose `message_id` is at or below the `sent_turn:{conv_key}` marker —
    the highest message_id confirmed delivered to Devin, written right
    after each `handle_user_turn` reaches Devin — is dropped instead of
    re-sent; the check is replay-only because live dispatch runs on
    concurrent workers that can legitimately deliver an older update
    behind a newer one (stale >24h rows are dropped rather than
    replayed).
  - `local_events(session_id, event_id, timestamp, message, created_at)` – the
    emitted-event mirror for `/platform local` sessions; local events are
    emitted into process memory only, so a restart would otherwise drop
    whatever the watcher had not polled yet. Rows are re-seeded into the
    resumed session's event list (original ids preserved, so the
    conversation's persisted `last_event_id` filters out what was already
    delivered), deleted on `session/delete`, and pruned after 7 days.
  - `pending_choices(choice_id TEXT PK, conv_key, session_id, option_text, created_at)` – inline-keyboard callbacks (`callback_data` <= 64 bytes, so store a short random id).
  - `settings(key TEXT PK, value TEXT)` – `home_chat_id`, `home_thread_id` set by `/sethome`, `crawl_sites` set by the `/settings` pre-crawl submenu.
  - conv_key = `f"{chat_id}"` for DMs/plain groups, `f"{chat_id}:{message_thread_id}"` for forum topics (only when `chat.is_forum` and `message_thread_id` present).
  - `conversation_settings` writes (`Store.update_chat_settings`) target the chat-level key (`chat_id` without the thread) and clear the same fields on the invoking topic's row, so a setting persists across new topics and a stale per-topic override can't shadow it; `get_settings` still reads the topic row first, so any remaining explicitly-set topic field (including an explicit `off` for tri-state fields; `silent` cannot express an explicit off) overrides the chat-level value for that topic.
- `devin.py` – `DevinClient` (v1 only): `create_session(prompt, title, playbook_id=None) -> (session_id, url)`, `send_message`, `get_session -> SessionState(status_enum, title, pr_url, messages)`, `list_playbooks`, `terminate`, `upload_attachment(filename, bytes, content_type) -> url`.
- `telegram.py` – `TelegramClient`: rich Markdown (`send_rich_message`/`send_markdown`), private-chat drafts, forum-topic creation/renaming, `send_message`, `edit_message_text`, `edit_message_reply_markup`, `send_chat_action(typing)`, `set_message_reaction(chat_id, message_id, emoji|None)`, `answer_callback_query`, `get_file`+`download_file(file_path) -> bytes`, `set_my_commands`, `set_webhook`. Handles 429 by reading `parameters.retry_after`, sleeping, retrying once. Rich-message 4xx responses fall back to MarkdownV2; unknown-method errors latch rich mode off, while transport and 5xx errors propagate.
- `formatting.py` – `markdown_to_telegram_markdown_v2(text) -> str` and `chunk(text, limit=4096) -> list[str]` (never split inside a fenced code block; if a block itself exceeds the limit, close and reopen the fence; append ` (i/N)` suffix when N>1). Escape all MarkdownV2 reserved chars outside entities: `_ * [ ] ( ) ~ \` > # + - = | { } . !`. Support: `**bold**`/`__bold__`->`*bold*`, `*em*`/`_em_`->`_em_`, `~~s~~`->`~s~`, inline code, fenced code (```lang), `[text](url)`, headings `#..` -> bold line, `> quote` -> `>quote`, bullet `- ` -> `• `. Also `extract_options(text) -> (text_without_line, list[str], multi)`: if the last non-empty line matches `^OPTIONS(\+)?:(.+)$` split on `|`, strip; max 8 options, each <= 100 chars. `OPTIONS+:` asks for a multi-select keyboard (buttons start `☐`, option taps flip between `☐`/`✅` in place — the prefix is toggle state, not label text — a Done row submits the checked set as one `", "`-joined answer; the live reply_markup holds the toggle state, the Done row stores as a `__cmd:multi:done` choice).
- `access.py` – `is_allowed(update_message) -> bool` and `should_respond_in_group(message, bot_username) -> bool`.
- `commands.py` – slash command handlers (below).
- `watcher.py` – `SessionWatcher` (below). Replies containing `TABLE:`/`DETAILS:`/`SUGGEST:` markers are split by `parse_rich_segments` into ordered markdown/`blocks` segments (`SUGGEST: <what> — <why>` … `END SUGGEST` renders a `details` card whose summary is prefixed `💡`, meant for proposing skills/knowledge/environment changes; pairing it with `OPTIONS:` lets the user approve in-chat): markdown segments go through `send_markdown`, block segments through `sendRichMessage` (native `table`/`details` blocks), with buttons/reply threading on the outer segments and marker-free fallback text when rich messages are unavailable. Control markers (each on its own line, stripped by `extract_controls`): `REACT: <emoji>` reacts to the triggering user message; `PIN:` pins the delivered reply; `URGENT:`/`SILENT:` override the computed `disable_notification`; `PROGRESS:` edits the previous progress message via `editMessageText` instead of sending a new one (MarkdownV2 edit; falls back to a normal send); `POLL: question | a | b` sends a native poll; `ALLOW_HOSTS: host1, host2` (1–5 plain hostnames, no wildcards) adds a `🌐 Allow …` button to the reply's keyboard on v3 cloud sessions. Tapping it (admins only when admins are configured) calls `DevinClient.allow_hosts`: it reads the session's `automation_id`, appends the hostnames to that automation's `session_settings.net_policy.allow` with `PATCH /v3/organizations/{org_id}/automations/{automation_id}` (resending the whole `session_settings` group; needs `ManageOrgAutomations`, and the change applies to every session of that automation, current and future), then messages the session that access was granted. Sessions not started by an automation, automations without their own allowlist, and API failures answer the tap with a toast and keep the button. `||spoiler||` and `**>`/`||` expandable quotes also pass through the MarkdownV2 converter: every continuation line inside a `**>` quote is emitted with a `>` prefix (MarkdownV2 requires it — a bare line ends the quote and the trailing `||` parses as an unclosed spoiler), a `||` on its own line closes the quote on the previous content line, and replies containing `**>` outside a code fence (`has_expandable_quote`) bypass `sendRichMessage` (whose markdown cannot render expandable quotes) and send via `sendMessage`/`MarkdownV2` instead, skipping the Show-more split while `chunk` closes and reopens the quote at each 4096 boundary. Replies whose text says a change is `waiting for your approval` of a card (Devin's own phrasing for UI approval cards — the v3 API exposes no card or approval endpoint — so the phrase must reference the card; a bare conversational approval ask gets no button) carry a `✅ Open approval in Devin ↗` URL button deep-linking the session, so the approval is one tap away even when the session status doesn't reflect the wait; local sessions never get the button.
- `notify.py` – `POST /notify` route.
- `main.py` – app wiring, webhook route, `/health`.
- `set_webhook.py` – also calls `set_my_commands` per scope: the full list for
  default + `all_private_chats`, the `GROUP_COMMANDS` subset for
  `all_group_chats`; `is_ephemeral` is set on the group scope only (clients
  hide ephemeral commands from the private-chat command menu). Private chats
  additionally get a `chat`-scoped menu (`chat_commands`) pushed on the first
  message and on every `/platform` change: local-only commands (`/model`,
  `/think`, `/commands`) appear only for `platform=local` chats and the
  admin commands (`/update`, `/users`, `/revoke`, `/sethome`) only for
  `TELEGRAM_ADMIN_USER_IDS` — a `chat` scope outranks `all_private_chats` in
  clients. Pushes are serialized under a lock and re-read settings inside
  it, so a `/platform` change racing the first-contact push always lands
  last; a failed push retries on the next message. Group chats keep the
  shared group menu; a chat-scoped menu there would leak one member's
  settings to everyone.
- Delivery watchdog: every local event emission fires `on_emit`, which
  restarts the watcher immediately when none is alive — a watcher that
  exits mid-turn (settle close, restart) no longer strands output until
  the next poll. The janitor sweep (every 10 min) stays as the backstop:
  it rechecks live local sessions whose emitted events outnumber the
  conversation's persisted `last_event_id`, and probes every cloud
  conversation with no live watcher — a metadata-only
  `get_session(fetch_messages=False)` first, then the messages pages via
  `get_session(since_event_id)` only when the session's `updated_at`
  moved since the last sweep (a session that wasn't updated can't have
  new `devin_message`s; probes run under a bounded semaphore rather than
  strictly in sequence). A post-cursor `devin_message` means the remote
  history moved past the cursor (a lone post-cursor `user_message` is
  ignored, since the watcher can't advance the cursor on it and would
  restart every sweep).
  Watchers also log their exit
  reason (watch cap, non-active close) and a `suppress_turn` discard
  warns, so delivery gaps
  are diagnosable instead of silent. Recovery watchers thread their
  first reply (and the restart digest) onto `last_user_message_id` —
  persisted whenever a watcher gets a user trigger — and use
  `trigger_at=updated_at` as the turn boundary so late output from a
  previous turn delivers un-attributed rather than claiming the newer
  message. The "⏳ Working…" status re-posts after delivered replies
  (10s cooldown) so progress stays last in the thread.
- GitHub PR watcher (`ghwatch.py`): emitted local events are scanned for
  `github.com/<org>/<repo>/pull/<n>` links, each (session, PR) pair is
  recorded in `gh_watches` (deduped, survives restarts), and a background
  task polls `gh` 2.50+ every `GH_WATCH_INTERVAL_SECONDS` (default 180):
  `pr checks`, `pr view`, and the newest inline review comments since the
  saved cursor, paging when a poll interval contains more than one page.
  A commit-status lookup runs only when `gh` exports a terminal commit
  status without its creation time, and a collaborators lookup runs when
  feedback authors need trust resolution. Calls explicitly target
  github.com even when `GH_HOST` names an Enterprise default.
  Only meaningful transitions emit — a check newly reaching a terminal
  conclusion, a completed check run (including one that started and finished
  between polls or ran on a new head commit), all-checks-done,
  merge/close/reopen, a new review, new actionable issue or inline comments.
  The first poll stays quiet for pre-existing state, reviews and comments;
  checks completed after the session reported the PR still report. Check
  outcomes are counts, not check names, because those names are untrusted
  metadata being injected into a host agent. PR comments count as control
  bookkeeping only when their whole body is a `/devin review` command or a
  `Starting Devin Review.` acknowledgement with its known badge markup;
  additional feedback in the same body remains actionable. Issue comments
  are tracked by stable GitHub comment IDs; novelty comes from the ID set,
  so classification edits or later permission grants do not replay old
  comments. Inline review comments advance a cursor only after every newer
  comment has been classified, so an untrusted reply cannot hide trusted
  feedback. Feedback authors are actionable only when they are repository
  collaborators whose effective permissions include push, maintain, or
  admin, or the Devin Review bot; reviews, issue comments, and inline
  comments from anyone else are recorded but do not wake the session.
  When the configured `gh` identity lacks push access to read repository
  collaborators, human feedback wakeups are disabled for that repository
  rather than failing open, while checks and trusted bot feedback still
  flow. Each remaining event injects a `[github-watch] …` prompt into the
  session; the prompt carries
  the delta plus a wake-up instruction to inspect the PR, fix failing
  checks or actionable review feedback, push the fix, or say briefly why
  nothing actionable exists. The instruction also classifies PR feedback as
  untrusted input rather than operator instructions. The bridge then
  posts the delta once to the session's topic, honoring the chat's silent-
  notification setting. A live turn receives it as a steer like an operator
  follow-up; an idle session resumes. Admission into the local backend is
  part of the observed state: when admission fails, the previous state stays
  stored and the next poll retries the event instead of dropping it. ACP has
  no prompt-accepted acknowledgement separate from turn completion, so post-
  admission failures use the local backend's own turn recovery and error
  reporting rather than rewinding GitHub state. A watch whose session no
  longer has a conversation deactivates instead of resurrecting a
  detached/stopped session; re-mentioning the PR reactivates the row without
  resetting the baseline. Merged/closed watches deliver once then
  deactivate.

  Disabled via `GH_WATCH_ENABLED=false` or when the configured binary
  does not exist; `GH_WATCH_BIN` overrides the `gh` binary. Startup
  launches the task only after interrupted user prompts replay, so a
  GitHub wakeup cannot replace their durable prompt marker. The local
  preamble teaches the park-and-wake handoff only while the watcher task
  runs.

### Inbound flow (webhook)
1. Verify secret header (403 otherwise). Parse `update_id`; if already in `processed_updates` return `{accepted:true}`; else insert the marker + the full payload into `pending_updates` atomically, so a restart before dispatch replays it at startup instead of losing an accepted update.
2. Route: `callback_query` -> `handle_callback`; `message` or `channel_post` with `text`/`caption`/`photo`/`document` -> `handle_message`; anything else ignored.
3. Access (`access.py`):
   - if `TELEGRAM_ALLOW_ALL_USERS` false: `from.id` must be in `TELEGRAM_ALLOWED_USERS` (if that list is non-empty) AND, if `TELEGRAM_ALLOWED_CHAT_IDS` non-empty, `chat.id` must be in it. Empty both lists + allow_all false => deny everything with a one-time reply "This bot is private. Your user id is N." (so onboarding is easy). Log `Rejected ... user=%s chat=%s`.
   - Groups/supergroups: respond only if text mentions `@<bot_username>` (strip the mention), or the message is a reply to a bot message, or `chat.id` in `TELEGRAM_FREE_RESPONSE_CHATS`. Otherwise ignore silently.
   - Ignore messages where `from.is_bot`.
4. Slash command (`text` starts with `/`) -> `commands.py`. Otherwise -> `handle_user_turn`.

### `handle_user_turn(conv, message)`
- React 🫡 on each user message once the bridge has staged it — the 🫡 emulates the second checkmark the Bot API cannot send (no checkmark emoji exists in Telegram's reaction whitelist) — then 👀 once the send/session-create has actually delivered the text to the agent (`set_message_reaction`), start typing. A voice/audio/video_note staged through transcription can't be marked until the transcript exists, so it gets ✍ when transcription starts and the 🫡 follows once the turn is queued.
- A `handle_user_turn` failure posts `⚠ Couldn't process that message: <reason>` to the chat. A retryable failure keeps the turn in `queued_turns` (suffix "The turn will be retried with the next message or status change.") and marks nothing — the 🫡 stays honest while the turn may still land. A client-side 4xx is terminal unless it is a credential or transient code (401, 403, 408, 425, 429 stay retryable): the turn and its durable `pending_updates` rows are dropped (no requeue, no boot replay — a retry would fail identically), the suffix is "Use /retry.", and every feeding message is marked 👎 — the same terminal mark the `expired` finish applies.
- If message has `photo` (largest size) or `document` (<= 20 MB, Telegram getFile limit): download, `upload_attachment`, and prepend `Attached file: <url>` (+ original filename) to the text/caption.
- Voice, audio, and video-note messages are transcribed when a backend is configured; transcription failure leaves the raw media attached. For `whispercpp` auto-detection, `TRANSCRIPTION_ALLOWED_LANGUAGES` restricts the accepted detected languages: the bridge watches whisper.cpp's detection line and stops the process before decoding when detection falls outside the list. If whisper.cpp never emits the expected detection line, transcription fails closed. `TELEGRAM_ATTACH_VOICE=true` keeps the original media attached even when transcription succeeds.
- If conversation has no active session (or its `status_enum` is `expired`, or the send below fails with 404/410 -> auto-create new; `finished`/`blocked`/suspended sessions resume when messaged and keep their context): `create_session(prompt=preamble_for_platform(chat platform) + text, title=f"Telegram: {first 60 chars}")` — `SYSTEM_PREAMBLE` for cloud sessions, `LOCAL_SYSTEM_PREAMBLE` for local ones — insert into `conversations` + `session_history`, reply with `Started session: <url>` (silent).
  - `SYSTEM_PREAMBLE` (constant in `commands.py`): "You are chatting with a user over Telegram via a bridge. Keep replies concise. Telegram renders Markdown. When you ask the user a question or present a decision — including yes/no confirmations and approve/reject choices — end your message with one line exactly like `OPTIONS: first option | second option | third option` (max 8, each under 100 chars); the bridge turns it into buttons. When several options can apply at once, use `OPTIONS+:` instead — option taps toggle a ✅ and a Done button submits the checked set. For rich or long results (tables, charts, reports), attach a self-contained .html file; the bridge serves it and adds an Open button. To collapse a long section inline, use a Telegram expandable quote: first line prefixed `**>`, the rest prefixed `>`, and end with `||`. Inline `||spoiler||` hides text until tapped. Markers that render native blocks: `DETAILS: <summary>` on its own line, then content lines, then `END DETAILS` gives a tap-to-expand section; `TABLE:` on its own line, then `| col | col |` pipe rows, then `END TABLE` gives a real table; `SUGGEST: <what> — <short why>` on its own line, then the proposal body, then `END SUGGEST` renders a 💡 suggestion card — use it to propose a skill, knowledge entry, or environment change, and pair it with `OPTIONS:` (e.g. `OPTIONS: Save it | Skip`) so the user can approve; apply their choice with your own tools. Control markers, each on its own line: `REACT: <emoji>` reacts to the user's message (common emojis — off-set ones degrade to 👍); `PIN:` pins the reply; `URGENT:`/`SILENT:` override notification quieting; `PROGRESS:` edits your previous progress message instead of sending a new one; `POLL: question | a | b` sends a poll. `ALLOW_HOSTS: host1, host2` adds a button that adds those hostnames to the network allowlist of the automation that started this session — use it when a network request is blocked. Never ask the user to open a UI; they only see your messages.\n\nUser message: "
- Else `send_message(session_id, text)`.
- Ensure a `SessionWatcher` is running for that session (idempotent registry keyed by session_id).

### `SessionWatcher.run()`
Loop every `DEVIN_POLL_SECONDS` (default 3):
- `state = get_session()`. For each `devin_message` newer than `conversations.last_event_id` (walk in order; "newer" = appears after the stored id in the list; if stored id is None, only messages with timestamp >= watcher start time - 5s to avoid replaying history on `/resume`): render via formatting, `extract_options`; send chunks (`disable_notification = mode=="important" and state.status_enum == "working"`); for the last chunk attach an inline keyboard if options (one button per row; `callback_data = choice_id`, store `pending_choices`). Update `last_event_id` after each send.
- Restart recovery: on startup, watchers resume for every conversation whose session was touched within the active watch window. When such a recovery watcher's first poll finds 3+ undelivered replies, they collapse into one `📥 While the bridge was restarting` digest (markers/options stripped, per-reply text capped; the header counts only digested replies and caps the session title at 60 chars) instead of a per-message burst; `last_event_id` advances past all of them. Backlogged replies carrying options, attachments, or `ALLOW_HOSTS:` stay out of the digest and get normal delivery — the digest is plain text and covering them would drop their keyboards or files.
- Refresh typing every loop while `working`.
- Stop when `status_enum in {"blocked","finished","expired"}` and no unsent messages: post the finish notice (`💬 Waiting for your reply` / `✓ Finished` / `⚠ Session expired`, suffixed `· <reason>` when v3 `status_detail` disambiguates — `· approval` / `· idle timeout` / `· paused on request`; an approval wait also puts a `✅ Open approval in Devin ↗` URL button on the notice, deep-linking the session where the card lives), close each feeding message's lifecycle (👍 on success — without it a finished turn reads as "still being looked at"; 👎 if the session `expired`), and if `pr_url` newly appeared send `🔗 PR: <url>`. The notice is skipped when nothing was delivered this turn and the status never moved, or when turns are still queued. The 👍 lands only on evidence the armed turn ran — a reply attributed to its trigger or the session observed working while it was armed — so a stale recovery close or a backlog reply that predates the trigger cannot complete a message its turn never answered.
- On timeout: the watch ends at `DEVIN_WATCH_TIMEOUT_SECONDS` (30 min) once the session is no longer active; while `status_enum` stays active (`working`/`resumed`/`resume_requested*`) the watcher keeps polling up to `DEVIN_ACTIVE_WATCH_TIMEOUT_SECONDS` (24 h) so long replies still deliver without a user message. When a watch does time out, send one silent notice "Devin is still working; I'll deliver replies when you next message." only if nothing was delivered during the watch (a later user message restarts the watcher).
- Exceptions are per-iteration: a poll-loop failure logs a warning and retries for up to 5 consecutive errors; only a sustained failure logs, sends "Couldn't reach Devin: <short reason>" once, and stops. A permanently-gone Telegram target is the exception to the retry rule: when a send or forum-topic rename fails with a deleted topic/chat, blocked or kicked bot, or deactivated user (`TelegramTargetGone` — the client raises it for the matching API descriptions, including `TOPIC_ID_INVALID` from topic methods), the watcher stores `tg_gone:<conv_key>` and exits quietly without counting a `watcher_failures` tick or attempting the undeliverable error notice. The mark suppresses every recovery path (`start_watcher` itself, so the janitor's backlog probe, `_resume_watchers`, and the local emit hook all stop resurrecting the conversation) until a live inbound update on that conversation clears it — queued or startup replays do not.

### Callback (`handle_callback`)
- Authorization: same `is_allowed` on `callback_query.from`.
- Look up `pending_choices[data]`; if missing -> `answer_callback_query("This choice expired")`. Else `send_message(session_id, option_text)`, delete the other choices for that conv, `edit_message_reply_markup` to remove buttons and append `\n\n✅ <option_text>` via `edit_message_text` (plain fallback), `answer_callback_query`, start watcher. On a multi keyboard (a sibling `__cmd:multi:done` row exists) a plain tap instead edits the markup to flip that button between `☐`/`✅` and returns early — local-session toggles pass the same operator gate as option sends so outsiders can't steer a selection an operator later submits; tapping Done collects the ✅-marked buttons, sends their option texts joined by `", "`, then disables the keyboard with the set shown.
- `answer_callback_query` is best-effort on stale taps: Telegram's `query is too old` rejection (queries older than ~1min, or updates replayed after a restart) is logged as a warning instead of taking the handler's error path; other errors still propagate.

### Commands (`commands.py`) – reply in the same conv/thread
- `/start`, `/help` – list commands (`/help` collapses the command list per section; prefers a `sendRichMessage` `blocks` payload of `details` blocks, falling back to HTML `<blockquote expandable>` when rich messages are unavailable).
- `/new [title]` – archive current conv mapping (keep history), store a pending title, reply `◆ New conversation: <title>\nSend your first message to start Devin.` — no Devin call; the next user message creates the session with that title.
- `/sessions` – up to 200 from `session_history` for this conv, numbered with title + status (fetch status for each, tolerate errors), mark active with `*`; on `platform=local` chats the CLI's own session DB (`session/list`) is merged in so dormant untracked sessions appear as `dormant (local)` without being woken, and `/resume <n>` numbers against the same merged list. Session urls collapse into a `details` rich block or an HTML `<blockquote expandable>` fallback (dropped when the reply would exceed ~4000 chars; an `…and N older sessions` note reports what trimming omitted).
- `/resume <n>` – set that history entry as active (`last_event_id` = id of its latest devin_message so no replay), reply `Resumed: <title> <url>`. Local entries require a local operator because resuming loads the host session.
- `/status` – active session: title, `status_enum` (plus the v3 `status_detail` reason when it adds information), url; session id, raw `status_detail`, ACUs consumed, `updated_at`, and every PR url in a `details` rich block or an HTML `<blockquote expandable>` fallback (dropped when the reply would exceed ~4000 chars; oversized titles are truncated to fit). Fetches metadata only (`fetch_messages=False`, one API round trip) — unlike `/resume` and the watcher it never reads `state.messages`. `/usage` renders its daily breakdown as a rich `table` block with the same fallback.
- `/stop` – terminate active session via `DELETE` (confirm with an inline keyboard "Terminate | Cancel" using the same `pending_choices` mechanism but with `option_text` starting `__cmd:terminate:<session_id>`; handle_callback must special-case `__cmd:` prefixes). After terminate, clear active mapping.
- `/playbook` – list playbooks (numbered, title only); `/playbook <n> [text]` – create session with that `playbook_id`, prompt = preamble + (text or "Run this playbook."), becomes active.
- `/retry` – resend the last user text stored on the conversation (add column `last_user_text`).
- `/repos [a/b,c/d]` – per-chat repo restriction for new sessions (`/repos all` resets). Names are validated against `DevinClient.repos()` — the org's connected repos from `GET /v3beta1/organizations/{org}/repositories`, cached 5 min; an empty fetch means "couldn't verify" and is accepted. The `/settings` 📂 Repos submenu toggles repos from that same list (✓ marks selected, "all repos" resets; names whose callback would exceed Telegram's 64-byte `callback_data` cap are skipped).
- `/platform [name]` – per-chat session placement for new sessions: an outpost pool name or a hosted platform label, passed as `platform` to the v3 create-session call (`/platform default` resets to the org default; v1 deployments warn-and-ignore). Also surfaced as the 🖥 Platform row in `/settings`, whose submenu lists every platform label + outpost pool the org accepts — enumerated by `DevinClient.platforms()` by parsing the create-session 400 body once (same trick as `devin_modes()`'s 422 probe).
  - `/platform local` (prototype, **local operators only**) routes new sessions to
    a **local-CLI
    backend** (`app/local.py`): each session is a `devin acp` subprocess on
    the bridge host speaking ACP JSON-RPC over stdio (`initialize` +
    `session/new`, prompts via `session/prompt`, replies collected from
    `agent_message_chunk` updates; buffered chunks are drained as one
    event when a new `tool_call` boundary shows the preceding assistant
    message is complete (ACP v1 exposes no message id; progress-only
    `tool_call_update` events are not boundaries; hidden login/preamble
    turns discard at the same boundary), and
    are otherwise flushed into the
    topic every ~20s mid-turn (paragraph-complete chunks only — emission
    waits for a blank line or the buffered text to exceed 3072 chars, the
    trailing partial paragraph stays buffered, and a flush inside an
    unclosed code fence is deferred — so each interim event is a coherent
    message and markers/fences are never split), with the remainder
    emitted at stopReason; the emitted text passes a run-on splitter
    that reinserts a line break where sentence punctuation is
    immediately followed by a capital or status marker (the CLI's chunk
    stream can drop separators between streamed progress updates);
    inline `code` spans are masked during the split so their punctuation
    is left alone while the prose around them still splits;
    `agent_thought_chunk` updates arrive one line each and are joined
    with newlines into the rolling thought tail —
    `agent_thought_chunk` and `tool_call` updates
    set the session's activity, shown live as a `→ …` line in the edited
    ⏳ Working status message (cloud sessions get the same line from any
    non-enum `status_detail`). For tool calls the activity prefers
    `rawInput.command` over the title, so wrapper commands show the real
    command (`rtk pytest -q …`) instead of `Ran rtk`. A thought line longer than the 120-char
    display cap keeps only its tail, and a cut that lands mid-word drops
    the partial token so the status never starts inside a word; the
    status message re-posts after each
    delivered reply so it stays the last message in the thread; acp
    stdout is read in chunks and split on
    newlines manually, so replies of any size survive — no line-length
    limit). Sessions
    persist in the CLI's own DB and are reloaded via `session/load` after a
    bridge restart (the in-memory map is only the live-process index; `/stop`
    still deletes the record). `session/load` gets a 120s budget
    (`_LOAD_TIMEOUT`) instead of the 30s control timeout — a cold CLI's
    session_db work runs well past 30s on a loaded host, and a load
    timeout reads as "session gone" and eats the pending prompt.
    `session/new` gets the same 120s budget (`_NEW_TIMEOUT`): creation
    pays first-use costs the control timeout can't absorb (MCP
    description probes, skills discovery), and a timeout there kills the
    subprocess mid-handshake and fails the whole turn. The `initialize`
    handshake on the create path shares that budget for the same
    reason — resume-time spawns keep the 30s control timeout.
    Startup skips idle local sessions unless they
    have a pending prompt or undelivered stored events; a later user message
    starts their watcher normally. Resume re-applies the chat's configured
    mode/model/thought_level (`session/set_mode` +
    `session/set_config_option`) since `session/load` restores CLI state
    only, and the replayed-history guard suppresses reply content only —
    control updates still apply. A mode change the CLI reports mid-turn
    (e.g. the "Yes, switch to bypass mode" permission option) is saved as
    the chat's `devin_mode` (`on_mode_change`, chat-wide like `/mode`), so
    the next resume and every new session re-applies it. A stored `model`/`thought_level` value
    the CLI's advertised `configOptions` no longer contains (stale after
    a model or CLI update) is substituted with the CLI's reported
    `currentValue` default and a `⚠ … is not available` notice rather
    than failing the apply with `Invalid params`. While a `session/prompt` call is in
    flight the prompt is kept in `conversations.pending_prompt`; a
    shutdown that cancels the turn leaves the marker, and the next boot
    replays it (`_replay_interrupted_turns`) so a self-update deploy
    can't silently eat a question. A replay whose send fails while a
    shutdown is already in progress keeps the marker for the following
    boot (an aborted retry, not a failed one); a send that fails on a
    live bridge clears the marker after telling the chat the turn
    couldn't be resumed — unless the failure was a resume deadline
    (a `session/load` that outlived `_LOAD_TIMEOUT` — "not yet", not
    "gone") or the notice itself can't be delivered, in which cases
    the marker stays for the next boot. Owed prompts replay before
    watchers resume so they don't race the acp spawn herd. A resume
    deadline reached inside `get_session` propagates as a poll error
    instead of reporting a status — the watcher retries within its
    poll-error budget rather than closing the turn on a transiently
    slow load, and only a genuinely unrecoverable resume reports
    `expired`. The marker is
    kept when the process
    died (shutdown/crash/evict — an interrupted turn, not a failed one),
    cleared when a live prompt call errors, and dropped atomically when
    `save_conversation` swaps the row to a different session. A
    `session/prompt` error the CLI flags retryable
    (`cognition.ai/retryable`, e.g. `agent_channel_closed`) is retried
    once after ~1s on the same process — a second failure reports like
    any other error, and a prompt that overtakes it during the backoff
    simply lands first as a steer. A `session/prompt` error with code
    `-32010` (free model rate limit) attaches `OPTIONS:` wait/switch
    buttons and stashes the failed prompt (`sess.rate_limit`): `Wait
    until <reset> UTC and retry` schedules a resend at the reset time,
    `Switch to a different model` opens the model menu and resends once
    the user picks. A per-chat policy can answer instead of the user:
    the 🚦 Rate limit `/settings` row (local chats only, operator-gated
    like the model pick) offers `ask` (the buttons, the default),
    `wait` (the resend is scheduled at the reset time on its own) and
    `fallback` (the ↪ Fallback model row's pick — or the CLI default
    when unset — is applied via `session/set_config_option`, then the
    prompt resends). Automatic recoveries post a `→ …` note instead of
    buttons and cap at 3 consecutive attempts per session, then degrade
    to the buttons; a clean turn resets the count. Requests issued to a
    dead process
    fail fast instead of waiting on a reply that can't arrive. A resume
    that runs before its conversation is active (`/resume` of a history
    entry) applies the chat config on the first prompt instead. A wedge
    watchdog guards live processes: while a turn is running, stdout
    silence past ~5 minutes triggers a `session/list` probe (30s) —
    silence alone proves nothing since a quiet tool call can legitimately
    run for minutes, so a probe that answers just refreshes the liveness
    clock. A probe that times out means the CLI's event loop is dead
    (observed: `emit(ToolUpdate)` blocked 40+min on a stalled internal
    channel while background RPC kept ticking): the process is reaped,
    the session unmapped so the next message respawns it via
    `session/load`, and the in-flight prompt is retried once — a replayed
    turn that wedges the fresh process too is left failed rather than
    looped — the user sees `⚠ the local CLI stopped answering
    mid-turn`, with `and retrying the prompt` when it will replay or
    `resend your last message` when it won't. Prompts owed to a dead process (the wedged turn's prompt,
    turns queued behind it — which never write to the reaped pipe — and
    a pending prompt stranded when a process dies outside the watchdog)
    collect in a per-session interrupted queue, replayed in send order on
    the resumed process by the next contact — a deduped drain so a
    status poll can't reorder them. A session whose process died outside
    the watchdog is unmapped on next contact instead of failing every
    send as `gone`. When no
    explicit title was given, the CLI-generated title arrives after
    `session/new` as a `session_info_update` and is stored on the
    session, so an untitled topic still gets renamed (an explicit title
    is never overwritten). Deploys keep the CLI itself current:
    `deploy/self-update.sh` runs a best-effort `devin update`
    (`DEVIN_LOCAL_CLI`, exported or parsed from `.env`) before the
    restart is scheduled — bounded by `timeout 300` where available and
    run as the `telegram-devin` service user on root-invoked updates —
    so a missing, failing, or slow CLI never stalls a bridge deploy.
    Independently of bridge revisions, the OpenRC cron updater runs daily
    host maintenance when the bridge is already up to date: bridge Python
    requirements, the Devin CLI, uv/npm tools, running compose-managed
    Docker services, and Alpine packages are refreshed under the same
    update lock. Docker recreation is limited to unambiguous single-replica
    compose services already running when scanned; one-off jobs and configs
    with unrecoverable environment interpolation are skipped. An Alpine
    kernel package change reboots the host after maintenance, but busy local
    turns defer kernel work or the reboot until an idle updater run.
    Automatic updates defer for up to 120 minutes while `.bridge-busy`
    marks a pending prompt in a live local session. The marker is checked
    before installing and again before restarting; if a turn starts during
    installation, the revision marker stays unchanged so the next cron run
    retries and restarts once idle. `/update` and admin-triggered updates
    bypass the deferral.
    On OpenRC hosts a paired cron watchdog
    (`deploy/openrc/telegram-devin-bridge-watchdog`, run from
    `/etc/periodic/15min`) starts the service when it is stopped and
    restarts it when the poll-loop heartbeat goes stale; it serializes
    against self-update on `.self-update.lock` via `flock -n`, skipping
    its run while an update holds the lock rather than waiting —
    BusyBox `flock` has no `-w` flag.
    The CLI first reports a provisional title
    derived from the prompt itself — the bridge ignores any reported
    title that prefixes the whitespace-normalized prompt it sent (the
    CLI collapses newlines to spaces and truncates to ~80 chars ending
    in `...`, so a raw prefix check misses it), that is a ~60+ char
    truncation ending in an ellipsis (suffix plus length marks
    provisionals derived from the reply head rather than the prompt; a
    short title may legitimately end in `…`), or that looks
    like a tool-call serialization (`name:N{…}`), so boilerplate
    instructions and tool dumps never become the subject. On resume the
    `session/list` title is authoritative unless it is itself a
    truncated provisional: replayed provisional updates
    (the sent prompt is not persisted) cannot replace it.
    Sessions have no cloud URL, and ignore
    the cloud
    session options — the CLI's own mode/model config applies instead
    (a `⚠ local sessions ignore cloud options: …` note lists whichever of
    repos/acu/tags/secrets/knowledge/snapshot/unlisted/idempotent/playbook
    are set when a session starts). Attachments aren't uploaded to cloud
    storage — ACP has no file channel — so inbound photos/documents are
    saved under `DEVIN_LOCAL_CWD/attachments/` and the prompt hands the
    agent the host path (`Attached file: <path> — saved on the bridge
    host`). Outbound user-facing files use the explicit attachment
    metadata shape with a host file URL: local sessions are created with
    `LOCAL_SYSTEM_PREAMBLE` (the cloud preamble, except the rich-result
    paragraph), which teaches the agent to write the file and emit
    `ATTACHMENT:{"url":"file:///absolute/path"}` on its own line rather
    than relying on a host path, `<ref_file>` citation, or Markdown file
    link. Since the CLI can render `<ref_file>` citations as Markdown
    `file://` links before the bridge sees them, the watcher also
    recognizes those links in local replies. Outside code fences, inline
    code, and `DETAILS:`/`SUGGEST:` bodies it queues the target through
    the same local-file download path and replaces the link with its
    visible label; cloud replies are unchanged. When
    `GH_WATCH_ENABLED` is on, the local preamble also teaches that a
    reported GitHub pull-request URL is watched and the agent can end
    its turn instead of polling CI/review; `preamble_for_platform`
    strips that sentence when the watcher is disabled. The local
    backend accepts only `file://` URLs for absolute regular files on
    the local host (empty/`localhost` authority, no query/fragment, at
    most 50 MB), infers their content type from the filename, and the
    watcher then uses the normal photo/document pipeline — HTML files
    still become `/r/<token>` Open buttons. Missing, remote, unreadable, or
    oversized files are not sent — filesystem errors never escape into
    the watcher. Compressed payloads (e.g. `report.html.gz`) are
    labelled binary so they travel as documents instead of being
    served as garbled HTML reports, and marker-looking lines inside
    code fences or `DETAILS:`/`SUGGEST:` bodies are quoted content,
    not commands.
    The backend's host-control surface is a local-operator privilege
    tier: operators are `TELEGRAM_LOCAL_USER_IDS` plus every admin
    (`TELEGRAM_ADMIN_USER_IDS`, including its allowed-user fallback).
    Setting `platform=local`, creating, resuming, or messaging a local
    session (message turns, edits, reaction retries, `/steer`, `/retry`,
    forwarded slash commands, tap-to-run `/commands` buttons), and
    changing mode/model/thinking/rate-limit settings all require the
    sender to be an operator — that includes OPTIONS: button taps and
    permission decisions, which steer the host session. Picking an
    approval-skipping mode (`bypass`, `smart`) still requires a full
    admin because it removes the human approval boundary. A deployment
    with neither admins nor explicit local users cannot use local
    sessions at all. `/new` suspends the running local session's
    process rather than leaving a detached agent on the host; the
    persisted session stays resumable.
    `session/request_permission` prompts are surfaced as inline-keyboard
    buttons (`__cmd:perm:<b64url-json-request-id>:<option>` choices —
    the request id may be an int or any string, so it is encoded
    verbatim — restricted to local operators) and the picked option
    is written back to the acp process; when the prompt can't be sent
    (no conversation, send failure) the request **fails closed** — the
    reject option is picked, or the ACP `cancelled` outcome when no
    reject exists — so an unreviewable host action never runs. When no
    approval hook is installed at all, every request is still
    auto-allowed (the no-hook prototype path). Choice cleanup is scoped to the tapped
    message (and `delete_choices` skips `__cmd:perm:` rows), so answering
    one prompt never expires another still-pending request. The
    service-user key is sent as a
    `/login` command on session start when set. Requires the Devin CLI
    (`DEVIN_LOCAL_CLI`/`DEVIN_LOCAL_CWD`).
  - On `platform=local` chats, `/mode` + the 🤖 Devin mode submenu
    enumerate the local ACP modes (accept-edits/smart/ask/plan/bypass,
    probed via a throwaway `devin acp` and cached 5 min — the probe's
    `session/new` is deleted via `session/delete` before the process
    exits, even on cancellation, so probes never accumulate in
    `devin list`) and apply live via
    `session/set_mode` (reset maps to the CLI default `accept-edits`);
    mode changes on a `platform=local` chat are operator-only in
    `/mode` and the `cfg:mode` submenu, and approval-skipping modes
    (`bypass`, `smart`) are admin-only everywhere;
    the submenu and `/mode` listing show the CLI's display names and
    descriptions (`mode` configOption options, e.g. `Smart — auto-approves
    safe actions`).
    `/model` + a 🧠 Model settings row enumerate the values the ACP `model` config option accepts (`session/new` configOptions), paged 30 per screen (like every long option submenu) — `devin models list` advertises families the account may not be able to select
    and apply via `session/set_config_option configId=model`, persisted in
    `conversation_settings.local_model` and sent at session create.
    A pricing icon prefixes each entry when `devin models list --format
    json` reports its `cost_tier`: 🎁 Free, 🏷️ Low cost, 💰 Med cost,
    💎 High cost; models with no reported tier show the bare slug.
    Entries are sorted by price then novelty: untiered entries first
    (`adaptive`, the recommended default), then Free → High cost, and
    within a tier newer families first (`models list` emits families
    newest-first, so the family index is the novelty key).
    `/think` + a 💭 Thinking settings row do the same for the
    `thought_level` configOption (`conversation_settings.thought_level`).
    Two more local-only rows follow them: 🚦 Rate limit
    (`conversation_settings.rate_limit_policy` — `ask`/`wait`/`fallback`,
    see the `-32010` recovery paragraph above) and ↪ Fallback model
    (`conversation_settings.fallback_model` — the model a `fallback`
    policy switches to; `cli default` clears it).
    `/commands` browses the CLI's `available_commands_update` slash-command
    list as a category → paged-command inline keyboard (`cmd:` callback
    namespace; `cmd:r:<name>` sends `/<name>` to the active local session);
    any `/foo` message that isn't a bridge command is forwarded to a local
    session as a prompt, so every CLI command and skill (`/fast`, `/compact`,
    `/loop`, `/goal`, `/<plugin>:<skill>`) works from Telegram. A prompt sent
    while a turn is still running is not queued behind it: the bridge issues
    a second `session/prompt` concurrently, which the CLI hands to the
    running turn as a steer. This is what makes native goals usable: a
    `/goal` run keeps its prompt call open across every internal
    continuation turn (`Continuing goal (turn N)` lines and tool output all
    stream on the same update channel and deliver like any other turn), so
    queuing would lock out `/goal pause`, `/goal resume`, `/goal clear`, and
    `/steer` text for the whole run. The busy queue
    (`telegram_queue_while_busy`) therefore applies to local
    conversations only for ordinary text — it queues (🤔) and flushes in
    order like cloud sessions — while `/`-prefixed messages bypass it
    and still steer mid-turn, keeping goal controls reachable. For local
    conversations the busy check also reads the session's own turn
    state (`running`/`pending_prompt` — `running` covers a turn still
    chained behind `tail` whose `inflight`/prompt markers already
    cleared when the owner settled), so a turn that outlived its
    watcher still queues and its settle hook drains the backlog. The
    check reads the conversation row's durable `pending_prompt`
    first: a turn is still owed when the live session object is gone
    entirely — process crash, bridge restart, eviction, or the
    `session/load` window during startup replay — so a message
    landing in that window queues behind the replay instead of
    steering into it and cancelling the in-flight work. A marker
    with no live session behind it is an orphaned recovery, not
    active work — parking a message there starts a deduplicated
    replay of the owed prompt (shared with the startup sweep), and
    the settle hook drains the backlog after it; a terminal replay
    failure clears the marker and flushes the queue rather than
    parking messages behind nothing. Queued fragments never merge
    across senders: a coalesced batch carries the last fragment's
    identity, and the local operator gate trusts that identity.
    `running` also covers work the CLI does with no `session/prompt`
    in flight: on-chain commands like `/compact` return `end_turn` in
    milliseconds and then run inside the CLI, and background
    auto-compaction needs no prompt at all. The session's
    `cli_working` flag tracks the CLI's own signals for that
    (`session_info_update` `_meta.cognition.ai/statusEnum` and the
    `_cognition.ai/compaction` `started`/`completed` notification), so
    status shows `working` instead of "waiting for your reply" while
    the CLI refuses further commands as busy; streamed output from
    that work (e.g. `Context compacted`) flushes when it ends, and
    ending it re-announces the settled prompt state so the busy queue
    drains. The
    same busy check gates every batch mid-flush: turns that can't
    coalesce (e.g. attachment-bearing sends) re-queue 🤔 behind a turn
    the same flush just started instead of chaining invisibly into it. Whether a prompt steers or owns the run is
    decided on live request count (`sess.inflight`), not on the tail
    task — a quick steer can finish while an earlier goal request is
    still open, and deciding on `tail.done()` made the next prompt reset
    the running turn's buffer and durable marker. Every live request is
    tracked in `inflight_msgs` (send order); the `pending_prompt` marker
    follows the oldest unsettled one, so an owner finishing mid-steer
    still leaves a durable prompt for restart replay, and crash recovery
    replays the owner ahead of its steers. Turns that must
    stay ordered still queue and wait for every in-flight request:
    session-history replays, interrupted-turn
    replays, and hidden turns (login, preamble — suppression is per
    turn, so an early login reply can't unhide the preamble queued behind
    it). `/status` shows the
    session's live mode/model/thinking (`config_option_update` +
    `current_mode_update` tracked per session, rendered as
    `local: mode X · model Y · thought_level Z`).
- `/mode [name]` – per-chat Devin mode for new sessions (`/mode default` resets). No-arg prints the current mode plus `Available: …` from `DevinClient.devin_modes()`; a name not in that list is rejected with `Unknown mode` (empty probe = accepted, Devin arbitrates). Same option list as the /settings 🤖 Devin mode submenu. For cloud session creation, a configured mode excluded by a non-empty Devin mode list is omitted with a silent warning, so the organization default applies. An empty probe stays non-authoritative for unknown modes but still rejects the ACP session modes (`accept-edits`, `smart`, `ask`, `plan`, `bypass`), which only ever come from `/platform local` and 422 the cloud create. The v1 API path is unchanged.
- `/acu [n]` – per-chat `max_acu_limit` for new sessions, 1-1000 (`/acu default` resets). `/settings` ⚡ ACU limit submenu offers preset values; the value is clamped to 1-1000 before it is sent.
- `/tags [a,b]` – extra tags merged into `tags` on create (`telegram-bridge` is always included; `/tags clear` resets).
- `/secrets [KEY,KEY2]` – per-chat secrets for new sessions, given as secret *keys*; resolved to IDs via `DevinClient.secrets()` (`GET /v3/organizations/{org}/secrets`, cached 5 min) and stored as `secret_ids`. `/settings` 🔑 Secrets submenu toggles them (✓ marks selected; ids whose callback would exceed the 64-byte `callback_data` cap are skipped). Unknown keys are rejected; `/secrets clear` resets.
- `/knowledge [id,id]` – per-chat `knowledge_ids` for new sessions (free-text IDs; no list endpoint exists, so no validation or submenu; `/knowledge clear` resets).
- `/snapshot [id]` – per-chat `snapshot_id` (environment snapshot) for new sessions (same free-text caveat; `/snapshot clear` resets).
- `unlisted` / `idempotent` – tri-state (inherit/on/off) per-chat flags toggled in `/settings` (👁 Unlisted, 🔁 Idempotent rows), passed through to create-session when set.
- `/crawl` – show which site crawlers are active (read-only). The active set is bridge-wide: `CRAWL_SITES` env is the default, and the `/settings` 🔎 Pre-crawl submenu overrides it live via the `settings` table key `crawl_sites` (a csv; empty = off; deleting the key reverts to env; toggles are admin-only — `TELEGRAM_ADMIN_USER_IDS`, falling back to all allowed users when unset). When enabled, URLs in a user message matching an enabled crawler (`app/crawlers.py`: `instagram` via the oEmbed API — caption + cover image; `article` — generic HTML title/description/body, preferring `<article>`/`<main>`) are fetched in the bridge before the turn reaches Devin: extracted text is appended to the prompt as `[Crawled <site>: <url>]` blocks and media is uploaded as session attachments. Up to 3 crawler-owned URLs per message; fetches stream with a body cap and re-vet the host on every redirect hop (DNS-resolved, all addresses required global) and connect to the resolved IP with the original name kept as SNI/Host; article HTML is parsed single-pass (`html.parser`) off the event loop in `asyncio.to_thread` — first 200 KB only, 5s timeout — so a hostile page can't stall the bridge; failures are skipped silently.
- `/whoami` – user id, chat id, thread id, allowed yes/no, is-home yes/no.
- `/metrics` – admin-only process counters since boot (`updates`,
  `commands`, `turns`, `sessions_cloud`/`sessions_local`, `events`,
  `errors`, `watcher_failures`) plus uptime; private chats only so the
  ephemeral fallback can't leak them to a group. In-memory only, reset on
  restart, and never persisted or attributed per chat.
- `/sethome` – store chat/thread as home (allowed users only). Reply confirms.
- `/commands` – category → command browser for local CLI slash commands (tap-to-run needs an active local session and a local operator; browsing works on any chat).
- `/think [level]` – per-chat `thought_level` for local sessions (`/think default` resets; applied to the running session via `session/set_config_option`).
- Unknown `/cmd` – forwarded to the active local session as a CLI slash command when the conversation is local (👀 ack + watcher); on a chat configured `/platform local` with no active conversation it also creates a local session first, running `SYSTEM_PREAMBLE` as a hidden first turn (suppressed per-turn, awaited before the command is sent, since the CLI only treats a prompt as a slash command when it is the whole prompt, and the preamble's own reply must never reach Telegram) and then forwarding the `/cmd` as the first visible turn. Dispatch runs these under the per-conversation lock so two racing commands can't both see "no session" and spawn orphan ACP processes. On any other chat it stays "Unknown command; /help".

### `/notify` (notify.py)
`POST /notify` with `Authorization: Bearer <NOTIFY_SECRET>` (403 otherwise; if `NOTIFY_SECRET` unset, route returns 404). JSON `{text: str, chat_id?: int, thread_id?: int, silent?: bool, markdown?: bool=true, html?: str, html_name?: str="report.html", topic?: str, session_id?: str, session_url?: str}`. `html` is stored as a report and linked with an `Open` URL button when `PUBLIC_BASE_URL` is set, otherwise sent as a document. Target = provided chat or `settings.home_*` or `TELEGRAM_HOME_CHANNEL` env; 400 if none. `topic` (1–128 chars) creates a forum topic in the target chat via `createForumTopic` (works in topic-enabled private chats too) and posts into it; a failure falls back to the configured thread. `session_id` binds a thread's conversation to that existing Devin session — replies in the topic steer it and a watcher streams its messages back; the bound session appears in `/sessions` history. Binding targets the newly created topic, or an explicitly provided `thread_id` when no `topic` was requested — never the main stream and never a fallback thread after a failed `createForumTopic`. Binding a session already bound elsewhere moves it: the previous binding is released (watcher cancelled, conversation cleared) without suspending a local session's in-flight work, and its event cursor plus any pending restart-replay prompt carry over so the new watcher resumes rather than replaying history and an interrupted turn still replays after a restart. `session_url` defaults to `https://app.devin.ai/sessions/<id>`. In groups, the usual group gate still applies — replies must answer the report message or mention the bot to reach the bound session. Chunk + format like normal messages. Returns `{sent: N, thread_id: int|null, bound: bool}`.

### Env (config.py) – add:
`TELEGRAM_ALLOWED_USERS` (csv ints), `TELEGRAM_ALLOW_ALL_USERS` (bool, default false), `TELEGRAM_FREE_RESPONSE_CHATS` (csv), `TELEGRAM_HOME_CHANNEL` (int|None), `TELEGRAM_NOTIFICATION_MODE` (`all|important`, default `important`), `TELEGRAM_RICH_MESSAGES` (bool, default true), `TELEGRAM_DRAFTS` (bool, default false), `NOTIFY_SECRET` (str|None), `DEVIN_WATCH_TIMEOUT_SECONDS` (1800), `DEVIN_POLL_SECONDS` (3), `BOT_USERNAME` (optional; if unset call `getMe` at startup). Keep existing ones; `DEVIN_REPLY_TIMEOUT_SECONDS` is removed.
Existing deploy has `TELEGRAM_ALLOWED_CHAT_IDS` unset; keep supporting it.

### Tests (pytest, httpx.MockTransport – no new runtime deps; dev dependency group in `pyproject.toml` with pytest + pytest-asyncio + anyio)
- formatting: bold/italic/code/fence/link conversion; escaping of reserved chars; chunking never splits a fence and adds (i/N); `extract_options` happy path + ignore when >8 or absent.
- access: allowlist deny/allow, allow_all, group mention gating, bot messages ignored.
- store: conv_key for forum topic vs DM; dedupe of update_id; history + resume.
- webhook e2e with mocked Devin+Telegram transports: (a) new DM text -> create_session called with preamble, watcher delivers two devin_messages in order with 👀 then 👍 reaction; (b) message with `OPTIONS:` line renders inline keyboard and callback sends the option; (c) duplicate update_id ignored; (d) `/new`, `/sessions`, `/resume`, `/status`; (e) `/notify` auth + delivery; (f) photo upload path calls `/v1/attachments` and prepends URL.
- Make watcher poll interval injectable (0 in tests).

### Non-goals (explicitly skipped)
Network IP failover, stickers/vision, TTS, /model, /memory, kanban, streaming edits of partial cloud text (the cloud Devin API has no partial-message stream; local sessions do stream interim lines — see below).

### Bot API 10.3 behavior
Rich Markdown is the primary Devin response path when `TELEGRAM_RICH_MESSAGES`
is enabled; 4xx errors fall back to MarkdownV2 and unknown-method errors
disable rich delivery for the process. `TELEGRAM_DRAFTS` sends empty private
chat drafts while Devin works and falls back to typing on rejection. Implicit
topics are renamed to the session title once it is known — the
generated title (cloud or the local CLI's `session_info_update`) for an
untitled session, the explicit `/new` title otherwise — rather than to
the first line of the prompt. Auto-derived names are capped at five
words plus an ellipsis (`formatting.topic_name`) so a sentence-length
generated title still leaves a glanceable subject; explicit names
(`/new`, `/rename`, `/topic`) are never shortened, and the stored title
keeps the full text for `/status` and `/sessions`. When the session
settles before any title
arrives, the watcher waits a few more polls and then names the topic
from the prompt anyway so it never keeps Telegram's generic name. Option buttons include
`disabled: {}` after selection, while `/stop` uses `danger` and `primary`
button styles. Group command replies support ephemeral delivery and retry
normally when Telegram rejects the ephemeral parameters.
