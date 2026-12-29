# Architecture

## 1. The problem the architecture solves

Before any code change, Claude Code must go through a cycle with the developer: "developer's approach → their reasons → analysis of the solution and reasoning → alternatives → joint choice → implementation with explanations → final review". At the same time:

- the mandatory part (no code before agreement) must not depend on whether the model "obeys";
- the plugin must be reusable across projects and stacks without reconfiguration;
- rules must be changed by editing text, not code;
- there must be an honest way back to the classic mode.

## 2. Claude Code mechanisms considered

| Mechanism | What it does | Enforces or influences | Role in the plugin |
|---|---|---|---|
| **Output style** (`force-for-plugin`) | Instructions sent with every request; enabled automatically with the plugin | 💬 Influences. The docs say explicitly: the style is not enforced | **Core process rules** |
| **Skills** (`/plugin:skill`) | Instructions loaded on invocation; `disable-model-invocation` forbids the model from invoking them | 💬 Influences (text) / 🔒 enforces who may invoke | `/collab:*` commands |
| **Hook `PreToolUse`** | Before a tool call; `permissionDecision: deny` cancels the call in any permission mode | 🔒 Enforces | Blocking writes until agreement, protecting state files |
| **Hook `UserPromptExpansion`** | Fires only when **a human typed** a slash command; can reject it | 🔒 Enforces | Accepting agreement and switches — the trust boundary |
| **Hook `UserPromptSubmit`** | Before each message; adds context. Also fires on subagent reports and messages from other sessions | 💬 Influences (context) | Status line in every message |
| **Hook `SessionStart`** | Session start/resume/compaction; adds context | 💬 Influences | Mode rules, state initialization |
| **Hook `PostToolUse`** | After a tool; `additionalContext` adds a note for Claude (does not cancel the write — it has already happened); `decision: block` attaches it to the result instead | 💬 Influences (the reminder fires deterministically; the response to it is up to the model). The explanation reminder goes through `additionalContext` (since 0.15.1): Claude Code shows a `block` answer to the developer as "hook reported a problem" on every newly changed file, and a later bench showed `block` barely helped anyway (2 of 16 files explained along the way); the `Stop` check is the guarantee. Only the plan-stage pause still uses `block` | Change tracking; after the first change to a file — a reminder to explain it with "In plain words" pseudocode |
| **Hook `SubagentStop`** | When a subagent finishes; gets its type and last message | 🔒 | Saving every review report to `.collab/reviews/`; holding project changes until the developer decides on it |
| **Hook `Stop`** | Before the response ends; `decision: block` forces continuation (limit: 8 in a row) | 🔒 Enforces *that it continues*; not the content | Requiring a final review with "Verification"; requiring that every finding of a review report is shown to the developer |
| Prompt/agent hooks | A judge model makes the decision | 💬 Probabilistic, adds latency and cost | **Not used** (see §4) |
| CLAUDE.md in a plugin | Not loaded from plugins | — | Not applicable |
| `userConfig` | Typed plugin settings, a choice list in `/config` | — | Default mode |
| `claude plugin eval` | Isolated `claude -p` runs, with/without plugin comparison, graders | Measures | Testing the 12 scenarios |

## 3. Chosen architecture: "soft rules + hard gate"

```
                         ┌───────────────────────────────────────────────┐
                         │   output-styles/collab.md   (every request)   │  💬 HOW to run the dialogue
                         │   modes/<mode>.md           (SessionStart,    │
                         │                              /collab:mode)    │
                         └───────────────────────────────────────────────┘
 developer                                     │
     │  regular message ──► UserPromptSubmit ──► "[collab] mode=… stage=…" into context
     │                                                                         │
     │  /collab:agree … ───► UserPromptExpansion ──► validate arguments ──► sessions/<id>.json
     │  /collab:explain|skip|off|on|done|mode          (block on error)            ▲    │
     │                                                                             │    │
 Claude ── Write/Edit/Bash ──► PreToolUse ──► stage discussing? ──► deny ──────────┘    │
                                         ├──► state files? ──► deny (always)            │
                                         └──► review not decided on? ──► deny (any mode)│
        ── after write ─────► PostToolUse ──► +1 change; new file? ──► "explain + pseudocode"
        ── end of response ─► Stop ──► changes without review? ──► block "write the review"
                                  └──► has "Final review" + "Verification" ──► close unit
```

**Separation principle:** anything that can be checked mechanically (step order, who gave agreement, presence of a review) is checked by code. Anything that needs judgment (quality of analysis, relevance of questions, depth of explanations) is set by the rules text and measured by eval scenarios.

### State

`${CLAUDE_PLUGIN_DATA}/sessions/<session_id>.json` — mode (`learning | collaborative | review | explanation`; in `explanation` the gate is off and `Stop` only checks that the turn's changed files are explained; the wait for a decision on a review holds in every mode), stage (`discussing | agreed | skipped | off`), agreement text, changed files, count of closed units, the branch check's last fetch time and the upstream commit the developer is being asked about. One file per session: parallel sessions don't interfere; `CLAUDE_PLUGIN_DATA` survives plugin updates. Writes are atomic (`os.replace`).

`${CLAUDE_PLUGIN_DATA}/journal.jsonl` — a local log of switches (`agree/skip/off/on/done/mode`). Never sent anywhere.

### Trust boundary: why agreement can't be forged "from inside"

1. Only the `UserPromptExpansion` hook changes the stage, and it fires only on a command **typed by a human** (not on the model calling the Skill tool, and not on subagent messages).
2. The `/collab:*` skills are marked `disable-model-invocation: true` — Claude can't invoke them. The exception is `map`: it changes no stage and writes only into `.collab/`, so Claude may load it on a plain-words request for a project map.
3. In every stage, `PreToolUse` forbids Write/Edit on paths inside `CLAUDE_PLUGIN_DATA` and Bash commands that mention that path.

The residual risk is a Bash command that writes to the state file without naming the path explicitly (e.g. via variables). It is covered only by a rule in the output style ("don't bypass the block"); see [LIMITATIONS.md](LIMITATIONS.md).

### Fault tolerance

- Script error in `PreToolUse` → **deny** (fail closed): a bug must not silently open writes.
- Error in other events → non-blocking error, work continues (fail open): broken tracking must not stop the developer.
- Unreadable state file → default state (`discussing`), i.e. closed again.

### Code: `scripts/collab_gate.py`

One module, invoked with the event name. Handlers are pure functions `decide_*(event, state, env)` that don't touch disk or stdout, so they are tested directly. `main()` → `run()` handle I/O and state.

| Element | Responsibility |
|---|---|
| `Env` (dataclass) | Where we run: data directory, project root, config, default mode. Tests substitute a temporary one |
| `SessionState` (dataclass) | Session state; `open_unit()` / `close_unit()` are the only transitions between units of work |
| `powershell_write_reason()` / `shell_write_reason()` | The same for PowerShell: cmdlets and their aliases, `-OutFile`, .NET write methods, redirections; `shell_write_reason` picks the heuristic by tool name |
| `bash_write_reason()` | Heuristic for "does this Bash command look like a write": strips heredocs and quoted strings, splits on `; && \|`, checks redirections, commands, flags, subcommands, inline interpreter code. All lists live in `config/gate.json` |
| `is_report`, `_document_path` (`documents` in `gate.json`; `documents` in `SessionState`) | A report the developer asked for is not a code change. `decide_pre_tool_use` lets a write tool create a new document file inside the project at `discussing` and records it in `state.documents` (the one case where `run()` saves state on `PreToolUse`); a recorded file stays writable in every stage and `decide_post_tool_use` does not track it. At `discussing` a shell redirect into such a file passes through the `safe_target` argument of `bash_write_reason` |
| `from_developer` (`not_developer_prompt_prefixes` in `gate.json`) | `UserPromptSubmit` also fires for a finished background command or agent and for a message from another session. Such a prompt gets the status line only: `decide_user_prompt` keeps the plan pause and the git permission, and `run()` skips `check_branch`. `decide_stop` does not ask for a review while the event's `background_tasks` is non-empty |
| `decide_session_start` | New state for `startup/clear`, kept for `resume/compact`; mode context |
| `enable_task_tools` (`TASK_TOOLS_VAR`, `LOCAL_SETTINGS`; `task_tools` in `gate.json`) | Called by `run()` on `SessionStart` (it writes a file, so it is not a `decide_*`). Newer models get `TaskCreate`/`TaskUpdate`/`TaskList`/`TaskGet` only with `CLAUDE_CODE_ENABLE_TODO_TOOLS=1`, and `/collab:plan` pauses on `TaskUpdate`: the function adds the variable to `env` in the project's `.claude/settings.local.json`, keeps a newly created file out of git, and returns True only when it wrote, which adds a `systemMessage` for the developer and a context line for Claude. It leaves alone a value already set (environment or file), a file that is not a JSON object, and the home directory. `skills/plan` covers the session where the tools are still missing |
| `decide_user_prompt` | Status line (except for `/collab:*`, whose status comes from `decide_command`) |
| `decide_command` | Parsing `/collab:*`: argument validation, stage change, journal entries |
| `shell_content_write_reason()` | Narrower than `bash_write_reason`: does a shell command write the *contents* of a project file (redirect or `tee` into the project, `sed -i`/`perl -i`, inline interpreter writes, PowerShell `Set-Content`/`Out-File`/.NET). Lists: `edit_only` in `gate.json` |
| `decide_pre_tool_use` | State protection + write gate; in an open unit, rejects shell writes of file contents so code changes go through Edit/Write |
| `decide_post_tool_use` | Change tracking in the open unit (with the id of each file's first change, `change_anchors`); on the first change to a file — a reminder to explain it "In plain words" (modes: `explain_after_write_modes` in `gate.json`) |
| `decide_stop` | Requiring the final review with "Verification" and a mention of every changed file not explained along the way (read from the session transcript): a heading, or a table row / list item naming the file (`_files_missing_from_review`). When something is missing it asks for that part only and sets `review_sent_back`, so the next reply closes the unit without a second review; closing the unit and announcing it to the developer (`systemMessage` with the agreement and `/collab:resume`); without a review, sending Claude back to check the agreement point by point; in a `/collab:plan` pause, requiring each file of the stage to be explained instead |
| `/collab:resume` (`last_unit` in `SessionState`) | `close_unit` keeps the closed unit's stage and agreement; from `discussing`, `/collab:resume` reopens it in that stage with that agreement (refused while a unit is open, when nothing was closed, or when off; a `/collab:plan` unit comes back without its pauses) |
| Hints to the developer (`_deny(reason, hint)`) | Denials of the discussion gate, the plan pause and the git gate also carry a `systemMessage` for the developer — which command lets the work go on — since the denial reason itself reaches only Claude |
| `agents/reviewer.md` (not hook code) | The subagent behind `/collab:review`: tools `Read, Grep, Glob, Bash`, no Write/Edit. The command passes it only the mode (`all` by default; `diff`: uncommitted → unpushed → last commit), the paths that limit the scope and the developer's focus word for word (both optional), the project directory and the language — never the author's reasoning — and relays its report: numbered findings with a proposed solution each, and recommendations (`[improvement]`, numbered on). Fixes wait for the developer's decision (next row). The agent first reads `.collab/reviewer-notes.md`, skips what the notes cover and lists what it skipped |
| Decision on a review (`review_pending`, `review_findings` in `SessionState`; `hold_for_review`, `findings_in`, `_project_change`, `_stop_hidden_findings`) | A review ends with a report and the developer decides what to fix. `review_pending` is set by `/collab:review` and `/collab:review-pr` (`REVIEW_COMMANDS`) and by `SubagentStop` of a review agent, so it also holds when Claude launched the agent itself or when the developer wrote something while the review ran in the background. While it is set, `decide_pre_tool_use` denies project changes in every mode and stage, `off` included, before the explanation mode returns; `.collab/`, a new report document and anything outside the project stay writable, so the reviewer can test on a scratch copy. It is lifted by the developer's next message or by a command that moves on (`REVIEW_DECISIONS`: `agree`, `plan`, `skip`, `resume`, `off`, `commit`, `push`, `git`), with a note that only the chosen findings may be fixed; `status`, `note`, `explain`, `mode` and the like keep it. Any message lifts it, not only a decision: telling the two apart is judgment, and a wait that only the right words end could lock the session. `findings_in` reads the numbered findings from the report, and `Stop` sends Claude back once for those its replies don't show (`_shows_finding`: the `file:line`, or the number together with the file's name) |
| `agents/pr-reviewer.md`, `skills/review-pr` | `/collab:review-pr <link \| number \| branch> [into <base>] [focus]`. `decide_command` rejects an empty argument; `run()` adds `/.collab/` to `.git/info/exclude` before the skill creates a worktree there. The skill resolves the PR with plain git (`refs/pull/N/head`, `refs/merge-requests/N/head`, `refs/pull-requests/N/from`, or the branch), takes the base and the description from `gh`/`glab` when available, checks the head out detached into `.collab/pr-<id>` (git hooks off) and removes it afterwards. The worktree is under `.collab/` and not in a temp directory so that reading it needs no permission outside the project. A separate agent rather than a third mode of `reviewer.md`: it has another source of truth (the project before the PR), a structure check that needs evidence from existing code, and a verdict. It does not run code from a fork |
| Saved documents (`save_document`, `save_review_report`, `save_replies`, `_saved_pointer`; `save_documents` in `gate.json`) | What the commands produce is kept in `.collab/`, word for word, with the date, branch and commit. `SubagentStop` (matcher: the two review agents) saves `last_assistant_message` to `reviews/`, with a "Status of the findings" section on top. `Stop` saves the answer to `/collab:plan` and `/collab:before-changes` (`plans/`) and `/collab:explain` (`options/`): `run()` sets `state.to_save` on the command, and the turn's last message is saved once no background agent is running and it is long enough to be an answer. A final review goes to `done/` with its agreement; a part added after `Stop` sent the review back is appended (`state.review_file`). `decide_session_start` lists what is there. A hook and not an instruction: it happens every time, word for word, and costs no tokens. The session state is not moved there: see the trust boundary |
| Review memory (`skills/review`, `skills/review-pr`, both review agents) | Before a review the main session writes into the earlier reports what happened to their findings (`fixed: what, where`, `declined: why`) and gives the reviewer the files that still have open ones. The reviewer first looks at the code, then rechecks each open or fixed finding: is the problem gone, is the fix logical and complete, did it break anything. Unfixed ones go into the new report, and the old file says `moved`, so an open finding lives in one place. Only facts and the developer's decisions are passed on, never an opinion that a fix is right |
| Project map (`MAP_PATH`, `_map_pointer`, `exclude_from_git`; `agents/analyst.md`, `skills/map`) | `/collab:map [focus]`: the skill surveys the repository, analyzes it alone (up to ~5,000 lines of source code) or with 3–5 parallel read-only `collab:analyst` agents by area (stack/infra, entry points/API, data, domain logic, integrations/async), verifies key claims and writes `.collab/project-map.md`. `run()` adds `/.collab/` to `.git/info/exclude`; `decide_session_start` points every new session to it |
| Claude's folder (`COLLAB_DIR`, `in_collab_dir`, `collab_file_target`) | Everything under `.collab/` is Claude's analysis and documents, not code. `decide_pre_tool_use` lets Write/Edit into it through in every stage, before the plan-pause and branch checks (the reviewer notes are denied earlier); shell writes into it pass as `safe_target` (redirects and `tee`) at `discussing` and on a pause, file commands (`mkdir`, `rmdir`, `touch`, `rm`, `mv` with every argument inside it, `cp` with the destination inside it) pass as `own_target` (`_own_file_command`; never the folder itself or a pattern directly in it, which would take the reviewer notes; not after `cd` or through `xargs`), and `shell_content_write_reason` does not count them (`_inside_project`). `decide_post_tool_use` does not track these files; `run()` adds `/.collab/` to `.git/info/exclude` after each such write. Symlinks are resolved: `.collab/x -> ../src` opens nothing, and a `.collab` that is itself a symlink is not treated as the folder |
| Reviewer notes (`NOTES_PATH`, `write_reviewer_note`) | `/collab:note <rule>`: `decide_command` validates and returns a `("note", text)` journal entry; `run()` appends the text word for word to `.collab/reviewer-notes.md` and adds `/.collab/` to `.git/info/exclude` (found with `git rev-parse --git-path`, so worktrees work). `PreToolUse` denies Claude's Write/Edit of the file and shell writes naming it, in every stage; reading is allowed |
| Git gate (`_git_calls`, `_grant_allows`, `_git_denied`, `git_grant` in `SessionState`) | In every stage but `off`, `PreToolUse` rejects git calls whose action is in `git_gated` (`gate.json`) unless `git_grant` covers them. `/collab:commit` (one commit, no `--amend`), `/collab:push [branch]` (one push into that branch or, without one, the current branch; never forced) and `/collab:git <command>` (one call of that action, any flags) set the grant. It is spent by the git call it allows (`PostToolUse`) or dropped on the developer's next non-command prompt. While a grant is active, other git calls (staging) pass the discussion and plan-pause gates |
| Branch check (`Branch`, `_git`, `current_branch`, `fetch_upstream`, `compare_with_upstream`, `fast_forward`, `check_branch`; `branch_fetched_at`, `branch_pending`, `branch_seen` in `SessionState`) | `run()` calls `check_branch` on every `UserPromptSubmit` before the status line is built (it does I/O, so it is not a `decide_*`). It fetches only the upstream ref (`git fetch <remote> <ref> --no-tags`) at most every `fetch_interval_seconds`, and always for `/collab:agree|plan|skip|resume|before-changes`; git runs without terminal prompts, in its own session (POSIX), killed as a group after `fetch_timeout_seconds`. Behind with no local commits and no uncommitted changes to the incoming files → `git merge --ff-only` with the repository's hooks off, and a context + `systemMessage` listing the incoming commits and files. Otherwise `branch_pending` = the upstream commit: `PreToolUse` denies project writes in `agreed`/`skipped` until the developer's next message, which moves it to `branch_seen` so the same commits are not asked about twice. Skipped in `off`, without an upstream, on a detached HEAD, when the fetch fails |
| `agents/impact.md`, `skills/before-changes` (not hook code) | `/collab:before-changes` (no arguments): Claude takes the current plan (tasks via `TaskList`/`TaskGet`, else the plan in the conversation), lists what it changes (contract vs internal items), checks a local change itself or launches up to 3 parallel read-only `collab:impact` agents by area, verifies their findings, explains for each why it would break, and updates the plan: `TaskUpdate` descriptions / `TaskCreate` for tasks, the whole plan rewritten for a plan in the conversation; items beyond an existing agreement are put to the developer. `decide_command` only adds a "don't change files" note and the status; the stage stays as is |
| Plan mode (`planned`, `paused`, `stage_anchors` in `SessionState`) | `/collab:plan` opens the unit like `agree` and starts paused; `PostToolUse` on `TaskUpdate → completed` pauses again; while paused, `PreToolUse` denies project writes, shell writes and `TaskUpdate` to `in_progress`/`completed`; the developer's next non-command prompt (`decide_user_prompt`) lifts the pause and resets the stage's files |

**Why Python and the standard library:** readable code for the team, built-in `json`/`re`/`unittest`, no dependencies or installation. The `bash + jq` alternative is shorter but harder to read and test, and `jq` isn't available everywhere.

**Launching via `scripts/run_hook.sh`:** the interpreter has different names (`python3` on macOS/Linux, `python` or `py -3` on Windows, where `python3` may be a Microsoft Store shortcut). The wrapper checks the candidates once (`python -c` with a version check ≥ 3.9) and caches the found command in `${CLAUDE_PLUGIN_DATA}/python-command`; after that it only runs `command -v`, with no extra Python launch. No Python → writes are denied for `PreToolUse` (fail closed). The cost: Windows needs Git Bash, since Claude Code runs shell hooks through it.

**Windows:** `PowerShell` is the second shell tool (`SHELL_TOOLS`), with its own heuristic `powershell_write_reason` (the `powershell` section in `gate.json`); stdin/stdout are explicitly UTF-8, JSON output is ASCII-escaped; paths are normalized (`_native_path`, `_mentions_path`).

**Why one script instead of six:** all events share state, config and response format; one module avoids duplicating them.

## 4. Options considered and rejected

| Option | Why rejected |
|---|---|
| **A. Instructions only** (output style / skill / CLAUDE.md) | Fails the main requirement "nothing gets written before agreement": under pressure ("just write the code") the model sometimes writes right away. Instructions remain, but as a quality layer, not a control layer |
| **C. Gate + LLM judge** (prompt/agent hooks judge "was it a real discussion") | The judge makes mistakes itself → false blocks annoy the team; latency and cost on every message; the developer is the best judge of discussion quality. Instead of a judge — a restatement in their own words in `/collab:agree` |
| **Agreement by keyword** ("agreed") | Within a week it becomes a reflexive "ok". A restatement of ≥ 6 words turns entering implementation into a comprehension exercise |
| **Unit-of-work boundary by file paths** (`/collab:agree` lists allowed files) | More reliable, but gets in the way in practice: you can't predict up front that a test or config will need a fix. Chosen instead: a boundary "at the final review" + a rule about unrelated tasks |
| **Explanations only as a rule in text** | Testing showed the model ignored the "explain before writing" rule twice (manual run and eval scenario 06): it wrote several files silently and explained everything only in the final review |
| **"Explain first": reject the first write to each file until Claude writes an explanation** | The only option that guarantees text *before* the change, but: an extra round-trip per file, a "blocked by hook" line in the terminal, and it fires even when Claude has already explained (the hook can't see the response text). The developer chose a smoother option: a post-write reminder + "In plain words" pseudocode |
| **Off switch across sessions** | Developers who need the plugin most would stay in classic mode forever. Chosen: only until end of session, with a reason |
| **Inject mode rules into every message** | The text piles up in context and wastes tokens. The mode is delivered at start/compaction/switch; the status as a short line |
| **Rules in SessionStart context instead of an output style** | Then `/collab:off` could "remove" them only for new sessions, and after compaction the rules would have to be re-delivered; an output style also has a stronger position in the system prompt. An output style with `keep-coding-instructions: true` adds the process without removing Claude Code's standard engineering instructions |

## 5. Reusability

- Nothing is tied to a stack: the rules say "study the project's structure, stack and conventions", and the example constructs (generators, DI, ORM) are only guides for explanation depth.
- Distribution is a git marketplace repository; enabling it in a project takes two lines in `.claude/settings.json`.
- Developer settings (`default_mode`) are stored with the developer, not in the project.
