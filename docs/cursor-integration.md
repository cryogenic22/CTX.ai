# Cursor integration

Facts below are taken from Cursor's public docs at cursor.com/docs, fetched
2026-11-28. Each fact names the page it comes from. Where a page does not
say something, this file says that. Nothing here is inferred from a local
install or from a third-party write-up.

## Hooks Cursor offers

Source: [Hooks](https://cursor.com/docs/hooks).

Hooks are spawned processes. They read JSON on stdin and write JSON on
stdout. Project hooks live in `.cursor/hooks.json` at the repository root
and run from the project root. User hooks live in `~/.cursor/hooks.json`.
Enterprise, team, project, and user configs all run. Priority is Enterprise,
then Team, then Project, then User. Plugin hooks run after those.

A project file looks like this (the docs' own shape):

```json
{
  "version": 1,
  "hooks": {
    "sessionStart": [{ "command": ".cursor/hooks/session-init.sh" }],
    "sessionEnd": [{ "command": ".cursor/hooks/audit.sh" }],
    "preCompact": [{ "command": ".cursor/hooks/audit.sh" }],
    "stop": [{ "command": ".cursor/hooks/audit.sh" }]
  }
}
```

The `command` value is a shell string, an absolute path, or a path relative
to the project root for project hooks. Exit code 0 uses the JSON output.
Exit code 2 blocks the action. Any other exit code fails open unless the
hook sets `failClosed: true`.

Cursor watches `hooks.json` and reloads it on save. The troubleshooting
section says to restart Cursor if a save does not load the hooks.

### Agent event names

The same page lists these Agent (Agent Chat) hooks:

- `sessionStart`, `sessionEnd`
- `preToolUse`, `postToolUse`, `postToolUseFailure`
- `subagentStart`, `subagentStop`
- `beforeShellExecution`, `afterShellExecution`
- `beforeMCPExecution`, `afterMCPExecution`
- `beforeReadFile`, `afterFileEdit`
- `beforeSubmitPrompt`
- `preCompact`
- `stop`
- `afterAgentResponse`, `afterAgentThought`

Tab hooks, which are not agent-session hooks: `beforeTabFileRead`,
`afterTabFileEdit`.

App lifecycle, outside any agent session: `workspaceOpen`.

There is no event named `beforeFileEdit`. The file-edit pair the docs
name is `beforeReadFile` and `afterFileEdit`.

### sessionStart

Source: [Hooks, sessionStart](https://cursor.com/docs/hooks#sessionstart).

`sessionStart` runs when a new composer conversation is created. The docs
say it is fire-and-forget: the agent loop does not wait for or enforce a
blocking response. The same paragraph says to use it to set session
environment variables or inject additional context. The output schema
includes:

- `env`: environment variables for later hook executions in that session
- `additional_context`: additional context added to the conversation's
  initial system context

The schema also accepts `continue` and `user_message`, and the docs say
current callers do not enforce them. Session creation is not blocked when
`continue` is false.

Input fields documented for this hook: `session_id` (same as
`conversation_id`), `is_background_agent`, and optional `composer_mode`
(`agent`, `ask`, or `edit`).

The docs do not say how long Cursor waits for a fire-and-forget
`sessionStart` before it stops applying `additional_context`.

### sessionEnd

Source: [Hooks, sessionEnd](https://cursor.com/docs/hooks#sessionend).

`sessionEnd` runs when a composer conversation ends. It is fire-and-forget.
The docs say the response is logged and not used. Documented `reason`
values: `completed`, `aborted`, `error`, `window_close`, `user_close`.

### stop

Source: [Hooks, stop](https://cursor.com/docs/hooks#stop).

`stop` runs when the agent loop ends. Optional output `followup_message`
is submitted as the next user message. `loop_count` starts at 0. The
default automatic follow-up cap is 5 per script (`loop_limit`).

### preCompact

Source: [Hooks, preCompact](https://cursor.com/docs/hooks#precompact).

`preCompact` runs before context-window compaction. The docs say it is
observational: it cannot block or modify compaction. Optional output is
`user_message`, shown to the user when compaction occurs. Documented
`trigger` values: `auto` and `manual`.

### Where hooks do and do not run

Source: [Hooks, Cloud agent support](https://cursor.com/docs/hooks#cloud-agent-support).

Cloud agents load command hooks from the repo's `.cursor/hooks.json`.
They do not load `~/.cursor/hooks.json`. They do not run prompt-based
hooks.

Cloud agents run `preCompact` and `stop` (both listed as supported).
They also run the shell, read, edit, tool, subagent, `beforeSubmitPrompt`,
`afterAgentResponse`, and `afterAgentThought` hooks.

Cloud agents do not run `sessionStart`. The documented reason: cloud
agents can still start in a read-only environment, hooks do not load
there, and a cloud `sessionStart` would fire after the first write
rather than at true session start. The docs mark this as deferred.

Cloud agents do not run `sessionEnd`. The documented reason: `sessionEnd`
is tied to the IDE session, and cloud agents have no editor-lifetime
session boundary.

Source: [Hooks, configuration sources](https://cursor.com/docs/hooks#configuration-sources)
and the self-hosted paragraph on that page. Self-hosted pool workers run
project command hooks, and `sessionStart` and `sessionEnd` fire when a
session claims the worker and when that claim is released.

Every hook input includes `transcript_path` (string or null), described
as the path to the main conversation transcript file, null when
transcripts are disabled. `workspaceOpen` omits it.
Source: [Hooks, common schema](https://cursor.com/docs/hooks#common-schema).

Hook processes also receive `CURSOR_PROJECT_DIR` (always), `CURSOR_VERSION`
(always), `CURSOR_TRANSCRIPT_PATH` when transcripts are enabled, and
`CLAUDE_PROJECT_DIR` as an alias of the project directory.
Source: [Hooks, environment variables](https://cursor.com/docs/hooks#environment-variables).

### Claude Code hooks inside Cursor

Source: [Third Party Hooks](https://cursor.com/docs/reference/third-party-hooks).

When third-party imports are enabled (the docs say the setting is on by
default), Cursor loads `.claude/settings.json` hooks and maps names:

| Claude Code | Cursor |
| --- | --- |
| `SessionStart` | `sessionStart` |
| `SessionEnd` | `sessionEnd` |
| `PreCompact` | `preCompact` |
| `Stop` | `stop` |

The same page says Cursor accepts Claude's nested `hookSpecificOutput`
responses. The response examples on that page cover `PreToolUse` and
`Stop` / `SubagentStop`. They do not document a mapping from Claude's
`SessionStart` `additionalContext` field to Cursor's `additional_context`.
The hooks reference is the page that names `additional_context` as the
`sessionStart` output field.

## Where transcripts live, and their format

### What the docs say about location

- Hook input `transcript_path`, and `CURSOR_TRANSCRIPT_PATH`, are the
  path to the conversation transcript file. They are absent or null when
  transcripts are disabled.
  Sources: [Hooks, common schema](https://cursor.com/docs/hooks#common-schema),
  [Hooks, environment variables](https://cursor.com/docs/hooks#environment-variables).
- IDE release notes for 3.24 say every hook gets the `.jsonl` transcript
  in `transcript_path` when one exists, and `CURSOR_TRANSCRIPT_PATH`
  matches it.
  Source: [Cursor IDE release notes, 3.24](https://cursor.com/docs/release-notes/ide).
- CLI changelog v2026.10.17 says subagent transcripts are saved inside
  the parent conversation's folder, under
  `agent-transcripts/<parent>/subagents/`. Hooks that run inside a
  subagent receive that file as `transcript_path` and
  `CURSOR_TRANSCRIPT_PATH`.
  Source: [CLI changelog, v2026.10.17](https://cursor.com/docs/cli/changelog).
- CLI changelog, January 2026, says transcripts persist to disk for
  tooling and hooks. It does not give a directory.
  Source: [CLI changelog, January 2026](https://cursor.com/docs/cli/changelog).
- `subagentStop` input includes `agent_transcript_path`, the subagent's
  own transcript, separate from the parent conversation. The example
  value is a placeholder path ending in `transcript.txt`. The changelog
  entry above is the one that says the saved subagent file is the
  `.jsonl` path passed as `transcript_path`.
  Source: [Hooks, subagentStop](https://cursor.com/docs/hooks#subagentstop).

cursor.com/docs does not publish an absolute directory for the parent
transcript (no home-directory layout, no workspace-slug rule). The
relative subagent layout `agent-transcripts/<parent>/subagents/` is the
directory fragment the changelog states. Cloud agent conversation state
is described as Cursor-managed backend storage, not a local path.
Source: [Cloud Agents, security overview](https://cursor.com/docs/cloud-agent/security).

### What the docs say about format

Two formats are specified. The line schema of the hook `.jsonl` file,
beyond the statements below, is not.

1. Headless CLI transcripts. The February 2026 CLI changelog says
   headless transcripts write Claude Code-compatible JSONL.
   Source: [CLI changelog, February 2026](https://cursor.com/docs/cli/changelog).
   The changelog does not paste the JSONL keys. In this repo, Claude
   Code compatibility means the existing `claude-code` adapter: objects
   with `type` of `user` or `assistant` and a `message`. A headless file
   that is only those objects continues to auto-detect as `claude-code`.
   The events are the same ones the parser already consumes.

2. SDK stream events, if a caller saves `run.stream()` output as JSONL.
   Source: [TypeScript SDK, stream events](https://cursor.com/docs/sdk/typescript).
   Discriminate on `type`. Documented conversation types used here:

   - `user`: `message.content` is an array of text blocks (`type` `text`,
     `text` string).
   - `assistant`: `message.content` is text blocks and `tool_use` blocks
     (`type` `tool_use`, `id`, `name`, `input`).
   - `tool_call`: `call_id`, `name`, `status` (`running`, `completed`, or
     `error`), optional `args`, optional `result`. The docs say the event
     is emitted at start with `args` and again on completion with
     `result`. The envelope is stable. `args` and `result` are not stable.
   - `thinking`: `text`. This adapter does not bank it. It is reasoning
     content, not a user or assistant message in the stream table.
   - `turn-ended`: optional token-usage object. No message text. Skipped.
   - `system`, `status`, `task`, `request`, `usage`: no conversation text
     this parser banks. Skipped.

   The same page documents `InteractionUpdate` deltas (`text-delta`,
   `tool-call-started`, and others). Those are partial streams. This
   adapter does not assemble them. A file that contains only deltas does
   not match the cursor signature and fails loud, same as any
   unrecognized transcript.

The docs do not say that the hook `.jsonl` file is the SDK stream. They
say headless transcripts are Claude Code-compatible JSONL, and that hooks
receive a `.jsonl` path. If a hook file is neither Claude Code-compatible
JSONL nor the SDK shapes above, `ctxpack checkpoint` refuses it
(`TranscriptFormatError`) rather than guessing a third schema.

cursor.com/docs does not specify `ToolUseBlock.id` and `tool_call.call_id`
as one identifier. The adapter keeps assistant `tool_use` blocks and also
maps `tool_call` events. A file that contains both for one invocation
banks both. Running and completed `tool_call` rows that share a `call_id`
are one invocation, which the stream-events page does say.

## Rules Cursor loads

Source: [Rules](https://cursor.com/docs/rules).

Project rules are `.cursor/rules/*.mdc` files with frontmatter. A plain
`.md` file in that directory is ignored. `alwaysApply: true` includes the
rule in every chat. The rule body is what Agent receives. An `@` file
mention is not inlined. The docs say to put anything that must always be
in context directly in the rule body.

The CLI reads `AGENTS.md` and `CLAUDE.md` at the project root as well as
`.cursor/rules`.
Source: [Using Agent in CLI, Rules](https://cursor.com/docs/cli/using).

Cloud agents read repo rules in `.cursor/rules/*.mdc`.
Source: [Cloud agent best practices](https://cursor.com/docs/cloud-agent/best-practices).

User home config, including `~/.cursor/hooks.json`, is not available to
cloud agents.
Source: [Hooks, configuration sources](https://cursor.com/docs/hooks#configuration-sources).

## What ctxpack does

Cursor IDE, the Cursor CLI, and self-hosted workers are supported through
`.cursor/hooks.json`. `sessionStart` prints the brief. `preCompact`,
`stop`, and `sessionEnd` checkpoint.

Cursor cloud agents are partial. `preCompact` and `stop` checkpoint when
`transcript_path` (or `CURSOR_TRANSCRIPT_PATH`) names a file the adapter
can read. Cloud agents do not run `sessionStart`, so there is no automatic
brief at the start of a cloud agent session. The orchestrator prepends
`ctxpack prompt-wrap` on launch and on every later reply. The protocol
is [`docs/orchestrator.md`](orchestrator.md).

That brief is the same text as `ctxpack brief`, Claude Code session start,
and MCP `ctx/brief`. It includes a code map of touched Python and
TypeScript files when the code extra is installed and the ledger names
files the parser can read. The default floor is 0.1 of the budget
(10 percent) and the default cap is 0.2 (20 percent). `--no-code-map`
omits the map. Open constraints and decisions are not dropped to fund it.

`ctxpack install --harness cursor` (and `ctxpack install-hooks --harness
cursor`) merges four command hooks into `.cursor/hooks.json`:

| Cursor event | ctxpack command | Action |
| --- | --- | --- |
| `sessionStart` | `hook session-start --harness cursor` | Print `additional_context` with the startup brief. Also write the same brief into `.cursor/rules/ctxpack-brief.mdc`. |
| `sessionEnd` | `hook session-end --harness cursor` | Checkpoint the transcript, then refresh that rule from the ledger. |
| `preCompact` | `hook pre-compact --harness cursor` | Checkpoint, then refresh the rule. Compaction itself is unchanged. The hook cannot modify it. |
| `stop` | `hook stop --harness cursor` | Debounced checkpoint (same stop debounce as Claude Code), then refresh the rule. The hook does not return `followup_message`. The debounce counts JSONL objects whose `type` is `user` or `assistant`, which covers Claude Code-compatible lines and SDK user and assistant events. |

The merge removes earlier ctxpack commands (a command that runs
`ctxpack hook <event>` or `-m ctxpack.cli.main hook <event>`) and leaves
every other hook, including one that only mentions those words. A kept hook
with `ctxpack` directly followed by `hook` in its text is printed, in case it
is a call the merge did not know. A removed command that may also do other
work is printed too, with the limits given in
[the onboarding guide](session-memory-onboarding.md#committed-config---portable).
A second install rewrites the same bytes. A file that is not a JSON object,
or an event value that is not a list, is left untouched and the command
exits 1.

`ctxpack install --harness cursor --uninstall` removes those ctxpack
commands and deletes `ctxpack-brief.mdc` when the only body left is the
ctxpack block. It does not delete a `.gitignore` line.

`ctxpack install --harness claude` and `ctxpack install-hooks` with no
`--harness` still write `.claude/settings.json` only. Claude Code hook
stdout stays `hookSpecificOutput.additionalContext`. The cursor harness
prints `additional_context` and does not print the Claude wrapper, because
the third-party hooks page does not document that wrapper for
`sessionStart`.

Relative ledger paths are anchored to `workspace_roots[0]`, then
`CURSOR_PROJECT_DIR`, for `--harness cursor` only. The transcript path is
`transcript_path`, then `CURSOR_TRANSCRIPT_PATH`, for that harness only.
The session id is `session_id`, then `conversation_id`. Multi-root
workspaces use the first root only. The docs say a workspace normally has
one root.

### Supported, fallback, and impossible

Supported on the IDE, the CLI, and self-hosted workers, because those
surfaces run `sessionStart` and the hooks reference defines
`additional_context`:

- Session start injects the brief by printing `additional_context`.
- `sessionEnd` and debounced `stop` checkpoint.
- `preCompact` checkpoints. It does not change the summary Cursor builds.

Supported on cloud agents:

- `preCompact` and `stop` checkpoint, because the cloud-agent table lists
  both as supported. They need `transcript_path` (or
  `CURSOR_TRANSCRIPT_PATH`) to point at a file this adapter can read.

Fallback, used because cloud agents do not run `sessionStart`:

- After a cursor-harness session start, checkpoint, or stop that produced
  a brief, ctxpack writes `.cursor/rules/ctxpack-brief.mdc` with
  `alwaysApply: true` and the brief in the rule body. That is the
  documented way to put text in every chat. The file is listed in
  `.gitignore` on install because the brief is ledger text and
  `.cursor/rules` is a normal version-controlled directory. A gitignored
  file is not in a fresh clone.

Impossible with the mechanisms the docs describe today:

- Cloud agents do not run `sessionStart`, so they do not receive
  `additional_context` at session start. A gitignored rule written on a
  developer machine is not in the cloud VM's clone. Committing the brief
  would put ledger text in git. This installer does not do that.
- `preCompact` cannot supply the summary or stop compaction. The docs say
  the hook is observational.
- `sessionEnd` does not run for a cloud agent chat.
- There is no documented hook that injects context at the start of a cloud
  agent session.
- The parent transcript's absolute directory, and any JSONL record shape
  other than Claude Code-compatible JSONL and the SDK stream events, are
  not published. Those files fail loud.
