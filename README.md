# ephor — coding-agent session orchestrator for Linux and macOS

[![CI](https://github.com/BradBissell/ephor/actions/workflows/ci.yml/badge.svg)](https://github.com/BradBissell/ephor/actions/workflows/ci.yml)
[![License: MIT](https://img.shields.io/badge/license-MIT-blue.svg)](LICENSE)
[![Python 3.11+](https://img.shields.io/badge/python-3.11%2B-blue.svg)](https://www.python.org/downloads/)

A tmux-native TUI for Linux and macOS that watches every terminal
coding-agent session you have running — **Claude Code, Gemini CLI,
Antigravity CLI, Codex CLI, Grok CLI, and OpenCode** — and tells you, at a
glance, which ones need your attention, which are still working, and which
went idle.

> `ephor` (Greek *ἔφορος*, "overseer") began as `cco`, a Claude-Code-only
> dashboard. It now speaks the hook protocol of five coding agents that
> share Claude Code's stdin-JSON hook model, plus OpenCode via a plugin.

## Supported agents

| Agent | Settings file | How ephor hooks in |
|---|---|---|
| **Claude Code** | `~/.claude/settings.json` | `hooks` object, command + stdin JSON |
| **Gemini CLI** | `~/.gemini/settings.json` | same `hooks` shape (`Before*`/`After*` events) |
| **Antigravity CLI** (Google `agy`) | `~/.gemini/config/hooks.json` | dedicated hooks file keyed by a named hook group; `PreInvocation`/`PreToolUse`/`PostToolUse`/`Stop` events |
| **Codex CLI** | `~/.codex/hooks.json` | dedicated hooks file, command + stdin JSON |
| **Grok** (xAI Grok Build) | `~/.grok/hooks/ephor.json` | JSON hooks file; camelCase/snake_case dialect |
| **OpenCode** | `~/.config/opencode/plugins/ephor.js` | bundled JS plugin → shells out to the handler |

The first five share the stdin-JSON hook model, so one shell handler serves
them all — it understands each agent's event-name and field-name dialect and
records which agent a session belongs to. Antigravity (the Gemini CLI
successor; its binary is `agy`, not `antigravity`) uses the same stdin JSON but
keys its hooks file by a named group rather than a top-level `hooks` object, so
its config lands at `~/.gemini/config/hooks.json` (the shared config root agy's
backend reads; the legacy `~/.gemini/antigravity-cli/hooks.json` is only loaded
by the TUI). OpenCode has no
shell hooks, so `ephor init --provider opencode` installs a tiny JS **plugin**
that translates OpenCode's bus events and pipes them into the *same* handler —
so every agent funnels through one state writer.

<img width="2806" height="1972" alt="image" src="https://github.com/user-attachments/assets/50f4b678-2da8-4ee1-b52e-3d148ce4ae7c" />


Or use it side by side with the active tmux session:
<img width="3838" height="2136" alt="image" src="https://github.com/user-attachments/assets/0f59b339-95e0-4189-8068-57bc53d1cdfd" />


## Why

Running 10+ coding-agent sessions in parallel is normal now — often a
mix of Claude Code, Gemini, Codex, and Grok. tmux shows you all of them,
but tmux can't tell you that session 7 is blocked on a permission prompt
while the other nine are still working. `ephor` solves exactly that — and
presses Enter to jump to the right tmux window.

## Install

`ephor-orchestrator` is not on PyPI yet (the bare name `ephor` is taken by an
unrelated project). Install from GitHub with the TUI extra:

```bash
# pipx
pipx install 'ephor-orchestrator[tui] @ git+https://github.com/BradBissell/ephor'

# or uv
uv tool install 'ephor-orchestrator[tui] @ git+https://github.com/BradBissell/ephor'

ephor init --provider all   # installs hooks into every agent you use
ephor                       # launches the TUI dashboard (alias: ephor tui)
```

Without `[tui]` you still get `ephor list` / `init` / `doctor`; the dashboard
needs Textual, which the extra pulls in.

Editable checkout (for hacking on ephor itself):

```bash
cd /path/to/ephor
pipx install --editable '.[tui]'
# or: uv tool install --editable '.[tui]'
```

## Quickstart

1. **`ephor init [--provider <agent>|all]`** — registers ephor's hook in
   the agent's settings file (`--provider` defaults to `claude`; pass
   `gemini`, `agy`, `codex`, `grok`, `opencode`, or `all`). The original
   settings file is backed up; `ephor uninstall --provider <agent>` cleanly
   removes them.
2. **`ephor`** (or `ephor tui`) — opens the TUI. Use `j`/`k` or arrow keys to navigate,
   `/` to filter, `Enter` to jump to a session's tmux pane, `x` to
   kill, `o` (or a click on the Jira key) to open that session's pull
   request, `p` to pin a ticket to the selected session, `?` for the full
   keymap.
### The Jira column

The tail of each row is the session's Jira key. The best way to get it
right is not to guess at all: export `EPHOR_TICKET=DR-8222` before
launching the agent and the hook records it, which beats every heuristic
below and survives branch switches, sessions sitting on `main`, and
shared checkouts. Failing that, press `p` on a row and type the key —
pins are stored by session id and persist across restarts.

When neither is set, ephor harvests from whichever signal the session
actually offers, in this order of trust:

| Signal | Why it ranks there |
|---|---|
| git branch at the session's cwd | the worktree-per-ticket case |
| the branch's upstream | rescues a detached HEAD, and a local `work` branch pushed as `origin/DR-8222-x` |
| path, from cwd up to the **worktree root** | `~/projects/work/aim-myt/DR-8222`; stopping at the root keeps an unrelated `~/DR-100-scratch/` ancestor from claiming the session |
| the branch's own commit subjects and bodies | catches `fix/some-descriptive-name` whose commits say `feat(DR-8222): …` |
| the pull request's title, body and head ref | free — `gh` was already called for the link |
| tmux window label | set by a start-work flow, but a label a human can rename |
| the latest user prompt | "implement DR-8222" is how most of these start |
| the LLM summary | generated text, and partly circular — it is last for a reason |

The first six are facts; the last three are readings of prose, and a key
that came from one of those is drawn amber and italic rather than green,
so a lucky regex hit never looks like a branch name. Well-known
lookalikes (`UTF-8`, `SHA-256`, `ISO-8601`, …) are never mistaken for
keys — and setting `EPHOR_TICKET_PROJECTS=DR,ABC` replaces that denylist
with an allowlist of your own project prefixes, which is strictly more
precise.

The key is a link. ephor resolves the session's pull request in the
background with `gh` — first the PR whose head is the checked-out branch,
then a repo search for the ticket — and once found the key is underlined
and clicking it (or pressing `o` on the row) opens the PR in your
browser. Color tracks PR state: green open, purple merged, red closed. A
plain green key means "ticket known, no PR yet"; press `o` anyway and
ephor looks it up on the spot.

A session that outlives its answers re-harvests on its own: a "no PR
yet" is re-probed every 90s, so a branch you push mid-session gains its
link without a restart. PRs are cached per checkout *branch*, so
switching branches in a shared checkout gets a fresh lookup rather than
the previous branch's review. Resolved PRs are held for an hour — press `r` to
force the issue. That drops every memoized ticket *and* PR and re-runs
`git` and `gh` from scratch for every visible session, which is what you
want after switching a session's branch or merging its PR. Pressing `o`
on a session with no PR always re-probes that one session, so the
push-then-press-again loop works.

Requires `gh` installed and authenticated. Without it the column still
shows tickets — it just never gains links.

### The work column

Right of the ticket sits what the ticket's pull request is actually doing:

```
DR-8222  #143 v?    CI green, waiting on a reviewer
DR-8231  #147 x     CI failing — and the session went IDLE twenty minutes ago
DR-8199  #139 v!    reviewer asked for changes
DR-8150  #131 v>    branch no longer merges cleanly
DR-8101  #128 v+~   approved and merged, but the ticket still says In Progress
```

`v`/`x`/`~` is the rolled-up CI verdict, `+`/`!`/`?` the review verdict,
`>` a merge conflict, and a trailing `~` means the ticket and its PR have
drifted apart. All of it comes from the same `gh` round trip that already
resolved the link — `statusCheckRollup`, `reviewDecision`,
`mergeStateStatus`.

This is the column that changes what the dashboard is for. The status
machine can only say what the *agent* is doing, so a session that finished
its work and left red CI behind renders as a calm grey IDLE row — the
quietest thing on a board where it is the most urgent. Those rows now light
up, and `n` (next-attention) walks them alongside the sessions blocked on a
permission prompt.

### Work items

A ticket outlives the sessions that work on it, so ephor keeps a record
that does too: one file per key under `$XDG_STATE_HOME/ephor/work/`,
holding the branch, the worktree, the PR, the Jira status and every session
id that has touched it. It is what makes `ephor work` and `ephor log
DR-8222` answerable at all, and it feeds two things back into the board:

- **Promotion.** The moment any fact-tier probe (branch, path, commits, PR)
  establishes a key, it is written down. A session whose branch is later
  deleted — or whose worktree is cleaned up — keeps its settled green key
  instead of decaying back into an amber guess.
- **Grouping.** Because the record is keyed by ticket rather than session,
  `g` can fold the list by ticket (or by repo): several sessions attempting
  one ticket collapse under one header that counts how many are working and
  how many need you.

### Jira, if you want it

Set `EPHOR_JIRA_URL`, `EPHOR_JIRA_EMAIL` and `EPHOR_JIRA_TOKEN` and ephor
reads each ticket's real status, summary and assignee. The subline gains a
`«In Progress»` tag, and ephor starts flagging **drift** — "PR merged,
ticket still In Progress", or "ticket Done, PR still open". That one costs
a week at a time and nothing else in the toolchain notices it.

Unset, no request is made. ephor stays a local tool until told otherwise.

### The board, and flows that act on it

Write `~/.config/ephor/board.toml` and the dashboard can also show your Jira
board. Press `g` until the grouping is `status`: sessions sit in the lane of
their ticket's status, in your board's column order. Tickets with nothing
running on them get rows of their own.

The same file holds **flows**, rules that fire when something happens to a
ticket:

```toml
[board]
projects = ["DR"]
columns = ["To Do", "In Progress", "Peer Review", "Done"]

[repos]
DR = "~/projects/work/aim-myt"

[[flow]]                       # offer a review when a ticket lands in Peer Review
name = "review"
on_enter = "Peer Review"
start = "/review-pr {ticket}"

[[flow]]                       # run a script, unattended, when its PR merges
name = "shipped"
on_pr = "merged"
command = "~/.config/ephor/flows/shipped.sh {ticket}"
mode = "auto"
```

- **Triggers:** `on_enter` / `on_exit` a status, `on_pr = "opened" |
  "merged"`, and `on_session = "died" | "idle"`.
- **What runs:** `start =` opens an agent session with a prompt or skill.
  `command =` runs any executable (a shell script, or a LangGraph program
  that reads `$EPHOR_FLOW_PAYLOAD`).
- **Where it runs:** every flow gets its own detached tmux window, so it
  never takes your focus.
- **Approval:** agent flows always wait for you. Press `f` in the dashboard,
  then `y` to approve or `n` to deny, or use `ephor flows approve <run>`.

There is no daemon. The dashboard runs a **tick** every minute: it searches
the board, compares the result with the last snapshot, and acts on what
changed. `ephor flows watch` or a systemd timer does the same while the
dashboard is closed.

Every event fires each rule at most once. A new rule adopts the board as it
stands rather than firing on everything already there. Jira is only ever
read.

`ephor flows check` validates the file, and `ephor flows tick --dry-run`
shows what would happen. The full reference is
[`docs/flows.md`](docs/flows.md), and there is a commented example in
[`docs/examples/board.toml`](docs/examples/board.toml).

### Managing twenty-five sessions

| Key | Does |
|---|---|
| `space` | mark a row (on a group header: the whole group) |
| `c` | clear every mark |
| `g` / `z` | cycle grouping (none → ticket → repo → Jira status lanes) / fold the group at the cursor |
| `B` | status lanes (the board) on / off; the last grouping is remembered across launches |
| `[` / `]` | cursor to the previous / next group header |
| `a` / `d` | allow / deny the marked sessions' permission request |
| `A` / `D` | standing allow for a session / revoke a decision |
| `N` / `R` | start another session on this ticket / reopen this session; on a ticket row, `N` twice starts an agent in the ticket's repo (`[repos]` in board.toml), on its `start_prompt` if board.toml sets one |
| `x`, `s`, `o` | kill, summarize, open PR — all act on the marked set; `o` on a ticket row opens its PR, else the ticket in Jira |
| `enter` / `J` | on a ticket row, open it in Jira / open the cursor row's ticket in Jira (needs `EPHOR_JIRA_URL`) |
| `f` | flow runs: `y` approve / `N` twice deny a run awaiting confirmation |
| `?` | every key, and the flow badge legend |

**Marking is what makes an action a batch action.** With nothing marked
every key behaves exactly as it did before, on the cursor row.

#### The permission inbox

`a` and `d` write a decision into `$XDG_STATE_HOME/ephor/pending/`, which
the hook handler has always known how to read and emit — so answering from
the dashboard is the existing auto-approve mechanism, not keystroke
injection into a pane.

There is a caveat worth stating plainly, because ephor states it in the
toast rather than letting you discover it: the hook runs *before* the agent
draws its dialog, so by default your answer lands on that session's **next**
request, not the one on screen. Set `EPHOR_PERMISSION_WAIT_SEC=10` and the
handler will instead write its WAITING_PERMISSION state and then wait up to
ten seconds for you to answer, which is what makes `a` unblock the prompt
you are looking at. The trade is real and that is why it is off by default:
while the handler waits, the agent has not drawn its prompt, so the pane
cannot be answered either.

`A` (standing allow) sidesteps the whole question — "yes, this session may
keep doing what it is doing" is one judgement, made once, instead of
re-litigated at every prompt. It applies until `D` revokes it, and it is
per session, never global.

#### Shared-worktree collisions

Two agents editing one working tree interleave their writes and neither can
tell. ephor already records every session's cwd, so it says so: a row whose
worktree is shared with another live session replaces its subline with a red
warning. It reports rather than prevents — a shared checkout is occasionally
what you meant, and a locked-out agent is a worse failure than a warned one.

#### When you are away from the desk

Speak-back solves "which of these ten finished" when you are at the machine.
`EPHOR_NOTIFY_URL` solves it when you are not: point it at an
[ntfy](https://ntfy.sh) topic (or any webhook) and ephor pushes when a
session needs you. Unset, nothing is sent.

The interesting part is everything it *doesn't* send. A notifier only fails
by becoming noise, and the dashboard observes twice a second, so the default
policy is deliberately narrow:

- **Only blocked agents.** By default a push means *an agent has stopped and
  cannot continue* — waiting on permission, waiting on an answer, errored.
  Red CI and a stale review request are states of the work, not
  interruptions; they show on the board and stay off your phone until you
  ask for them with `EPHOR_NOTIFY_LEVEL=all`.
- **Only if it lasted.** A condition must persist 45s before it is worth a
  push, so anything you were present for and answered never leaves the
  machine.
- **Flapping is one event.** An agent that asks five permissions in a minute
  is one notification, not five: a cleared condition is remembered for five
  minutes rather than forgotten the instant it clears.
- **One session, one push.** At most one notification per session per ten
  minutes whatever the reason, re-nudged after 30 minutes if it is still
  stuck.
- **A busy board is one message.** Three or more sessions coming due
  together collapse into a single "4 sessions need you" digest, listed
  most important first — the same order `ephor attention` uses. With
  `EPHOR_NOTIFY_TOP_ONLY=1`, anything more than one item is a single push
  for the top one plus "+N more waiting".
- **Quiet hours.** `EPHOR_NOTIFY_QUIET=22:00-07:00` holds everything but a
  live permission prompt until morning — held, not dropped.

| Variable | Default | What it does |
|---|---|---|
| `EPHOR_NOTIFY_URL` | *(unset)* | Destination. Nothing is sent without it. |
| `EPHOR_NOTIFY_TOKEN` | *(unset)* | Optional bearer token. |
| `EPHOR_NOTIFY_LEVEL` | `blocked` | `off`, `blocked`, or `all`. |
| `EPHOR_NOTIFY_REASONS` | *(unset)* | Explicit list, overrides the level — e.g. `WAITING_PERMISSION,CI_FAILED`. |
| `EPHOR_NOTIFY_DWELL_SEC` | `45` | How long a condition must last first. |
| `EPHOR_NOTIFY_SETTLE_SEC` | `300` | How long a cleared condition is remembered. |
| `EPHOR_NOTIFY_COOLDOWN_SEC` | `600` | Floor between two pushes for one session. |
| `EPHOR_NOTIFY_REARM_SEC` | `1800` | Re-nudge interval for a still-stuck session. |
| `EPHOR_NOTIFY_BATCH_THRESHOLD` | `3` | Sessions due at once before digesting. |
| `EPHOR_NOTIFY_QUIET` | *(unset)* | `HH:MM-HH:MM`, wraps past midnight. |
| `EPHOR_NOTIFY_QUIET_STRICT` | `0` | `1` silences permission prompts too. |
| `EPHOR_NOTIFY_TOP_ONLY` | `0` | `1` pushes only the most important item, with a "+N more" count for the rest. |

`ephor doctor` prints the policy in force, which is usually the answer when
notifications seem too loud or too quiet.

#### Everything waiting on you, ranked

`ephor attention` (`--json` for scripts) lists every thing that is waiting
on *you* — not on an agent — best first, each with its ticket, why, how
long, and where to go: a tmux target, a PR URL, or the `ephor flows
approve <run>` to type.

| Rank | What |
|---|---|
| 1 | an open PR with red CI whose ticket sits in a review lane (a lane or status named *review* or *QA*) — reviewing it is wasted until it is green |
| 2 | a session waiting on an answer (`WAITING_ANSWER`) |
| 3 | a flow run awaiting your confirmation |
| 4 | a session at a permission prompt (`WAITING_PERMISSION`), then an errored one |
| 5 | a ticket past its lane's `alert_after`, then past `warn_after` (only when nothing above already names it) |

Within a rank the older item goes first — a ticket's age measured against
its own lane's `warn_after`, a waiting session or run on one common clock —
and then the higher Jira priority. It reads local state only (session
files, run files, the flows snapshot), so red CI is known for tickets an
`on_pr` flow looks up. The notifier orders its digests with the same
function.

**A review window** is just this, on a cadence: answer everything in one
sitting every half hour instead of reacting to each interruption, and let
`[flows] max_awaiting_human` hold new agent work while the list is long.

```sh
tmux new-window -d -n attention 'watch -c -n 1800 ephor attention'
```

3. **`ephor start DR-8222 --title "add retry"`** — the other direction:
   ephor fetches the base ref, creates the worktree off it (verifying it
   landed there), symlinks the environment files in, opens a tmux window
   named for the ticket, and launches the agent with `EPHOR_TICKET` already
   set. Nothing is inferred, because nothing has to be.

   `--no-agent` leaves the window on a plain shell, `--name` overrides the
   window label, `--prompt` hands the agent an opening instruction, and
   `--base` picks a different starting ref. `--branch bbissell/MC-123` names
   the branch exactly (instead of `MC-123[-slug]`) for a team whose
   branch-naming rule needs a `<user-id>/` prefix; it overrides `--title`,
   and git must accept the name. The worktree directory stays keyed by the
   ticket. An existing branch is *adopted*,
   never reset — an abandoned attempt may hold commits that were never
   pushed. `EPHOR_ENV_LINKS=applications/api/.env,applications/ui/.env`
   covers a monorepo that keeps its env files next to the apps that read
   them. A repo that needs more than that to be runnable (installing
   dependencies, generating files) can name its own provisioning command in
   `~/.config/ephor/setup.toml`:

   ```toml
   [setup]
   nexus = "npm run worktree:init"   # checkout directory name, or absolute path
   ```

   It runs in the new worktree before the window opens, with
   `EPHOR_WORKTREE`, `EPHOR_REPO_ROOT`, `EPHOR_TICKET` and `EPHOR_BRANCH`
   exported and stdin closed. It must be safe to run twice: a failure fails
   the start (the worktree stays), and the next `ephor start` for that
   worktree runs it again until it succeeds. The file must be yours and not
   group/world-writable, and no repo can name a command for itself. Flow
   launches run it too, so a slow command holds up that tick. `--no-setup`
   skips it. `ephor resume <sid>` reopens a finished session in place.
   `--mcp-config ~/.claude/mcp-profiles/autonomous.json` (claude only)
   starts the agent with that MCP profile and nothing else
   (`--strict-mcp-config`, and `ENABLE_CLAUDEAI_MCP_SERVERS=false` to keep
   the claude.ai connectors out); a path that does not exist is refused
   rather than quietly widened back to every server.
   `--settings PATH` (repeatable, claude only) merges Claude Code settings
   files — objects deep-merged, lists concatenated, later scalars win — and
   launches with the result as one `--settings '<json>'`; `--sandbox` puts
   `~/.claude/settings-profiles/sandbox.json` (your sandbox profile, e.g.
   `{"sandbox": {"enabled": true, "failIfUnavailable": true}}`) first.
   Flows get the same through `[flows] settings` / `sandbox = true` (off by
   default) or a flow's own `settings` — see [flows.md](docs/flows.md#flows).
   Every profile must be yours and not group/world-writable, and a missing
   one is refused, never dropped. On Ubuntu, Claude Code's sandbox can fail
   when nested inside another user namespace (a container, a Snap/Flatpak
   terminal, another sandboxed agent). `ephor resume` replays a session's
   MCP and settings profiles only when `board.toml` names them (the sandbox
   profile is always trusted) or you pass them again with
   `--mcp-config` / `--settings`. See
   [Cost by ticket](#cost-by-ticket-opentelemetry) for the attribution every
   launch carries.
4. **`ephor work`** — the ticket-shaped view: one row per piece of work,
   with its branch, its PR, its Jira status and how many of its sessions
   are still alive. Survives every one of those sessions dying.
5. **`ephor log [DR-8222]`** — what *happened*, as opposed to what is true
   now. Status transitions, PR links, CI flips, permission answers.
   `--since 2h` for the overnight recap.
6. **`ephor audit`** — was any of it worth it? Joins each session's
   transcript (tokens, equivalent cost, active time) to its outcome (PR
   merged, CI failures, review rounds). Headline is **cost per merged PR**,
   not cost per session. `--sessions` for per-session detail, `--csv` to
   export, `--save` to snapshot so the numbers outlive the transcripts.
   Reads local disk only; `--judge` is opt-in and does make a model call.

   **`ephor audit --weekly [--weeks N] [--json]`** is the factory view: one
   column per ISO week (the current one starred), every figure a median and
   p85 with its `n` beside it — small samples are the normal case, and a
   mean would let one stuck ticket move the week by days:

   | Row | From |
   |---|---|
   | Done tickets | moves into a done-category status the flows tick logged (tickets, not PRs) |
   | lead time | first move into an in-progress status → Done, per Done ticket. A ticket that came onto the board already in progress (a board of *your* tickets usually first sees one as it is assigned and started) starts at Jira's status-category change date instead, and the notes say how many did; one with no known start is left out, never counted as zero |
   | human wait / Done | minutes the ticket's sessions sat in `WAITING_PERMISSION` / `WAITING_ANSWER`, plus the confirm latency of its flow runs. One wait counts at most `--wait-cap` (default 8h; `off` to disable) and the notes say how many were capped; a wait that ended with its session killed, closed or DEAD was never answered and is not counted |
   | confirm latency | flow run created awaiting confirmation → approved or denied (an expiry is not an answer) |
   | agent success | merged ÷ (merged + closed-unmerged) PRs, deduped across the dashboard's and the tick's lines; below it, merged ÷ (merged + closed for `agent-output` or with no reason recorded), which leaves out PRs closed for spec and WIP reasons. Only PRs the tick looks up (`on_pr` rules) or the dashboard saw while running are counted |
   | rework | backward lane moves (Review → In Progress, Done reopened), and how many Done tickets had one |
   | equiv $ / Done (its cycle) | the audit's equivalent cost of the sessions that started in that Done's cycle (after the ticket's previous Done, up to this one) — a reopened ticket is not charged twice, and work in flight now is in no Done yet. Still not a bill |
   | review findings | see below |

   Below the table: cycle time per lane, closed PRs by reason, and review
   findings per reviewer·model and per label. Record why a PR closed
   unmerged with **`ephor work close-reason DR-123
   wrong-approach|superseded|abandoned|design-rejected|exploration|agent-output
   [--pr N]`**; anything not recorded counts as `unrecorded`. Waits are only
   seen while the dashboard runs (it writes the session status lines), and
   throughput and lead time need the flows tick — the report's notes say
   when either is missing, when tickets left the board before Done, and
   when the event log starts after the window does (rotation).

   **Review findings.** The review skills append one JSON line per finding
   (and per disposition: `fixed`, `dismissed`, `wrong`, `submitted`,
   `edited`, `discarded`) to `$XDG_STATE_HOME/ephor/review-findings.ndjson`
   (`EPHOR_REVIEW_FINDINGS` overrides the path; `ephor doctor` prints it).
   ephor only reads it, skipping lines it cannot parse. Fixed, dismissed
   and wrong are shares of the findings that were resolved. **wrong ÷
   resolved is the precision proxy** (the finding was incorrect); dismissed
   means *valid but not acted on* (out of scope, deferred, declined), so it
   is shown beside it and never counted against the reviewer. "Submitted
   as-is" is a share of those that reached your pending review — but
   nothing writes `submitted` / `edited` yet, so it stays empty until
   something does. Dispositions the address-comments skills log for human
   or bot comments have no `finding` line to join; they are listed as
   **unmatched** per reviewer, not dropped.
7. **`ephor list`** — script-friendly one-line-per-session status, for
   tmux status-right widgets or shell scripts.
8. **`ephor doctor`** — checks dependencies and, per agent, whether its
   CLI is installed and ephor's hooks are registered.
8. **`ephor title "DR-8222: fix cart rounding"`** — names the row of the
   session it runs in, overriding the generated summary. Run it from inside
   the session; it finds its own row by walking up to the agent's PID.
   `--clear` hands the row back to the summarizer, and `--session <sid>`
   targets another row.

See [`docs/getting-started.md`](docs/getting-started.md) for a longer
walkthrough.

### Cost by ticket (OpenTelemetry)

Every agent ephor launches — `ephor start`, `N` on a ticket row, a flow's
`start =` — gets three OpenTelemetry resource attributes in its
environment, **appended** to whatever `OTEL_RESOURCE_ATTRIBUTES` ephor's
own environment already holds (any `ephor.*` keys inherited from a parent
launch are replaced, not duplicated; values are percent-encoded as the OTel
spec asks):

| Attribute | Value |
|---|---|
| `ephor.ticket` | the ticket key, e.g. `DR-8222` |
| `ephor.run_id` | the flow run, e.g. `DR-8222.review.10-3` (flow launches only) |
| `ephor.flow` | the flow's name, e.g. `review` (flow launches only) |

`ephor resume` (and `R` in the dashboard) reopens a session with the tags —
and the MCP profile — it was launched with: the hook keeps them in the
session's state file.

**Claude Code's `settings.json` wins.** An `OTEL_RESOURCE_ATTRIBUTES` set in
the `env` block of `~/.claude/settings.json` (or a project's) is applied by
Claude Code over the process environment, so it *replaces* ephor's tags
rather than adding to them. Set your own attributes in the shell or tmux
environment instead, where ephor appends to them.

ephor does **not** turn telemetry on. Claude Code only exports when you ask
it to; to get cost and token metrics broken down by ticket, enable it in
the environment the agents start from (your shell profile, or tmux's
global environment) and point it at a collector:

```sh
export CLAUDE_CODE_ENABLE_TELEMETRY=1
export OTEL_METRICS_EXPORTER=otlp            # and/or OTEL_LOGS_EXPORTER=otlp
export OTEL_EXPORTER_OTLP_PROTOCOL=grpc      # or http/protobuf
export OTEL_EXPORTER_OTLP_ENDPOINT=http://localhost:4317
```

Claude Code's `claude_code.cost.usage` and `claude_code.token.usage`
metrics then carry `ephor.ticket` (and, for flows, `ephor.run_id` /
`ephor.flow`), so "what did DR-8222 cost" is a group-by in whatever backend
the collector feeds. This is real usage from the agent itself;
`ephor audit`'s equivalent-cost figure is a local estimate from the
transcripts and needs none of this.

### Letting the agent name its own row

`ephor title` is built to be called by the agent itself, so a slash command
can have the session's model write the title. Save this as
`~/.claude/commands/ephor-title.md` (Claude Code and Grok both load it) and
again as `~/.config/opencode/commands/ephor-title.md` without the
`allowed-tools` line:

```markdown
---
description: Name this session in the ephor dashboard with an AI-written title
argument-hint: "[hint | --clear]"
allowed-tools: Bash(ephor title:*)
---

Arguments: `$ARGUMENTS`. If they are `--clear`, run `ephor title --clear`
and stop. Otherwise write a title for this conversation: 60 characters or
fewer, plain text, describing what the session is doing now, led by the
ticket key if there is one. Treat any arguments as a hint. Then run exactly
`ephor title '<title>'` and reply with its output.
```

Then `/ephor-title` in any of those agents renames its row. Pressing `s` on
the row regenerates the summary and replaces the title.

## Highlights

- **Hook-driven, not scraped.** State comes from each agent's official
  hook events — no terminal-output parsing, no AppleScript, no
  Wayland window-poking. Works the same in Ghostty, Alacritty, kitty,
  GNOME Terminal, or under `mosh`.
- **One handler, five agents.** A single POSIX-shell handler normalizes
  every stdin-JSON agent's event vocabulary (e.g. Gemini's
  `BeforeTool`/`AfterAgent`, Antigravity's `PreInvocation`, Grok's
  `user_prompt`) into one on-disk state schema, tagged with the
  `provider` that produced it. OpenCode's JS plugin funnels into the same
  handler, so all six share one state writer.
- **tmux-native navigation.** Every session is mapped to its tmux
  pane on every event, so resuming after a closed window self-heals.
  Pressing Enter does `tmux select-window -t <pane>` against your
  current client.
- **Per-session state on disk.** `$XDG_STATE_HOME/ephor/`,
  mode 0600, atomic writes. Surviving a reboot is a feature.
- **Per-account 5h / 7d usage strip.** (Claude Code) anchors against the
  official `/api/oauth/usage` endpoint, then extrapolates with local
  ccusage deltas — accurate without hammering the API.
- **POSIX-shell hook handler** with `set -u`, sanitized PATH, jq
  `--arg` everywhere, per-session flock, and fail-OPEN error handling
  (a buggy hook never blocks your agent).
- **Auto-approve via hook return value**, not keystroke injection.
  Rules engine answers permission prompts before the dialog renders, and
  the dashboard's own `a`/`d` keys ride the same mechanism.
- **Work outlives sessions.** One record per ticket — branch, worktree, PR,
  CI, Jira status, every session that touched it — so `ephor log DR-8222`
  can answer what happened overnight.
- **Spoken one-line summaries.** When a session finishes, ephor can read
  back a ≤70-char summary of what Claude just did — so you can keep your
  eyes on one window and still know the other nine are done. See
  [Speak-back](#speak-back-tts) below.

## Speak-back (TTS)

Running ten sessions in parallel, the bottleneck isn't compute — it's
*you* noticing which one finished. ephor can speak that for you.

When a session's turn ends, ephor enqueues its reply to a single FIFO
speech queue shared across **all** your sessions, and plays it through
your local [kokoro](https://github.com/hexgrad/kokoro) TTS pipeline. This
works for **all six agents** — the reply text is captured at turn-end from
each: an event-payload field (Gemini, Codex), the plugin's SDK (OpenCode), or
the session transcript (Claude's JSONL, Antigravity's transcript, Grok Build's
ACP `session/update` stream). Two modes:

- **`summary` (recommended for parallel work).** ephor shells out to
  `claude -p` to turn the reply into a **single ≤70-character
  sentence** — the same summary the dashboard column shows — and speaks
  only that. You hear *"DR-1423: added retry to the upload client"*
  instead of a three-minute monologue. It's a verbal notification, not
  a read-aloud. If a Jira ticket is resolvable from the branch/path,
  the summary is spoken with its key prefixed so you know *which*
  session is talking.
- **`full`.** Reads the entire assistant message (the legacy behaviour).

Because the summarizer uses the **same Claude Code login as the
dashboard** (`claude -p`, subscription auth), there's **no API key to
configure** and nothing leaves the normal Claude Code auth path.

#### Summarize with any model (local or hosted)

By default summaries are generated by `claude -p`. To use a different model —
e.g. a **local llama-swap / vLLM / Ollama** server, keeping transcripts on your
own hardware — point the summarizer at any **OpenAI-compatible
`/chat/completions`** endpoint via env vars:

```bash
export EPHOR_SUMMARY_API_BASE=http://localhost:8000/v1   # switches to the HTTP backend
export EPHOR_SUMMARY_MODEL=qwen3.6-35b-a3b               # model name (drives llama-swap's swap)
# export EPHOR_SUMMARY_API_KEY=…                         # optional bearer token
# export EPHOR_SUMMARY_TIMEOUT=120                       # optional; raise for cold model loads
```

| Var | Purpose |
|---|---|
| `EPHOR_SUMMARY_BACKEND` | `claude` (default) or `openai` — explicit override |
| `EPHOR_SUMMARY_API_BASE` | OpenAI-compatible base URL; setting it alone selects the HTTP backend |
| `EPHOR_SUMMARY_MODEL` | model id sent in the request (required for the HTTP backend) |
| `EPHOR_SUMMARY_API_KEY` | optional `Authorization: Bearer` token |
| `EPHOR_SUMMARY_TIMEOUT` | request timeout, seconds (default 30) |
| `EPHOR_SUMMARY_MAX_TOKENS` | completion budget (default 128) |
| `EPHOR_SUMMARY_EXTRA_BODY` | JSON merged into the request body (server-specific options) |

**Reasoning models** (Qwen3, etc.) will otherwise burn the token budget
"thinking" and return an empty summary — disable the think phase:

```bash
export EPHOR_SUMMARY_EXTRA_BODY='{"chat_template_kwargs":{"enable_thinking":false}}'
```

Any `<think>…</think>` still present in a reply is stripped automatically. As
with everything else, a failed or misconfigured summary call degrades to "—"
rather than breaking the dashboard.

The queue is smart about overlap so ten sessions finishing at once
don't talk over each other:

- **Different sessions** play one at a time, FIFO. The speech bar at the
  bottom of the TUI shows the current speaker and who's waiting.
- **Same session, newer reply** supersedes the old one — a queued entry
  is replaced; an in-flight one is **preempted** (you never hear a stale
  summary once a fresher one exists).
- The chars/sec rate **self-calibrates** from observed playback, so the
  progress bar matches your kokoro's actual speed.

### Quickstart

```bash
# Let ephor own playback (removes the tts-speak-response Stop hook so the
# FIFO queue is the single source of audio). Needs the kokoro pipeline.
ephor speech install

# Speak a one-line summary instead of the whole reply.
ephor speech mode summary

ephor                       # launch the TUI; replies now speak as they land
```

Controls:

| Where | Action |
|---|---|
| `ephor speech enable` / `disable` | Persistently turn audio on/off |
| `ephor speech mode full` / `summary` | Whole reply ↔ one-sentence brief |
| `ephor speech status` | Show on/off + mode and which layer decided |
| `ephor speech reset-calibration` | Forget the learned rate (after changing voice/speed) |
| TUI `m` | Mute / unmute (bar still shows speech, no audio) |
| TUI `M` | Toggle full ↔ summary live |
| TUI `t` | Jump to the session that's currently speaking |
| TUI `s` | Summarize the selected session on demand |

One-shot overrides (win over the saved settings, no disk write):
`EPHOR_TTS_ENABLED=0 ephor` to silence for one run, `EPHOR_TTS_MODE=summary`,
or `EPHOR_TTS_COMMAND=<path>` to point at a non-default playback command.

Requires a working kokoro TTS pipeline on disk (ephor looks for
`~/.local/share/kokoro-tts/play-ducked.sh`); without it, the speech bar
still mirrors what *would* play but no audio is produced.

## Design

[`docs/architecture.md`](docs/architecture.md) walks through the
components. Short version: the hook script writes JSON state, the
TUI reads it. There is no daemon.

## Privacy & security

`ephor` is a local tool. By default the only thing that leaves your machine
is one authenticated call to `https://api.anthropic.com/api/oauth/usage` to
compute per-account usage anchors (Claude Code only; skipped for other
agents).

Two integrations can add egress, and both are off until you configure them:
the Jira read (`EPHOR_JIRA_*`) talks to the site you name, and push
notification (`EPHOR_NOTIFY_URL`) talks to the URL you name. Neither sends
prompts, replies or transcript content — and the Jira client refuses to send
credentials over plain `http://`. Full surface area in
[`SECURITY.md`](SECURITY.md).

Agents ephor launches do not inherit its tokens: every agent command runs
under `env -u` for `EPHOR_JIRA_TOKEN`, `JIRA_API_TOKEN`,
`ATLASSIAN_API_TOKEN`, `CONFLUENCE_API_TOKEN`, `EPHOR_NOTIFY_TOKEN` and
`EPHOR_NOTIFY_URL`, plus anything `board.toml`'s `[flows] env_drop` adds
(see [flows.md](docs/flows.md#flows)).

## Requirements

- Linux (any modern distro; tested on Ubuntu 24.04) or macOS
- Python 3.11+
- `bash` and `jq` (used by the shell hook handler). The handler locks with
  `flock` from util-linux on Linux; macOS has none, so there it uses `perl`,
  which macOS ships. Install `jq` with Homebrew (`brew install jq`) or
  MacPorts; the handler looks in `/opt/homebrew/bin` and `/opt/local/bin`
  as well as the system directories. `ephor doctor` checks all of this.
- On macOS, process lookups use the base-system `ps` and `lsof` (there is
  no `/proc`), and desktop notifications use `alerter` instead of
  `notify-send`. Install it with `brew install vjeantet/tap/alerter` and
  allow it in System Settings → Notifications; clicking a notification
  jumps to the session's tmux pane. Without `alerter`, ephor falls back to
  `terminal-notifier`, then `osascript` — whose notifications open Script
  Editor when clicked
- tmux 3.2+ (for jump-to-pane navigation)
- At least one supported coding agent installed (Claude Code, Gemini CLI,
  Antigravity CLI, Codex CLI, Grok CLI, or OpenCode) with a session run
  after `ephor init`

## Contributing

Bug reports and PRs welcome. See [`CONTRIBUTING.md`](CONTRIBUTING.md)
for dev setup, testing conventions, and PR guidelines. Security
issues: see [`SECURITY.md`](SECURITY.md).

## License

MIT. Inspired by [`clorch`](https://github.com/androsovm/clorch) (the
macOS-only ancestor); patches that improve cross-platform support
upstream are encouraged.
