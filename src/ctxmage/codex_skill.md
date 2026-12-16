---
name: ctxmage
description: Use the project's context map (ctxmage) of earlier work, shared with Claude Code. Use it to recall exact details from earlier sessions (numbers, errors, decisions, reasons) before asking the user, when a context-map restore says a detail is missing, and when the user asks to show, focus, reset, or get stats or savings for the context map.
---

# ctxmage: the project's context map

A background hook folds every turn (from Codex and from Claude Code) into a map of goals, decisions, findings, tasks, questions and files, stored in `<project>/.ctxmage/`. Run the CLI from the project root.@CTXMAGE_HOWTO@

| User wants | Run | Then |
|---|---|---|
| a detail from earlier work | `$CTX recall "<query>"` | Answer from the nodes and excerpts; say so if they don't cover it. |
| one node's evidence | `$CTX node <id>` | |
| to see the map | `$CTX show` | Reply with a short note on its shape (main branches, open tasks); don't repeat the outline. |
| to focus the next restore | `$CTX focus "<topic>"` (no topic clears it) | Confirm in one line. |
| to reset a long thread to the map | `$CTX reset "<optional focus>"` | Relay the message in one or two lines and tell them to start a new Codex thread in this workspace now; it opens with the map. Do nothing else. |
| token stats | `$CTX stats` | Show the output as-is in a code block. |
| to update ctxmage | `$CTX update` | Show the last lines as-is. If hook review is needed in VS Code, direct the user to the Settings gear in the Codex panel, then Hooks → Trust on each changed ctxmage hook. |
| savings | `$CTX savings` | Show it as-is in a code block, then one line naming the biggest saving. |

Recall makes no model call and is read-only apart from its cache in `.ctxmage/`. Prefer it over asking the user when the answer may be in earlier work.
