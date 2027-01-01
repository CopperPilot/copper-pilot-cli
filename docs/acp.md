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
    "sessions": {"version": 1}
  }}
}}
```

Features that change what an existing client sees wait until the client asks for them:

```json
{"clientCapabilities": {"_meta": {"copperpilot": {"sessions": 1}}}}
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

Closing stdin ends the process.

## Strict approvals

Start with `--approval manual` and check `approval.profile == "manual"`. Then:

1. Every write, edit, delete and shell command the CLI mediates sends `session/request_permission`
   before it runs, inside the project too. So does a read outside the project (KiCad library files;
   any other mediated path outside the project is refused without asking).
2. Options are `allow` (`allow_once`) and `reject` (`reject_once`). There is no session option, and
   any answer that was not offered counts as reject.
3. One answer covers one call. Nothing is remembered.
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
| `provider` | Who asks: `copperpilot`, or `unknown` for a local agent's own action |
| `requestId` | Unique per question. Key your pending approvals by it: `toolCallId` can repeat |
| `action` | `write`, `edit`, `delete`, `execute`, `read` or `other` (a tool of the provider's own, for example one of its MCP tools) |
| `exact` | `true`: what is shown is exactly what runs. `false`: an external ACP agent described its own action and the CLI cannot check it. Never auto-allow `exact: false` |
| `command` | The whole command for `execute`, else `null`. Decide on this, not on `title` |
| `paths[].access` | `read`, `write` or `delete` |
| `paths[].state` | `file`, `directory`, `missing` or `other`. Deleting a directory is recursive |
| `outsideWorkspace` | Why it reaches outside the project, else `null`. For a command this is a heuristic over its words: `null` is not proof |
| `rawInputClipped` | `rawInput` is for display and long strings in it are shortened (never `command`). `argumentsSha256` covers the full arguments |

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
  Where a tool result would carry them, updates, the saved chat and handoffs say `[CopperPilot
  instructions not shown]` instead. So does `rawInput` of a tool call or a permission request (then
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
`_meta.copperpilot {createdAt, owner, project, loaded, busy, unfinishedTurn}`. `project` holds the
files the client named. `unfinishedTurn` is a hint here; `session/load` has the final word. `cwd`
filters on the folder of the chat's last turn.

**One turn per chat.** While a turn runs, a second `session/prompt` and a `session/delete` of that
chat are refused with `session_busy`; with the opt-in so is `session/load`. This holds across
processes: two editor windows with a CLI each, the terminal app and `copper-pilot -r`. The turn that
comes second is the one refused, before anything of it is saved or sent. `busy` in `session/list`
covers other processes too. If the other process dies, the chat is free again at once. Where the CLI
cannot make its lock files (a read-only folder, some network drives) only turns of the same process
are kept apart.

**`session/delete`** `{sessionId}` removes the chat and its journal. It is refused while a turn runs.
Deleting a chat that does not exist succeeds, with `_meta.copperpilot.deleted: false`.

**`session/close`** `{sessionId}` cancels a running turn, stops the chat's background commands and
its provider process, and forgets the session in this process. The saved chat stays.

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

## Updates, questions and commands

- **Questions** use `elicitation/create` when the client advertises `elicitation.form`, else a
  permission request whose `toolCallId` starts with `question-`. These carry no `permission`
  metadata: never auto-answer them. They are skipped after 100 seconds.
- **Updates**: `user_message_chunk` (replay), `agent_message_chunk`, `agent_thought_chunk`,
  `tool_call`, `tool_call_update`, `plan`, `usage_update`, `current_mode_update`,
  `config_option_update`, `available_commands_update`. Tool output is shortened to 4,000 characters
  and long strings in raw input and output to 2,000.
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
`account_unknown`, `wrong_cwd` or `invalid_project_path`.
