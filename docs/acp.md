# ACP contract: what a client can rely on

`copper-pilot acp` speaks the Agent Client Protocol (ACP, protocol version 1) as JSON-RPC 2.0
over stdio, one message per line. Nothing but JSON-RPC is written to stdout. Standard ACP methods
are used wherever one exists; everything CopperPilot-specific sits under `_meta.copperpilot`.

This page is the contract for clients such as editors and plugins. For setup see
[harness.md](harness.md#option-3-acp-server-copper-pilot-acp), for the rest of the CLI
[cli.md](cli.md#acp).

## Negotiation

The agent advertises what it supports in `initialize`:

```json
{"agentCapabilities": {
  "loadSession": true,
  "promptCapabilities": {"image": true},
  "sessionCapabilities": {"list": {}, "close": {}, "delete": {}},
  "_meta": {"copperpilot": {
    "contract": 1,
    "approval": {"version": 1, "profile": "manual", "sessionGrants": false,
                 "maxCommandBytes": 65536, "maxArgumentBytes": 262144, "maxPaths": 200,
                 "timeoutSeconds": 540},
    "privacy": {"version": 1, "agentUsageReports": true},
    "sessions": {"version": 1},
    "providers": {"version": 1},
    "skills": {"version": 1},
    "events": {"version": 1}
  }}
}}
```

Features that change what an existing client sees wait until the client asks for them:

```json
{"clientCapabilities": {"_meta": {"copperpilot": {
  "sessions": 1, "providers": 1, "commands": 1, "skills": 1, "events": 1}}}}
```

- A missing key means the feature is not there. Ignore keys you do not know.
- `version` goes up only for an incompatible change. New optional fields do not raise it.

## Command line

```console
copper-pilot acp [--approval auto|manual] [--no-agent-usage-reports]
```

`auth …` after these options (`copper-pilot acp --approval manual auth login`) runs the sign-in
command, for clients that append the arguments of a terminal login method to the agent command.

| Setting | Default | Meaning |
|---|---|---|
| `--approval auto` | yes | Routine writes and ordinary commands run without asking |
| `--approval manual` | | The strict profile below, fixed for the life of the process |
| `--no-agent-usage-reports`, or `COPPER_PILOT_AGENT_USAGE_REPORTS=0` | reports on | See [Privacy](#privacy) |
| `COPPER_PILOT_CLI_HOME` | `~/.copper-pilot` | Login, chats and logs |
| `COPPER_PILOT_ACP_COMMAND` | unset | JSON argument array that starts the `acp` (custom) provider |

Closing stdin ends the process: running turns are cancelled and local agents end. Commands that run in
the background end too with `--approval manual` or the `commands` opt-in; see
[Commands](#commands-of-a-chat).

## Strict approvals

Start with `--approval manual` and check `approval.profile == "manual"`. Then:

1. Every write, edit, delete and shell command the CLI mediates sends `session/request_permission`
   before it runs, inside the project too. So does a read outside the project (KiCad library files;
   any other mediated path outside the project is refused without asking).
2. Options are `allow` (`allow_once`) and `reject` (`reject_once`). There is no session option, and
   any answer that was not offered counts as reject.
3. One answer covers one call. Nothing is remembered, except what KiCad is installed: CopperPilot
   sends `which kicad-cli` and `kicad-cli --version` before every check. You are asked about each the
   first time; after that the CLI repeats the answer and runs nothing, until the program changes, a
   command with it fails or the CLI ends. A `kicad-cli` inside the project is asked about every time, and
   so is any while your `PATH` has a relative folder such as `.` or `bin`.
4. Paths are canonical and absolute and the command is complete. A request over the limits in
   `approval` is refused and never sent; it is never shortened. `maxArgumentBytes` holds for every
   tool and counts all arguments except the file content of a write.
5. Right before the action runs, the CLI resolves the paths again and compares each target with
   what you were shown. If one changed, the call is refused and the agent is told to try again.
   The write or read then opens the path you were shown, follows no link on the way, and compares
   the content once more on the open file. A folder on the way that was swapped for a link or for
   another folder of the same name counts as a change too, also when the file is a new one or its
   content is the same, and so does another folder in place of `cwd` or of any folder above them.
   Two CLI processes that write the same file take turns. If the other one takes longer than ten
   seconds, or the CLI cannot reserve the file because its own data folder is read-only or full,
   the call ends with an error that says so and nothing is written. The CLI does not lock your
   files and does not mind a lock of yours. Reads inside the project ask nobody; they stay in the
   folder they started in. On Windows and macOS this is checked before and after a listing or
   search instead of holding the folder open, and on Windows right after a file was opened.
6. An unanswered request is refused after `timeoutSeconds`. A later answer does nothing.

```json
{"method": "session/request_permission", "params": {
  "sessionId": "…",
  "toolCall": {"toolCallId": "call-7", "title": "edit_file /abs/board/power.kicad_sch",
               "kind": "edit", "status": "pending",
               "locations": [{"path": "/abs/board/power.kicad_sch"}],
               "rawInput": {"file_path": "power.kicad_sch", "old_string": "…", "new_string": "…"}},
  "options": [{"optionId": "allow",  "name": "Allow",  "kind": "allow_once"},
              {"optionId": "reject", "name": "Reject", "kind": "reject_once"}],
  "_meta": {"copperpilot": {"permission": {
    "version": 1,
    "requestId": "9f0c…",
    "provider": "copperpilot",
    "action": "edit",
    "tool": "edit_file",
    "exact": true,
    "command": null,
    "cwd": "/abs/board",
    "paths": [{"path": "/abs/board/power.kicad_sch", "requested": "power.kicad_sch",
               "access": "write", "inside": true, "state": "file",
               "sha256": "…", "size": 48213}],
    "outsideWorkspace": null,
    "argumentsSha256": "…", "argumentsBytes": 913, "rawInputClipped": false,
    "singleUse": true,
    "expiresAt": "2027-01-01T10:09:00Z"
  }}}
}}
```

| Field | Notes |
|---|---|
| `provider` | Who runs the chat: `copperpilot`, `claude`, `codex`, `opencode`, `antigravity` or `acp`. Actions of CopperPilot's tools in that chat count as its own |
| `requestId` | Unique per question. Key your pending approvals by it: `toolCallId` can repeat |
| `action` | `write`, `edit`, `delete`, `execute`, `read` or `other` (a tool of the provider's own, for example one of its MCP tools) |
| `exact` | `true`: what is shown is exactly what runs. `false`: an external ACP agent described its own action and the CLI cannot check it. Never auto-allow `exact: false` |
| `command` | The whole command for `execute`, else `null`. Decide on this, not on `title` |
| `paths[].access` | `read`, `write` or `delete` |
| `paths[].state` | `file`, `directory`, `missing` or `other`. Deleting a directory is recursive |
| `outsideWorkspace` | Why it reaches outside the project, else `null`. For a command this is a heuristic over its words: `null` is not proof |
| `rawInputClipped` | `rawInput` is for display and long strings in it are shortened (never `command`). `argumentsSha256` covers the full arguments |

An `edit` keeps the line ends of the file (CRLF, LF or mixed) and changes only its lines. A `write`
is saved exactly as it was sent.

Several requests can be open at once. On `session/cancel`, answer the open ones with the standard
`cancelled` outcome.

**Local agents.** A chat can run on the user's own Claude Code or Codex. In this profile they work
without their own file, shell and subagent tools and get project tools that the CLI runs itself
(read, list, search, write, edit, delete, run), so their requests are as exact as CopperPilot's own.
Their user settings, rules, hooks, MCP servers and instruction files are not loaded, and they keep
only web search, todos and questions. Codex always talks to OpenAI with the user's own Codex login
here: `model_provider`, `openai_base_url` and `chatgpt_base_url` of `config.toml` are overridden, and
a chat is refused when managed settings still win or when there is no such login. (With
`--approval auto` the user's own provider is used.) The environment the CLI was started with applies
in both: `HTTPS_PROXY`, `ANTHROPIC_BASE_URL` and the like are yours to set. Codex must be 0.180.0 or newer; a version that cannot be
limited like this is refused. Other ACP agents cannot be limited: they decide themselves what to ask
about, and those requests have `exact: false`.

Not covered: what an allowed command does once it runs; tools that run on CopperPilot's servers;
the CLI's own files (pasted images in `.copperpilot/attachments/`, a provider's plan in
`.copperpilot/plans/`, and that plan's status line).

## Privacy

- **Usage reports.** After a turn of a local agent (Claude Code, Codex and others) the CLI reports
  that agent's token counts, provider and model to CopperPilot for analytics. Nothing is billed from
  them and nothing depends on them. Turn them off with the flag or the variable above;
  `privacy.agentUsageReports` tells you the result. Opening a CopperPilot tool session still names
  the provider and model, and CopperPilot's own tool calls are metered as usual.
- **Instructions.** CopperPilot's guide, playbook and skill instructions go to the local agent only.
  Where a tool result would carry them, updates, the saved chat and handoffs say
  `[CopperPilot instructions not shown]` instead. So does `rawInput` of a tool call or a permission request (then
  `rawInputClipped` is `true` and `argumentsSha256` still covers the real content). A command or
  path that contains them cannot be shown whole, so it is refused. They are recognised by their
  letters and digits alone: a short instruction (up to 80 letters) when all of it is there, a longer
  one by any 320 letters in a row. An instruction of fewer than 12 letters or 3 words ("Ground
  first") is recognised only on its own, not inside a longer text, because ordinary commands contain
  such words. This is no barrier against an agent that rewords or splits them up. What the agent
  writes in its own words, and what it keeps in its own files, is not filtered.

## Login, account and usage

These are separate short-lived commands. Each prints JSON objects, one per line, on stdout. No
output contains the API key.

**`copper-pilot auth login --json [--force] [--no-browser]`**

```json
{"event": "starting"}
{"event": "waiting", "url": "https://…", "expiresAt": "2027-01-01T10:05:00Z", "browserOpened": true}
{"event": "approved", "alreadyLoggedIn": false, "baseUrl": "https://copperpilot.ai", "accountId": "acct_…"}
```

The last line is always one of `approved`, `expired`, `cancelled` or
`{"event": "error", "code": "network" | "rejected" | "internal", "message": "…"}`. Exit status is
`0` for `approved`, `130` for `cancelled`, otherwise `1`. **Keep stdin open**: closing it cancels, as
does SIGTERM. `message` is one of the CLI's own fixed texts, never the server's. `url` lets its holder approve this device: show it, do not log or store it.

A program that starts the login on behalf of KiCad sets `COPPER_PILOT_LOGIN_SOURCE=kicad_plugin` in the
environment of this command: the sign-in page then ends with "Go back to KiCad". Any other value is
ignored and the page names the terminal. It changes only that text; a CopperPilot server without it
ignores the value.

**`copper-pilot auth status --json [--validate]`**

```json
{"authenticated": true, "baseUrl": "https://copperpilot.ai", "issuedAt": "…", "expiresAt": "…",
 "accountId": "acct_…", "valid": true, "error": null}
```

`valid` is `null` when it was not checked, or when CopperPilot could not be asked or its answer
makes no sense (`error` is then `network`). `error` is `unreadable` when the stored login is damaged.
Exit status is `0` when logged in and not known to be invalid, else `1`.

**`copper-pilot auth logout --json`** prints `{"loggedOut": true}` (`false`: was not logged in). If the
login cannot be deleted it adds `error` with `code` and `message`, exit status `1`.

**`copper-pilot usage [--json]`**

```json
{"accountId": "acct_…", "account": {"email": "…", "name": "…"}, "plan": "pro",
 "window": {"open": true, "usedPercent": 41.5, "endsAt": "…"},
 "week": {"state": "resets", "endsAt": "…"},
 "overage": {"active": false, "usedPercent": null, "canPurchase": true},
 "blocked": null}
```

`blocked` is `{"reason", "resetsAt", "message"}` when a limit stops new turns. On failure:
`{"error": {"code": "login_required" | "network" | "internal", "message": "…"}}`, exit status `1`.

`accountId` is a stable id of the account on that server. It is `null` until the CLI has asked
CopperPilot about this login once (`login`, `status --validate` and `usage` do). It is a hash of the
account's email address: no secret, but personal data.

Cancelling stops the CLI only. A page the user already opened stays valid until it expires, and
approving it then has no effect here. An approval that arrives after `expiresAt` is not saved. When
two logins run at once, the last one approved is the stored one, and `accountId` belongs to it.

## Sessions

One ACP session is one CopperPilot chat. The id is kept across restarts once the first prompt has
started; a session that was never prompted leaves nothing behind.

**Project files.** `session/new` and `session/load` take the files instead of guessing them from
`cwd`. Paths are absolute or relative to `cwd`, must exist inside it, and have the right suffix:

```json
{"cwd": "/abs/board", "mcpServers": [],
 "_meta": {"copperpilot": {"project": {"project": "main.kicad_pro",
                                       "schematic": "main.kicad_sch", "pcb": "main.kicad_pcb"}}}}
```

Give only the keys you know; the rest are discovered. They are saved with the chat, and
`session/load` uses the saved ones unless you pass new ones.

**Result metadata** of both calls, for clients that opted in:

```json
{"_meta": {"copperpilot": {
  "approval": "manual",
  "accountId": "acct_…",
  "owner": "verified",
  "project": {"project": "main.kicad_pro", "schematic": "main.kicad_sch", "pcb": "main.kicad_pcb"},
  "unfinishedTurn": null}}}
```

**`session/list`** `{cwd?, cursor?}`: newest first, 50 per page, `nextCursor` while there is more.
Chats of another account are left out. Each entry has `sessionId`, `cwd`, `title` (the first
prompt, shortened), `updatedAt` and
`_meta.copperpilot {createdAt, provider, owner, project, loaded, busy, unfinishedTurn}`. `project` holds the
files the client named, and `provider` is `null` for chats saved by an older CLI or the terminal app.
`unfinishedTurn` is a hint here; `session/load` has the final word. `cwd` filters on the folder of
the chat's last turn.

**One turn per chat.** While a turn runs, a second `session/prompt` and a `session/delete` of that
chat are refused with `session_busy`; with the opt-in so is `session/load`. This holds across
processes: two editor windows with a CLI each, the terminal app and `copper-pilot -r`. The turn that
comes second is the one refused, before anything of it is saved or sent. `busy` in `session/list`
covers other processes too. If the other process dies, the chat is free again at once. Where the CLI
cannot make its lock files (a read-only folder, some network drives) only turns of the same process
are kept apart.

**`session/delete`** `{sessionId}` removes the chat and its journal. It is refused while a turn runs.
Deleting a chat that does not exist succeeds, with `_meta.copperpilot.deleted: false`.

**`session/close`** `{sessionId}` cancels a running turn, stops the agent's background commands and
its provider process, and forgets the session in this process. The saved chat stays.

**`session/cancel`** stops the running turn and the background commands of the CopperPilot agent.
When commands end with the chat (next paragraph) or with the `events` opt-in, it also ends the
background commands of a local agent, and it does all of that when no turn runs too: cancelling an
idle chat stops its background commands. In every other chat an idle cancel does nothing. Programs
that a finished command left running (`server &`) are not ended by a cancel, only by the end of the
chat.

<a id="commands-of-a-chat"></a>
**Commands end with the chat** with `--approval manual`, or in Auto when the client opts in with
`"commands": 1`. Without either, as before, only `session/cancel` and `session/close` end commands, and
only the background commands of the CopperPilot agent itself: the end of stdin or of the process leaves
them running, and programs that a finished command left running are never ended. A client that owns its
chats should opt in.

With it, the end of a chat covers commands in the background, programs a finished command left
running (`server &`), and the ones a local agent or a subagent started. It holds for `session/close`, for
the end of stdin and when `copper-pilot acp` itself is killed (POSIX: process groups and a small
`/bin/sh` that waits for our end; Windows: job objects). Two limits on POSIX: a command that
CopperPilot's own tool runs with `setsid` leaves the group and goes on, and on macOS a system program
that a local agent started itself in Auto may be missed. `session/load` of a chat that is open in the
same process keeps its commands.

**Ownership.** With the `sessions` opt-in, `session/load` refuses a chat that belongs to another
account (`not_owner`) or was made for another `cwd` (`wrong_cwd`), and `session/prompt` refuses when
another account has signed in since, or when another window has continued the chat under another
account (the saved owner is read again for every prompt). Every prompt needs to know who is signed
in: it is refused with `account_unknown` when nobody could be asked yet or the answer names no
account. A session opened in that state gets its account with its first prompt, or is refused with
`not_owner` after a new login. The account is saved with every turn. `session/delete` always checks
the account. A chat belongs to the account of its last turn. `owner` is `unknown` for chats saved by
an older CLI, or without the opt-in while nobody could be asked: they load, and it is the client's
choice to trust them. This keeps accounts apart in a client; it does not protect files from the user
of the computer.

**Unfinished turns.** When a turn stopped early, `unfinishedTurn` is
`{"resumable": true, "resumeWith": "/resume", "reason", "errorType", "rootTurnId", "startedAt"}`.
Send the `resumeWith` text as the next prompt to continue it. Any other prompt starts a new turn and
gives the old one up. When `stopReason` is `max_turn_requests`, the prompt result says the
same under `_meta.copperpilot`, as `unfinishedTurn: true` with the fields next to it.

## Providers

Opt in with `"providers": 1`. `session/new`, `session/load` and `session/set_config_option` then
return these options:

| `id` | Category | Values |
|---|---|---|
| `provider` | | `copperpilot`, `claude`, `codex`, `opencode`, `antigravity`, `acp` |
| `mode` | `mode` | `ask`, `plan`, `agent` |
| `model` | `model` | The provider's models plus `default` (CopperPilot has no `default`). Absent when there is nothing to choose |
| `effort` | `thought_level` | The provider's levels plus `default`; for CopperPilot `balanced`, `intelligence` |

- Changing `provider` changes the values of `model` and `effort`, so always redraw from the returned
  list. The choice is saved with the chat.
- An unknown provider is an error (`unknown_provider`), and so is one that is not installed or cannot run
  here (`provider_unavailable`): when it is chosen, and in `session/load` of a chat saved with it.
  Nothing falls back to CopperPilot silently. An agent that only did not answer in time does not keep
  a chat from loading.
- `provider`, `model` and `effort` can only change between turns; during a turn the call fails with
  `session_busy`.
- A local agent stays alive between the prompts of a session, until `session/close`. A new one starts
  when the provider, model or effort changes, when the old one died, after another login, after a
  restart, and when the chat went on without it (Codex, then CopperPilot, then Codex; or a turn in
  another process). It begins with a summary of at most 16,000 tokens: what you and the agents wrote, and the
  names of the tools used. Tool arguments, tool output and hidden context are left out. CopperPilot
  itself reads the saved chat, as always.
- While a local agent runs the chat, `/compact` compacts that agent, and `/effort` and `/model` point
  to these options. Only CopperPilot turns can be resumed.

**`_copperpilot/providers/list`** `{providers?: [id], refresh?: bool}` (no session needed; results are
kept for five minutes unless `refresh`, and for five seconds when the agent cannot run).

Finding out starts each installed agent, and an agent may contact its maker. Name the ones the user
turned on in `providers`: no other agent is started, and only those are returned. Without it, all are
checked. Apart from this call, an agent is only started for a chat that uses it: by choosing it, by
loading a chat saved with it (`session/list` says which) and by its turns.


```json
{"providers": [{
  "id": "claude", "name": "Claude Agent", "description": "…",
  "installed": true, "version": "2.1.358",
  "auth": {"state": "ok", "label": "Authenticated · max", "loginCommand": ["claude", "auth", "login"]},
  "unavailableReason": null,
  "models": [{"id": "claude-opus-5-5", "name": "Claude Opus 5.5", "default": true,
              "efforts": ["low", "medium"], "defaultEffort": "medium"}],
  "safety": {"profile": "manual", "writes": "asks", "commands": "asks", "outsideReads": "asks",
             "userSettings": "ignored", "exact": true, "note": "…"}}]}
```

`auth.state` is `ok`, `required` or `unknown`. A provider with an `unavailableReason` cannot be chosen;
one that needs a login can, and its turns fail until the user runs `loginCommand` in a terminal.

`safety` describes the approval profile of the running process:

| Value | Meaning |
|---|---|
| `asks` | Every such action arrives as a permission request first |
| `partly` | Some do; `note` says which do not |
| `agent_decides` | The agent's own rules decide, and the CLI only sees what it chooses to ask |

`userSettings` says whether the user's own rules, hooks and MCP servers for that agent are
`ignored` or `applied`. Show `agent_decides` and `partly` to the user.

## Skills

Opt in with `"skills": 1`. A skill is a set of instructions for one kind of work (review, BOM, power
budget). Some come with CopperPilot, others from the project's `.copperpilot/skills/`.

**`_copperpilot/skills/list`** `{sessionId, refresh?: bool}`:

```json
{"skills": [{"id": "review", "slash": "/review", "title": "Review", "description": "…",
             "source": "builtin"}],
 "complete": true, "diagnostics": ["Incomplete local skill: foo"]}
```

- `source` is `builtin` or `workspace`. Instructions are never included: the
  description of a project skill is its `## Objective`, else the `description` of its frontmatter, else a
  fixed text.
- `slash` is `null` when the CLI has a command of that name: choose such a skill by `id`.
- `complete` is `false` when CopperPilot could not be reached and only the project's skills are listed.
- The list is kept for ten minutes, and read again when the project's skills change or on `refresh`.

`available_commands_update` lists them too, with the id in `_meta.copperpilot.skill`. It is sent before
the first turn and again when the commands changed.

**Use a skill for one turn** with `session/prompt` `_meta: {"copperpilot": {"skill": "review"}}`, or by
starting the first text block with its slash command. With the `_meta` form the text may be empty and is
sent as it is, even if it looks like a command. Errors: `unknown_skill`; `skill_unavailable` (a project
skill needs CopperPilot to be reachable); `skill_in_plan_mode` (CopperPilot does not use skills in Plan
mode, local agents do). A slash command that is neither a command nor a skill is an ordinary message.

`/resume` keeps the skill of the turn it resumes, unless the process was restarted in between. A prompt
with a skill is always a new request: "continue" or "/resume" as its text resumes nothing.

## Events

Opt in with `"events": 1`. ACP has no update for "the service is busy" or "a plan is ready", so the CLI
writes such lines into the chat as text. With the opt-in they come as events instead, and the chat holds
only what the agent wrote. An event rides on a `session_info_update` that changes nothing else:

```json
{"sessionUpdate": "session_info_update",
 "_meta": {"copperpilot": {"event": {"type": "status", "state": "high_demand", "title": "…"}}}}
```

Ignore types and states you do not know.

| `type` | Fields |
|---|---|
| `status` | `state`, `title` (text for people), and where known `attempt`, `maxAttempts`, `retryInSeconds`, `model`, `reason` |
| `background` | `processes`: every command that goes on in the background now, `[{id, command, description, pid, status, exitCode, durationSeconds}]`. `status` is `running`, `completed` or `killed`. An empty list means none are left. With this opt-in, commands of a local agent's CopperPilot tools are in the list too, and `session/load` of an open chat keeps the list. `session/cancel` ends every command in it, also when no turn runs. `session/close` ends only those of the CopperPilot agent, as without the opt-in: the others go on and no event tells of them. Add `commands` when they must end with the chat |
| `answer_preview` | `text`: the next piece of the answer while it is written, spaces and line breaks included. Show the pieces of a turn joined, and put the message in their place when it comes (next section) |
| `plan` | A proposed plan: `planId`, `name`, `overview`, `status`, `sha256`, `todos` (`[{id, content, status}]`), `body` |
| `handoff` | The chat went to another agent: `from`, `to` (`{provider, model, effort}`), `reason` (`provider_changed`, `options_changed`, `restarted`), and `items`, `omitted` (how much of the chat it was given; `null` for CopperPilot, which reads the saved chat). `session/load` replays it after the user message it belongs to |

| `state` | Meaning |
|---|---|
| `working` | What the agent or the CLI is doing now |
| `high_demand`, `recovered` | The model is at capacity and the turn waits; it goes on |
| `reconnecting`, `resuming` | The connection is being made again; the turn goes on where it was |
| `paused` | The CLI stopped trying. `/resume` picks the turn up |
| `compacting`, `compacted`, `compaction_failed` | Older messages are being summarized |
| `model_changed` | Another model answers: `model` |
| `mode_changed` | The agent switched the chat's mode; a `current_mode_update` follows when the turn ends |

Commands the user typed, such as `/compact`, are still answered in the chat.

**Todos** use the standard `plan` update. With the opt-in it is also sent with empty `entries` when
the list is cleared or a new plan has none left, and `_meta.copperpilot.source` is `todos` or
`plan_file`. A plan file bigger than 256 KiB sends its todos but no `plan` event.

**Accept a plan** with `session/prompt`
`_meta: {"copperpilot": {"acceptPlan": {"planId": "…", "sha256": "…"}}}`. The chat goes to Agent mode
(`current_mode_update`), and that one turn has the plan attached; the text may be empty. If the file changed since the event, the prompt fails with
`plan_changed`, and with `unknown_plan` if it is gone or bigger than 256 KiB. It cannot be combined
with `skill`. It is always a new request: "continue" or "/resume" as its text resumes nothing. To
reject a plan, do nothing. The CLI does not edit the plan file.

## Updates, questions and commands

- **Questions** use `elicitation/create` when the client advertises `elicitation.form`, else a
  permission request whose `toolCallId` starts with `question-`. These carry no `permission`
  metadata: never auto-answer them. They are skipped after 100 seconds.
- **Updates**: `user_message_chunk` (replay), `agent_message_chunk`, `agent_thought_chunk`,
  `tool_call`, `tool_call_update`, `plan`, `usage_update`, `current_mode_update`, `session_info_update`,
  `config_option_update`, `available_commands_update`. Tool output is shortened to 4,000 characters
  and long strings in raw input and output to 2,000.
- **The answer** is Markdown, as the agent wrote it, except for simple HTML outside code: `<b>`,
  `<strong>`, `<i>`, `<em>`, `<br>`, `<a href>` and `<table>` come as their Markdown. Anything else
  stays as it is: `&lt;`, a `<br>` in a row of a Markdown table, other tags, tags that are not closed,
  and a `<table>` with blank lines in it. So the answer may still contain HTML: do not run it. It comes
  as `agent_message_chunk` when it is complete. Before that, pieces of it come as `answer_preview`
  events, or as thoughts without the `events` opt-in, converted the same way. From its first tag or `&`
  on, a paragraph, list or table waits until it is complete. They are only a preview: the message
  counts, and only the message is saved. `session/load` sends the same text. However a turn ends (also
  stopped, failed or cut off), what came of the answer is sent first, and an unfinished end of it as it
  was written, tags included. If a turn is resumed and the service repeats what it said before, you do
  not get that again.
- **Tools that run at CopperPilot** (net lists, component data, rule checks) each come as one finished
  `tool_call`: the id starts with `panel-`, the title says what was looked up, and the content is the
  output as Markdown, at most 4,000 characters. Their output is never in a message or a thought. They
  come as soon as the tool is done; the complete answer may change one with a `tool_call_update` of the
  same id, or bring one that is new. `session/load` sends them with the same ids, in the order they
  came, before the message of their turn. That includes those that only came while the turn was
  running, for example because it failed. Those of a turn that was stopped are not saved, nor is its
  message. In turns saved by CLI 1.0.10 or older the output is still part of the message.
- **Billing** of a prompt is in its result under `_meta.copperpilot.usage`.
- **Commands**: `/effort`, `/usage`, `/compact`, `/context`, `/resume`.

## Errors

| Code | When |
|---|---|
| `-32000` | Login required |
| `-32002` | Chat not found |
| `-32003` | A usage limit; `data.class` is `usage_limit`, with `blockReason`, `resetAt`, `retryable` |
| `-32600` | Not now: a turn is running |
| `-32602` | Bad parameter |
| `-32603` | The turn failed |

`data.details` is text for people. `data.code`, when present, is one of `session_busy`, `not_owner`,
`account_unknown`, `wrong_cwd`, `invalid_project_path`, `unknown_provider`, `provider_unavailable`,
`unknown_model`, `unknown_effort`, `unknown_skill`, `skill_unavailable`, `skill_in_plan_mode`,
`unknown_plan` or `plan_changed`.
