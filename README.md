# Claude Secretary

English | [中文](README.zh.md)

A Claude secretary in tmux. You talk only to the main window. It hands work out to subagents or to
workers in their own tmux windows, takes their reports, sums them up, interrupts you only when it
needs you, and keeps a record you can still trace back a month later. The design is in [DESIGN.md](DESIGN.md)
(Chinese).

## Install (a new machine, from scratch)

You need tmux, python3 (3.8+) and Claude Code (`claude` on your PATH, logged in once).

    git clone git@github.com:wrfly/claudesec.git && cd claudesec
    ./install.sh          # links bin/claudesec into ~/.local/bin (make sure it's on PATH); changes no Claude Code settings
    claudesec                  # the first run creates ~/.claudesec/ (config.json, queue.md) and a tmux session "claudesec" with the secretary in it

For English, set the language before you start (see [Language](#language)):

    mkdir -p ~/.claudesec && echo '{"language": "en"}' > ~/.claudesec/config.json

The first time a worker starts in a new directory, Claude Code may ask whether you trust that
directory; answer it once in that window.

### Configuration: `~/.claudesec/config.json`

Written with defaults on the first run; fields you leave out keep their defaults. Run
`claudesec --restart` after a change.

| Field | Default | What it does |
|---|---|---|
| `secretary_model` | `null` | The secretary's model; `null` follows Claude Code's default. **Better pin it** (e.g. `"claude-opus-5-5"`): if the default becomes a model that needs extra credits, the secretary's start gets stuck on a confirmation dialog |
| `worker_model` | `"claude-sonnet-5-5"` | Default model for plain Claude Code workers (the dispatch's fallback, e.g. when ttadk has no token); `claudesec spawn --model` overrides it per worker. A model ending in `[1m]` gets a 1M context: claudesec sets `modelSettings.<id>.autoCompactWindow` in the worker's settings, over a smaller one in yours. A model that isn't Claude's but is served by the gateway (`ANTHROPIC_BASE_URL`: `gemini-4-argon`, `gpt-5.6-sol`, `grok-4.7`, `kimi-k3`, or any ending in `[1m]`) runs on plain Claude Code; for models only on ttadk (`deepseek-v4-pro-0813`, `glm-5.3`…) use `--agent ttadk`; `claude-gpt-6-2-sol` and the like (`ferry models`) run on Ferry |
| `worker_permission_mode` | `"auto"` | Workers' `--permission-mode` |
| `claude_args` | `["--dangerously-skip-permissions", "--allow-dangerously-skip-permissions"]` | Extra CLI arguments passed to every Claude Code session (both the secretary and Claude Code workers, plain or through ttadk / ARK / Ferry). Set to `[]` to omit |
| `cursor_worker_model` | `"gemini-4-neon[context=1m,reasoning_effort=high]"` (Gemini 4 Neon 1M High) | Default model for `spawn --agent cursor` (Cursor's `agent` CLI): the dispatch sends independent, verifiable work to Cursor + Gemini. The first Cursor worker adds three hooks to `~/.cursor/hooks.json` (after a backup); they act only inside claudesec's Cursor workers. A parameterized model names every parameter, in the CLI's order (`[context=1m,reasoning_effort=high]`, not `effort`); one the agent doesn't take is refused at spawn / wake / model with the closest IDs, rather than started on the fallback model. Set `"network": {"useHttp1ForAgent": true}` in `~/.cursor/cli-config.json`, or the agent stalls on HTTP/2 |
| `codex_worker_model` | `null` (codex's own default) | Default model for `spawn --agent codex` (OpenAI's codex CLI, on its own login: ChatGPT, `OPENAI_API_KEY`, or a `model_provider` in `~/.codex/config.toml`). The first Codex worker (plain or through ttadk) adds three hooks to `~/.codex/hooks.json` (after a backup); they act only inside claudesec's Codex workers. Codex then asks once, in that worker's window, to trust them: pick "2. Trust all and continue" (claudesec never answers that one; it does answer the directory-trust question) |
| `ttadk_worker_model` | `"deepseek-v4.1-flash"` | Default model for `spawn --agent ttadk`, which runs an agent CLI through ByteDance's ttadk, on its endpoint (no other login). The model picks the CLI: `gpt-*`, `o<N>-*`, `codex-*` run Codex (`ttadk codex --mode ttadk-only`), any other (`deepseek-v4-pro-0813`, `glm-5.3`, `kimi-k3`…; `ttadk models` lists them) Claude Code (`ttadk claude`, an ordinary Claude Code worker). A worker keeps the CLI it started on |
| `ttadk_pool` | `"auto"` | Route `ttadk` workers (both Claude Code and Codex) through the local multi-account failover proxy `bin/ttadk-pool` via `TTADK_LLMBOX_URL`. `"auto"`: route through it whenever `ttadk-pool` is running on `127.0.0.1:18791` (`TTADK_POOL_PORT`); `true` (or a port number): require it running; `false`: direct `ttadk`. `ttadk-pool import-current` imports your current login, `ttadk-pool login` prints an isolated SSO Device Flow link (can be sent to a colleague or opened in incognito), and `ttadk-pool start` runs the proxy that transparently fails over on `403 quota exceeded` |
| `ark_worker_model` | `null` | Default model for `spawn --agent ark`: an ordinary Claude Code worker on a BytePlus / Volcengine ARK endpoint. The model is the endpoint ID (`ep-…`); ARK refuses plain model IDs for this account. `bin/claude-ark-deepseek` starts a local proxy that translates Anthropic Messages into ARK's Chat Completions (streaming, tool calls), so the worker keeps its hooks and token counts. It runs claude with `CLAUDE_CODE_AUTO_MODE_SERVER=0`: auto mode's server-side review can't cross a translating proxy, so the safety check is Claude Code's own classifier request, answered by the endpoint's model — the same shape ttadk workers run in. The key comes from `ARK_API_KEY` or `~/.config/claude-ark-deepseek.json` (`{"api_key", "model", "base_url", "context_tokens"}`); `claude-ark-deepseek` also runs a session by hand |
| `ferry_worker_model` | `"claude-deepseek-v4-1-flash"` | Default model for `spawn --agent ferry`: an ordinary Claude Code worker on the local Ferry gateway, which serves TRAE's internal models (GPT-6.2, DeepSeek, GLM, Doubao…) over Anthropic's Messages protocol. Models are Claude Code IDs (`claude-gpt-6-2-sol`, `claude-deepseek-v4-1-flash`, `…-max[1m]`; `ferry models` lists them). `bin/claude-ferry` starts claude with that endpoint for that process only, so the user's own `~/.claude/settings.json` stays as it is, and takes the model's real context window from the gateway. A `--model` only Ferry serves (a `claude-…` ID that isn't one of Claude's) sends a plain `spawn` there too; `claudesec model NAME ferry` moves an existing Claude Code worker onto it. Needs `ferry start` (it shares its login with bytedcli) |
| `codex_args` | `["--dangerously-bypass-approvals-and-sandbox"]` | What codex (plain or through ttadk) runs with besides the model: by default no sandbox and no approval prompts (nobody watches the window). E.g. `["-s", "workspace-write", "-a", "never", "--add-dir", "~/.claudesec"]` for a sandbox that can still report |
| `delegate_agent` | `["cursor", "ttadk", "codex"]` | Which agent a worker's `claudesec delegate` starts unless it passes `--agent`: the first of these available here (a name or a list; `"claude"`, or ttadk on a model that isn't Codex's, runs a Claude Code worker, which reports by command when delegated). Cursor is first, on Gemini: the dispatch sends independent, verifiable work there |
| `delegate_model` | `null` | Default model for `claudesec delegate`, and for `claudesec spawn --agent A` with `A` listed in `delegate_agent`, unless `--model` is passed; `null` uses the picked agent's own default model (e.g. `"delegate_agent": "claude", "delegate_model": "gpt-5.6-sol"` runs delegated jobs on Claude Code with a gateway model; `"ttadk"` / `"deepseek-v4.1-flash"` runs them on Claude Code through ttadk) |
| `spawn_agent` / `spawn_model` | `"ttadk"` / `"deepseek-v4.1-flash"` | What `claudesec spawn` starts without `--agent`: the dispatch's work that needs back-and-forth, Claude Code through ttadk. `null` / `null` is Claude Code on `worker_model`. A `--model` of Claude's (the gateway's, or ending in `[1m]`) still runs plain Claude Code; a model only Ferry serves goes to Ferry; `spawn_model` `null` uses the agent's own default. A configured agent that isn't usable here (`ttadk` off, or not installed) falls back to plain Claude Code on `worker_model` |
| `review_agent` / `review_model` | `null` / `null` | What `claudesec review` starts; `null` is as `spawn` without `--agent` |
| `stale_days` | `7` | The sweep points out open queue items and to-dos this many days old (again every as many days); `0` turns the age check off |
| `review_every_days` | `3` | The user's first message of a day this many days after the last `claudesec review` prompts the secretary to run one; `1`: every day the user shows up; `0`: never |
| `idle_ask_minutes` | `[5, 15, 30]` | The secretary idle this many minutes with queue items or to-dos for the user is woken to ask one; each further nudge waits for the next number, none after the last until the user speaks; `[]` turns it off |
| `ask_overdue_minutes` | `30` | An item in To ask that long without being asked is named to the secretary as [unasked] at its next turn (the user's or a worker's), again each such interval until asked; the panel marks it; `0` turns it off |
| `runaway_pool_share` / `runaway_usd` / `runaway_quiet_minutes` | `0.3` / `20` / `60` | Alerts about a worker with no budget of its own: over this share of the budget window's cap, or over $N since a report more than M minutes ago |
| `cursor_max_running` | half the CPU cores | At most this many local Cursor workers at work at once (one idling at its prompt doesn't count; unset: half this machine's cores, at least 1; a number: that; `0`: no limit); `spawn --agent cursor`, `wake` and `delegate` past it refuse and say who is busy. `0`: no limit |
| `cursor_nice` | `10` | Cursor agents run under `nice -n` this, so they yield the CPU to everything else; `0`: normal priority |
| `secretary_name` | `"secretary"` | The secretary's session name; workers send their reports to it |
| `tmux_session` | `"claudesec"` | The tmux session the secretary and workers live in |
| `cursor` | `"auto"` | Whether Cursor workers (`spawn --agent cursor`, a worker's `claudesec delegate`) can be used. `"auto"`: if the `agent` command is installed; `false`: off; `true`: on (still unavailable without `agent`). When unavailable, those two commands refuse and say why, and the secretary's and workers' rules leave out handing work to Cursor. `claudesec status` shows the current state at the end. After a change, `claudesec --restart`; workers pick it up when next started or woken |
| `codex` / `ttadk` / `ark` / `ferry` | `"auto"` | Whether plain Codex / ttadk / ARK / Ferry workers can be used, as `cursor` above. `codex` `"auto"`: `codex` installed and logged in; `ttadk` `"auto"`: the `ttadk` command installed (with `codex` too for its Codex workers); `ark` `"auto"`: `claude-ark-deepseek` installed (its key is checked when a worker starts); `ferry` `"auto"`: `claude-ferry` installed (the gateway is checked when a worker starts). Each agent of `agents/*.py` has such a switch, named after it; see `agents/README.md` for adding one |
| `dashboard` | `true` | Four panes to the right of the secretary, top to bottom: to-dos (things for you to do, registered with `claudesec notice`), the decision queue (To ask and Waiting first, then separate Backlog and Ideas sections, one row per item), workers (status, how long ago, token use and today's spend; shelved ones; on the last row, what the secretary and everything spent today), and scheduled tasks (`claudesec remind`s not yet due), refreshed every 3 s. `dashboard_side: "left"` puts the column on the secretary's left. Each item is folded to one line: click one to open it, click a title bar to open or fold them all; in the workers pane, click an opened worker's content to go to its window (its last line says so); scroll with the mouse wheel (or ↑↓ / PgUp PgDn / g G with the pane focused). Shown when the window is 110+ columns wide; rearranged when the terminal is resized. Toggle with `claudesec dashboard on|off` |
| `language` | unset | `"en"` or `"zh"`; see [Language](#language) |
| `claude_config_dir` | automatic | Claude Code's config directory. If `CLAUDE_CONFIG_DIR` is set only in claude's own launcher script, claudesec processes started from tmux don't see it; the first hook run records it here. To have it right from the start, write it yourself (e.g. `"/home/me/.claude-alt"`) |

### Language

What claudesec shows comes in English and Chinese:
- the panes, `claudesec status` and `claudesec queue`;
- alerts, and the context hooks inject.

The secretary's and workers' prompts (`prompts/`) are Chinese only: the models follow them whatever language you talk to them in.

Set `"language": "en"` (or `"zh"`) in `~/.claudesec/config.json`, then run `claudesec --restart`.
Workers switch when they are next started or woken.

Unset, claudesec follows the `language` in Claude Code's own settings.json: English if that names English, else Chinese.
The system locale isn't consulted.

`queue.md` and `lessons.md` are read in either language; new ones are written in the configured one.

### With tmux-resurrect / continuum

claudesec's session must not be saved by resurrect. A restore would bring it back as bare
`claude --resume` panes without claudesec's prompts and hooks, and could also knock out the window
the secretary has just started in.

claudesec sets `@resurrect-skip on` on its session; your save hook has to drop sessions marked that way.
`contrib/resurrect-agent-commands.py` is such a hook. It also saves claude / codex / cursor agent panes in
other sessions as commands that resume their conversations. Add to your tmux config:

    set -g @resurrect-processes 'claude agent codex cursor-agent'
    set -g @resurrect-hook-post-save-layout 'python3 /path/to/claudesec/contrib/resurrect-agent-commands.py'

If you already have your own save hook, make it skip the sessions marked `on` in
`tmux list-sessions -F '#{session_name} #{@resurrect-skip}'` (their `pane` and `window` lines).

To check: `python3 contrib/resurrect-agent-commands.py --check` should show claudesec's panes as
`(not saved: @resurrect-skip)`.

### Shift+Enter for a new line

`claudesec` turns on tmux's `extended-keys` (and `extkeys` for `xterm*` terminals), so Shift+Enter
reaches Claude Code inside tmux; reattach once after the first start. The terminal you run tmux in must
send Shift+Enter apart from Enter: Ghostty and foot do with no setup (WezTerm speaks its own keyboard
protocol, which tmux 3.4 doesn't pass on, and needs a key mapping); GNOME Terminal and other VTE terminals
don't, whatever tmux does. There, Alt+Enter or Ctrl+J make a new line.

kitty doesn't do modifyOtherKeys, so through tmux it takes one line in `kitty.conf` (reload or restart kitty):

    map shift+enter send_text all \x1b[13;2u

The catch: Shift+Enter now always sends that sequence, so a shell outside tmux may print junk for it.

## Use

    claudesec                  # switch to tmux session "claudesec" (created if missing, resuming the last secretary)
    claudesec --new            # a fresh secretary (new conversation)
    claudesec --restart        # reload the secretary's prompt and hooks; the conversation and workers are untouched
    claudesec -d               # start in the background, don't switch to it
    claudesec budget --until 20:00 --usd 100   # a spending window for all workers: wrap-up notice at 85%, frozen at 100%
    claudesec budget --add 50 | --until 23:00 | --from 09:00 --until 18:00 | --off   # extend, book the next window, end
    claudesec cost --today      # spend today by worker and model, at list prices (claudesec cost NAME --since 3h)
    claudesec dashboard off    # turn off the to-do / queue / workers / scheduled panes (on turns them back on)
    claudesec notice add --from W "say push in W's window"   # something for you to do; notice done N marks it done
    claudesec show 46          # the full text of decision-queue or to-do item #46 (clicking it in the pane opens it too)
    claudesec stale            # open queue items and to-dos that look out of date (closed worker, merged MRs, old)
    claudesec leftovers [W] [--kill]   # processes / containers a worker left running (headless browsers, nohup, docker); --kill only what is surely its
    claudesec queue list --older 7   # open items that have waited a week or more
    claudesec queue doctor     # check queue.md (line-number prefixes, doubled sections, numbers twice); --fix repairs
    claudesec model W M [--effort E]  # switch worker W to model M (restarts it, conversation kept); the way for Cursor and Codex workers.
                               # For a Claude Code worker, M `ark` moves the existing session to
                               # `ark_worker_model`; other models choose plain Claude Code or `ttadk claude`.
                               # --effort (low…max, also on spawn / wake) is `claude --effort`, kept for later wakes
    claudesec discuss W on|off # worker W into discussion mode (talks with the user in its window, no report each turn) or back
    claudesec plugin           # the plugins: loaded (hooks, commands), failed, and the repo's not yet linked in

Every item in the queue pane has a number: reply to the secretary "12 A" or "15 no need" to answer that item.

Then just talk in the secretary's window. Workers appear as windows in the same session, named after
their task. Switch over to watch one if you like, or don't. Your own tmux sessions are untouched; switch
back any time.

What you occasionally do:
- When the secretary starts a worker it gives a one-line receipt; say no if it's wrong.
- If it forwarded something to the wrong worker, say "that wasn't for A, it was for B".
- It asks one thing at a time; what you have no time for, it keeps for later.
- The first time you talk to it on a day three or more days after its last review, it runs one (`claudesec review`): it tidies its memory,
  turns the lessons it collected into a work manual diff, and asks you about it as one decision, yes or no.
  Say "review" to have one right away.

When you exit the secretary (`/exit`, or just close the window), claudesec puts all workers away and leaves
no processes behind. The next `claudesec` brings them back with their history. After a reboot, run
`claudesec` once.

To set something aside for now, tell the secretary "set it aside" and it shelves it; "carry on with X" wakes it again.

Claude sessions you already have running can be handed to the secretary too: say "adopt blog", or "adopt blog
once it stops". Adopting restarts that session in its window, with its conversation history kept.

## Taking it to another machine

What's in the repo applies to anyone: `prompts/secretary.md` (the secretary's work manual, including the
conventions settled in reviews), and `prompts/worker.md`.

These are not in the repo:
- `~/.claudesec/`, this machine's state: registry, history, lessons, decision queue.
- The secretary's Claude Code memory: preferences on this machine.
- Plugins, `~/.claudesec/plugins/<name>/plugin.py`: what only this machine needs (another launcher's
  flags, a dialog it brings up). Each may add arguments to the Claude Code sessions claudesec starts,
  text to their system prompts, commands of its own (`claudesec plugin <name> …`), and answer a dialog of its own on
  their screens; the comment above `load_plugins` in `bin/claudesec` has the interface. Without a
  plugins directory nothing changes. Optional plugins that anyone may want come in the repo's
  `plugins/`, each off until linked into `~/.claudesec/plugins/`; `claudesec plugin` lists what's loaded and what isn't:
  [`plugins/telegram`](plugins/telegram/README.md) sends you what you ask the secretary to send, through a Telegram bot.
  [`plugins/rc`](plugins/rc/README.md) starts a session joined to Claude's web page (`--rc`), and answers the
  development-channels box it begins with when `server:remote` is its only channel.

To bring the history along, copy `~/.claudesec/history/`. The session ids in its task files can be
`--resume`d only on the original machine.

## Working on claudesec itself

`claudesec watchdog` shows the background checker; `claudesec watchdog --repair` restores only
the reminder/checker process, without restarting the secretary or workers. The secretary also
checks and repairs it at session start and each new message, with a warning for failures or a stale
heartbeat. Storage failures are retried; undelivered reminders remain in a durable outbox, and
failure/recovery notices are sent when storage is writable again.

An `agy` secretary (`secretary_agent: "agy"`) has no asyncRewake hook, so it is woken differently:
every alert and worker report is recorded as an event in `~/.claudesec/events/`, and the secretary
arms `claudesec watch` as a background command. It blocks until an event is unread, prints that one
and exits, which makes agy wake the secretary with the command's output; the secretary acks it and
re-arms the watch when the turn ends. The heading says whether it is a worker's report
(`[claudesec 通知]` / `[claudesec notice]`) or a real error (`[claudesec 异常]` / `[claudesec error]`),
the same split a Claude Code secretary's batch uses. Nothing is ever typed into the agy pane;
acked events are not handed over twice, a turn that died on an API error gives its events back
unread after a short backoff, and unread events survive a restart or a switch back to `claude`.

An `agy` **worker** is woken the same way, which is why `claudesec send` no longer pastes into its
window: the message is an event of that worker's own queue (in its `workers/<name>/` directory,
which goes with it when the name is closed and reused), and the worker arms `claudesec watch` in the
background every turn because its rules say to. A message sent while the turn is still running is
not lost and never interleaved with what the model is typing: it waits for the next turn, whose
`PreInvocation` hook puts what no watch was waiting for in front of it. Every other agent still
gets the paste, a Claude Code secretary is unchanged, and `"agy_worker_events": false` in
`config.json` puts the paste back (a worker started on rules older than this gets a paste anyway,
since those rules have no watch step). If a worker ends a turn without re-arming, the reminder
checker notices the waiting message after two minutes and starts a turn that takes it in.

`install.sh` links `~/.local/bin/claudesec` to this checkout's `bin/claudesec`, so the secretary, every
worker's hooks and the dashboard run whatever that file holds at the moment: a half-done edit or a rebase
stopped on a conflict breaks all of them at once. Make changes, rebases and merges in a separate
worktree (`git worktree add ../claudesec-dev`), run the tests there
(`python3 -m unittest discover -s tests`), and only then bring this checkout up to date, in one
fast-forward (`git merge --ff-only`).
