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
  "_meta": {"copperpilot": {
    "contract": 1,
    "approval": {"version": 1, "profile": "manual", "sessionGrants": false,
                 "maxCommandBytes": 65536, "maxArgumentBytes": 262144, "maxPaths": 200,
                 "timeoutSeconds": 540},
    "privacy": {"version": 1, "agentUsageReports": true}
  }}
}}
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
  `[CopperPilot instructions not shown]` instead. So does `rawInput` of a tool call or a permission
  request (then `rawInputClipped` is `true` and `argumentsSha256` still covers the real content). A
  command or path that contains them cannot be shown whole, so it is refused. They are recognised by their
  letters and digits alone: a short instruction (up to 80 letters) when all of it is there, a longer
  one by any 320 letters in a row. An instruction of fewer than 12 letters or 3 words ("Ground
  first") is recognised only on its own, not inside a longer text, because ordinary commands contain
  such words. This is no barrier against an agent that rewords or splits them up. What the agent writes in its
  own words, and what it keeps in its own files, is not filtered.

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

`data.details` is text for people.
