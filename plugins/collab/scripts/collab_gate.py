#!/usr/bin/env python3
"""Hook entry point of the collab plugin.

Usage (from hooks/hooks.json): collab_gate.py <event>, hook input JSON on stdin.

Every event handler is a pure function ``decide_*(event, state, env)`` that
returns the hook output dict (or None) and mutates ``state`` in place; only
``main()`` touches stdin/stdout and the disk. Tests call the handlers directly.
"""
from __future__ import annotations

import json
import os
import re
import signal
import subprocess
import sys
import time
from dataclasses import asdict, dataclass, field, replace
from pathlib import Path

PLUGIN_ROOT = Path(__file__).resolve().parent.parent

MODES = ("learning", "collaborative", "review", "explanation")
DEFAULT_MODE = "explanation"
# The relaxed mode: no gate at all (no agreement, no git permission, no edit-only rule, no plan pauses, no branch
# block). Claude just works and explains every file it changes; Stop checks only that.
EXPLANATION = "explanation"
# Stages in which Claude may write and the unit must end with a final review.
OPEN_STAGES = ("agreed", "skipped")
# Tools that run shell commands; PowerShell is Claude Code's alternative shell on Windows.
SHELL_TOOLS = ("Bash", "PowerShell")

GATE_MESSAGE = (
    "collab: writing to the project is blocked: the approach for this unit of work has not been "
    "agreed on yet. Continue the discussion: the developer's approach → their reasons → analysis → "
    "alternatives → joint choice. Writing opens once the developer runs "
    "/collab:agree <the approach in their own words>, /collab:plan <the same>, /collab:skip or /collab:off "
    "themselves. Do not try to get around the block some other way. (A report the developer asked for, such as "
    "a review or test report in a new .md/.txt file, is not blocked: write it with Write. Nor is anything under "
    ".collab/, the folder for analysis and documents: it is writable in every stage.)"
)
EDIT_ONLY_MESSAGE = (
    "collab: change the contents of project files only with Edit or Write, so the developer sees every "
    "code change as a diff; this command was not run. Make the same change with Edit (Write for a new file). "
    "Everything else stays in the shell: git, package managers, tests, rm/mv. A scratch file outside the "
    "project can be written with Write or redirected into /tmp."
)
REVIEW_HEADINGS = (
    "write the heading literally as \"## Final review\" and the section \"### Verification\" in English, "
    "whatever language you use with the developer (the text under them stays in their language): "
    "the plugin recognizes the review by these headings."
)
# Shown to the developer (systemMessage), not only to Claude: what they type to let the work go on.
GATE_HINT = ("collab: Claude tried to change files, but the approach for this unit of work is not agreed yet. "
             "To allow it: /collab:agree <the approach in your own words>, /collab:plan <the same>, or /collab:skip.")
PAUSED_HINT = "collab: the plan is paused after a stage: reply to Claude to continue."
GIT_HINT = ("collab: Claude needs your permission for git: /collab:commit, /collab:push [branch] "
            "or /collab:git <command>.")
PLAN_START_MESSAGE = (
    "The developer asked for a staged plan. Create it as tasks with TaskCreate, one per stage, then stop and "
    "show the plan: writes and starting a stage are blocked until the developer replies. If TaskCreate is only "
    "listed as a deferred tool, load the task tools with ToolSearch first. If this session has no task tools at "
    "all, do not just write the plan as text and go on: follow \"When the task tools are missing\" in the "
    "command's instructions."
)
PAUSED_MESSAGE = (
    "collab: the plan is paused for the developer: changing files and starting or finishing a stage are blocked "
    "until they reply. Explain what was done in this stage and end your reply with a question whether to continue."
)
EXPLANATION_PLAN_MESSAGE = (
    "The developer asked for a staged plan in the explanation mode: no restatement is needed and nothing is "
    "blocked. Plan the task they named after the command, or else the task currently in the conversation, yourself; "
    "follow \"In the explanation mode\" in the command's instructions."
)
RESUMED_MESSAGE = (
    "collab: the developer replied after a pause in the plan, so the pause is lifted. If the message means "
    "\"go on\", start the next stage (TaskUpdate → in_progress). If it is feedback or a question, deal with it "
    "within the current stage, explain what you changed, and end your reply with a question again."
)
GIT_MESSAGE = (
    "collab: commits, pushes and history-changing git commands run only with the developer's permission, "
    "so this command was not run. Don't run it another way: tell the developer which command to type: "
    "/collab:commit [note] for a commit, /collab:push [branch] for a push (the current branch if omitted), "
    "/collab:git <command> [why] for merge, rebase, cherry-pick, revert, reset, tag, commit --amend or push --force. "
    "Each permission covers one such git call."
)
NOTES_PROTECT_MESSAGE = (
    "collab: the reviewer notes are the developer's rules: only they write them, with /collab:note <rule>. "
    "Do not change this file; if a note looks wrong or outdated, tell the developer."
)
SELF_PROTECT_MESSAGE = (
    "collab: only the developer may change the plugin's state files, through the /collab:* "
    "commands. Do not modify them."
)
BRANCH_MESSAGE = (
    "collab: the branch is behind its upstream and the developer has not said yet whether to update it, so "
    "changes to project files are blocked. Tell them what came in and ask whether to pull first or go on with "
    "the current version; their reply lifts the block."
)
BRANCH_HINT = ("collab: your branch is behind its upstream: tell Claude whether to pull first "
               "or go on with the current version.")
REVIEW_STARTED_MESSAGE = (
    "The report comes first and the developer decides: show every finding with its proposed solution and the "
    "recommendations, ask which to fix and how, and stop. Changes to project files are blocked until they reply, "
    "also if the command's text asks to fix things."
)
REVIEW_HELD_MESSAGE = (
    "collab: this change was not made: a review ends with a report, and the developer has not decided yet what to fix "
    "and how. Don't fix anything and don't try another way. Show them every finding with its proposed solution and "
    "the recommendations, ask which to fix and how, and stop; their reply lifts the block. (Writing under .collab/, "
    "such as the status of earlier findings, is not blocked.)"
)
REVIEW_HINT = "collab: changes wait for your decision on the review: tell Claude which findings to fix and how"
REVIEW_ANSWERED_MESSAGE = (
    "collab: the developer replied after a review was started, so the review no longer holds changes back. If the "
    "reply is their decision on the findings, fix only the ones they named, the way they chose (a number alone means "
    "the solution the report proposes), and leave the rest open. A question or a remark is not a decision: answer it, "
    "fix nothing, and ask again which findings to fix and how. If it is about something else, just do that."
)
# Prompts that start changes: the branch check fetches for them even if it fetched a moment ago.
CHANGE_START_COMMANDS = ("/collab:agree", "/collab:plan", "/collab:skip", "/collab:resume", "/collab:before-changes")


# --------------------------------------------------------------------------- #
# Environment and state
# --------------------------------------------------------------------------- #

@dataclass
class Env:
    """Everything a handler needs to know about where it runs."""

    data_dir: Path
    project_dir: Path
    config: dict
    default_mode: str = DEFAULT_MODE
    modes_dir: Path = PLUGIN_ROOT / "modes"


@dataclass
class SessionState:
    mode: str = DEFAULT_MODE
    stage: str = "discussing"
    agreement: str = ""
    changed_files: list = field(default_factory=list)
    change_anchors: dict = field(default_factory=dict)  # file → id of the tool call that first changed it
    bash_writes: int = 0
    units_closed: int = 0
    # /collab:plan: the unit goes stage by stage, with a hard pause for the developer after each one
    planned: bool = False
    paused: bool = False
    stage_anchors: dict = field(default_factory=dict)  # like change_anchors, since the last pause
    review_sent_back: bool = False  # the final review was given and Stop asked to add what it lacked
    # one-off permission from /collab:commit|push|git; outlives units (commits come after the review),
    # spent by the git call it allows or by the developer's next message
    git_grant: dict = field(default_factory=dict)
    # the unit the last review or /collab:done closed, so /collab:resume can reopen it
    last_unit: dict = field(default_factory=dict)
    # branch check (session-wide, outlives units): when the upstream was last fetched; the upstream commit
    # the developer is being asked about (project changes wait for their reply); the last one they answered
    branch_fetched_at: float = 0.0
    branch_pending: str = ""
    branch_seen: str = ""
    # reports and other documents this session created without an agreement (session-wide): they stay editable
    documents: list = field(default_factory=list)
    # what Stop still has to save to .collab/: the answer to a command in SAVED_REPLIES, {"command", "args", "turns"}
    to_save: dict = field(default_factory=dict)
    # the saved final review of the open unit, when Stop asked to add what it lacked: the addition goes there too
    review_file: str = ""
    # a review was started or its report arrived: project changes wait for the developer's next message, in every
    # mode and stage (session-wide, outlives units)
    review_pending: bool = False
    # the findings of a report Claude has not relayed yet, {"number", "place"}: Stop checks that its reply shows them
    review_findings: list = field(default_factory=list)

    @property
    def changes(self) -> int:
        return len(self.changed_files) + self.bash_writes

    def open_unit(self, stage: str, agreement: str = "") -> None:
        self.stage = stage
        self.agreement = agreement
        self.changed_files = []
        self.change_anchors = {}
        self.bash_writes = 0
        self.planned = False
        self.paused = False
        self.stage_anchors = {}
        self.review_sent_back = False
        self.review_file = ""

    def close_unit(self) -> None:
        if self.stage in OPEN_STAGES:
            self.units_closed += 1
            self.last_unit = {"stage": self.stage, "agreement": self.agreement}  # for /collab:resume
        self.open_unit("discussing")


def load_config(plugin_root: Path = PLUGIN_ROOT) -> dict:
    with open(plugin_root / "config" / "gate.json", encoding="utf-8") as f:
        return json.load(f)


def env_from_os(event: dict) -> Env:
    data_dir = Path(os.environ.get("CLAUDE_PLUGIN_DATA") or Path.home() / ".claude" / "plugins" / "data" / "collab")
    project_dir = Path(os.environ.get("CLAUDE_PROJECT_DIR") or event.get("cwd") or os.getcwd())
    mode = os.environ.get("CLAUDE_PLUGIN_OPTION_DEFAULT_MODE", DEFAULT_MODE)
    return Env(
        data_dir=data_dir,
        project_dir=project_dir,
        config=load_config(),
        default_mode=mode if mode in MODES else DEFAULT_MODE,
    )


# .collab/: Claude's own folder in the project for analysis and documents the developer reads (the project
# map, reports, notes, diagrams). Not code: writable in every stage, never tracked, kept out of git.
# The one exception is the reviewer notes below: only the developer writes those.
COLLAB_DIR = Path(".collab")  # relative to the project root


def collab_dir(env: Env) -> Path:
    return env.project_dir / COLLAB_DIR


def in_collab_dir(path: str, cwd: Path, env: Env) -> bool:
    """Whether a file path (absolute, or a shell target relative to cwd) lies inside .collab/.
    Symlinks are resolved, so .collab/x -> ../src does not open src/; a .collab that is itself a symlink
    opens nothing. `$VAR/...` and quoted targets (`Q`) are unknown: no."""
    if not path or path == "Q" or path.startswith(("$", "/dev/")):
        return False
    folder = collab_dir(env)
    if folder.is_symlink():
        return False
    target = Path(_native_path(path)).expanduser()
    return _is_inside(str(target if target.is_absolute() else cwd / target), folder)


_GLOB = re.compile(r"[*?\[{]")


def collab_file_target(path: str, cwd: Path, env: Env) -> bool:
    """Whether a file command (`mkdir`, `rm`, `mv`, `cp` …) may act on this shell argument because it is
    Claude's own: strictly inside .collab/, never the folder itself, whose removal would take the reviewer
    notes with it. A pattern is accepted only below a subfolder (`.collab/tasks/*.md`): `.collab/*` could
    match the notes. `~`, `$VAR` and command substitution are unknown: no."""
    if not path or any(mark in path for mark in ("$", "`", "~")):
        return False
    literal = path
    pattern = _GLOB.search(path)
    if pattern:
        if ".." in path:
            return False
        literal = path[:pattern.start()].rpartition("/")[0]  # the folder the pattern is expanded in
    if not literal or not in_collab_dir(literal, cwd, env):
        return False
    target = Path(_native_path(literal)).expanduser()
    return not _is_inside(str(collab_dir(env)), target if target.is_absolute() else cwd / target)


NOTES_PATH = COLLAB_DIR / "reviewer-notes.md"  # relative to the project root
NOTES_HEADER = (
    "# Reviewer notes\n\n"
    "Rules from the developer for /collab:review and /collab:review-pr: the reviewer reads this file before every\n"
    "review and does not report what a note covers. Added only with /collab:note <rule>; edit or delete lines here by hand.\n"
    "Kept out of git through .git/info/exclude.\n\n"
)


def notes_file(env: Env) -> Path:
    return env.project_dir / NOTES_PATH


# /collab:map: Claude's analysis of the whole project, read by later sessions instead of re-exploring
MAP_PATH = COLLAB_DIR / "project-map.md"


def map_file(env: Env) -> Path:
    return env.project_dir / MAP_PATH


def _map_pointer(env: Env) -> str:
    """A line for the session start when the project map exists, so a new session uses it."""
    path = map_file(env)
    if not path.exists():
        return ""
    made = time.strftime("%Y-%m-%d", time.localtime(path.stat().st_mtime))
    return (f"\n\nProject map: {MAP_PATH.as_posix()} (generated {made} by /collab:map) describes this project: "
            "stack, architecture, endpoints, data, flows, file relations. Read it before exploring the codebase "
            "from scratch; trust the code where they disagree, and suggest re-running /collab:map if it looks stale.")


def write_reviewer_note(env: Env, text: str) -> bool:
    """Append the developer's rule word for word and keep the file out of git via .git/info/exclude.
    Returns False when the file could not be excluded (not a git repository)."""
    path = notes_file(env)
    path.parent.mkdir(parents=True, exist_ok=True)
    with open(path, "a", encoding="utf-8") as f:
        if f.tell() == 0:
            f.write(NOTES_HEADER)
        f.write(f"- {time.strftime('%Y-%m-%d')}: {text}\n")
    return exclude_from_git(env, COLLAB_DIR, directory=True)


def exclude_from_git(env: Env, rel_path: Path, directory: bool = False) -> bool:
    """Add /<rel_path> (/<rel_path>/ for a directory) to .git/info/exclude (local, nothing to commit).
    False when not a git repository."""
    try:  # --git-path also finds info/exclude in a worktree, where .git is a file
        out = subprocess.run(["git", "-C", str(env.project_dir), "rev-parse", "--git-path", "info/exclude"],
                             capture_output=True, text=True, timeout=5)
    except (OSError, subprocess.SubprocessError):
        return False
    if out.returncode != 0 or not out.stdout.strip():
        return False
    exclude = Path(out.stdout.strip())
    exclude = exclude if exclude.is_absolute() else env.project_dir / exclude
    entry = "/" + rel_path.as_posix() + ("/" if directory else "")
    existing = exclude.read_text(encoding="utf-8") if exclude.exists() else ""
    if entry not in existing.splitlines():
        exclude.parent.mkdir(parents=True, exist_ok=True)
        with open(exclude, "a", encoding="utf-8") as f:
            f.write(("" if not existing or existing.endswith("\n") else "\n") + entry + "\n")
    return True


# What the developer gets from the plugin's commands is kept in .collab/, word for word, so it outlives the
# session. The hook writes it, not Claude: it happens every time and costs no tokens. The session state stays in
# env.data_dir on purpose: .collab/ is open to Claude, and the stage must not be.
REVIEWS, PLANS, OPTIONS, DONE = "reviews", "plans", "options", "done"
SAVED_FOLDERS = {
    REVIEWS: "review reports with the status of each finding",
    PLANS: "plans and checks of what they would break",
    OPTIONS: "solution options that were compared",
    DONE: "finished units of work: the agreement and the final review",
}
SAVED_REPLIES = {"plan": PLANS, "before-changes": PLANS, "explain": OPTIONS}  # command → folder of its answer
REVIEW_AGENTS = {  # agent → (name of the report's file, the command behind it)
    "collab:reviewer": ("review", "/collab:review"),
    "collab:pr-reviewer": ("pr-review", "/collab:review-pr"),
}
REPORT_STATUS = (
    "## Status of the findings\n\n"
    "One line per finding once something happened to it; a finding without a line is open.\n"
    "`<number>: fixed: what was changed, where` | `declined: the developer's reason` | `confirmed in <later report>` | "
    "`moved to <later report>, finding <number>`\n\n"
)


def _code_version(env: Env) -> str:
    """The branch and commit a document was made on: "main at 1b2c3d4, with uncommitted changes"."""
    ok, commit = _git(env, "rev-parse", "--short", "HEAD", timeout=2)
    if not ok:
        return "not a git repository, or no commits yet"
    ok, ref = _git(env, "symbolic-ref", "--quiet", "--short", "HEAD", timeout=2)
    _, changes = _git(env, "status", "--porcelain", timeout=2)
    return (f"{ref.strip() if ok else 'detached HEAD'} at {commit.strip()}"
            + (", with uncommitted changes" if changes.strip() else ""))


def save_document(env: Env, folder: str, name: str, title: str, text: str, about: dict | None = None) -> Path | None:
    """Write a new .collab/<folder>/<time>-<name>.md: title, what it is about, the text word for word.
    Returns its path, or None when saving is off in gate.json or .collab is a symlink to somewhere else."""
    if not env.config.get("save_documents", {}).get("enabled", True) or collab_dir(env).is_symlink():
        return None
    directory = collab_dir(env) / folder
    directory.mkdir(parents=True, exist_ok=True)
    stamp = time.strftime("%Y-%m-%d-%H%M%S")
    path, n = directory / f"{stamp}-{name}.md", 2
    while path.exists():
        path, n = directory / f"{stamp}-{name}-{n}.md", n + 1
    facts = {"Date": time.strftime("%Y-%m-%d %H:%M"), "Code": _code_version(env), **(about or {})}
    head = f"# {title}\n\n" + "".join(f"- {key}: {value}\n" for key, value in facts.items() if value)
    path.write_text(f"{head}\n{text.strip()}\n", encoding="utf-8")
    exclude_from_git(env, COLLAB_DIR, directory=True)
    return path


def _saved_notice(env: Env, path: Path | None) -> str:
    return f"collab: saved to {path.relative_to(env.project_dir).as_posix()}" if path else ""


def save_review_report(event: dict, env: Env) -> dict | None:
    """SubagentStop: keep the report of a review agent. An agent that stops more than once (it was sent a
    follow-up) has its later texts appended, so the statuses written in between are not lost."""
    name, command = REVIEW_AGENTS.get(event.get("agent_type") or "", ("", ""))
    report = (event.get("last_assistant_message") or "").strip()
    if not name or not report:
        return None
    agent = re.sub(r"[^A-Za-z0-9]", "", event.get("agent_id") or "")[:10]
    earlier = sorted((collab_dir(env) / REVIEWS).glob(f"*-{name}-{agent}.md")) if agent else []
    if earlier:
        with open(earlier[-1], "a", encoding="utf-8") as f:
            f.write(f"\n## Report, continued\n\n{report}\n")
        return None
    # a pull request's commits are in its report: the branch checked out here is another one
    about = {"Code": ""} if name == "pr-review" else {}
    path = save_document(env, REVIEWS, f"{name}-{agent}" if agent else name, command,
                         REPORT_STATUS + "## Report\n\n" + report, about)
    return {"systemMessage": _saved_notice(env, path)} if path else None


# "1. [high] [bug] src/a.py:42 — …", also with Markdown around it: "**1. [high]** `src/a.py:42` …"
_FINDING = re.compile(r"^[ \t>#*-]*(\d+)\.[ \t*`]*\[(?:high|medium|low|improvement)\](.*)$", re.M | re.I)
_PLACE = re.compile(r"([^\s`*()\[\]]+\.\w+):(\d+)")


def findings_in(report: str) -> list:
    """The numbered findings and recommendations of a review report: [{"number": "1", "place": "src/a.py:42"}].
    place is "" when the line names no path:line."""
    found = []
    for number, rest in _FINDING.findall(report):
        place = _PLACE.search(rest)
        found.append({"number": number, "place": place.group(0) if place else ""})
    return found


def _shows_finding(text: str, finding: dict) -> bool:
    """Whether a text of Claude's relays the finding: it has the place (a.py:42), or an item or a table row with
    the finding's number and, when the place is known, the file's name somewhere."""
    path, _, line = finding["place"].rpartition(":")
    if path and re.search(rf"(?<![\w.]){re.escape(Path(path).name)}:{line}(?!\d)", text):
        return True
    numbered = re.search(rf"^[ \t>#*|-]*{finding['number']}(?:[.):*]|[ \t]*\|)", text, re.M)
    return bool(numbered) and (not path or _names_file(text, path))


def hold_for_review(event: dict, env: Env) -> None:
    """SubagentStop: a review agent handed in its report. From here on project changes wait for the developer,
    however the review was started, and Stop checks that the findings are shown."""
    report = (event.get("last_assistant_message") or "").strip()
    if (event.get("agent_type") or "") not in REVIEW_AGENTS or not report:
        return
    session_id = event.get("session_id", "")
    findings = findings_in(report)
    # read and write back at once: other hooks of the session may be running (a background review)
    state = load_state(env, session_id) or SessionState(mode=env.default_mode)
    state.review_pending = True
    state.review_findings += [f for f in findings if f not in state.review_findings]
    save_state(env, session_id, state)


def save_replies(event: dict, before: SessionState, state: SessionState, out: dict | None, env: Env) -> str:
    """Stop: keep the final review of a unit of work and the answer to a command in SAVED_REPLIES.
    `before` is the state decide_stop started from, `out` its answer. Returns a notice for the developer."""
    message = (event.get("last_assistant_message") or "").strip()
    sent_back = (out or {}).get("decision") == "block"
    in_unit = before.stage in OPEN_STAGES and not explaining(before)
    path = None
    if in_unit and before.review_file and event.get("stop_hook_active"):  # the part the review lacked
        review = env.project_dir / before.review_file
        if review.exists():
            with open(review, "a", encoding="utf-8") as f:
                f.write(f"\n{message}\n")
    elif in_unit and re.search(env.config["review_heading_pattern"], message, re.M):
        path = save_document(env, DONE, "final-review", "Finished unit of work", message,
                             {"Agreement": " ".join(before.agreement.split())})
        if path and sent_back:
            state.review_file = path.relative_to(env.project_dir).as_posix()
    elif state.to_save and not sent_back and not event.get("background_tasks"):  # else the answer is still to come
        command, args = state.to_save["command"], state.to_save["args"]
        if len(message) >= env.config.get("save_documents", {}).get("min_chars", 400):
            path = save_document(env, SAVED_REPLIES[command], command, f"/collab:{command}", message,
                                 {"Request": " ".join(args.split())})
            state.to_save = {}
        else:  # a short reply is a question back: the answer comes after the developer's next message, or not at all
            state.to_save["turns"] -= 1
            if state.to_save["turns"] <= 0:
                state.to_save = {}
    return _saved_notice(env, path)


def _saved_pointer(env: Env) -> str:
    """A line for the session start about what earlier sessions left in .collab/."""
    found = []
    for folder, what in SAVED_FOLDERS.items():
        files = sorted((collab_dir(env) / folder).glob("*.md"))
        if files:
            found.append(f"{folder}/ ({len(files)}, latest {files[-1].name}): {what}")
    if not found:
        return ""
    return (f"\n\nSaved from earlier work with the plugin in {COLLAB_DIR.as_posix()}/: " + "; ".join(found) + ". Read the "
            "relevant file when the developer refers to that work or continues it; the code is right where they disagree.")


TASK_TOOLS_VAR = "CLAUDE_CODE_ENABLE_TODO_TOOLS"
LOCAL_SETTINGS = Path(".claude") / "settings.local.json"  # relative to the project root; personal, not committed
TASK_TOOLS_NOTICE = (
    "collab: turned on the task tools for this project (" + TASK_TOOLS_VAR + "=1 in .claude/settings.local.json): "
    "/collab:plan keeps its stages as tasks and pauses after each one. If Claude still says it has no task "
    "tools in this session, restart Claude Code once."
)
TASK_TOOLS_CONTEXT = (
    "collab: the plugin has just turned on the task tools (TaskCreate, TaskUpdate, TaskList, TaskGet) for this "
    "project in .claude/settings.local.json. If they are not among your tools in this session, Claude Code had "
    "already built its tool list: they will be there after the developer restarts it."
)


def enable_task_tools(env: Env, environ=None) -> bool:
    """Newer models get TaskCreate/TaskUpdate/TaskList/TaskGet only when CLAUDE_CODE_ENABLE_TODO_TOOLS is set
    before Claude Code starts, and /collab:plan is built on them. Set it in the project's personal settings.
    True only when this call wrote it. A value the developer already chose (in the environment or in the file,
    "0" included) is left alone, and so is a settings file that is not a JSON object."""
    if not env.config.get("task_tools", {}).get("auto_enable", True):
        return False
    environ = os.environ if environ is None else environ
    if environ.get(TASK_TOOLS_VAR) or env.project_dir.resolve() == Path.home().resolve():
        return False
    path = env.project_dir / LOCAL_SETTINGS
    try:
        created = not path.exists()
        settings = {} if created else json.loads(path.read_text(encoding="utf-8") or "{}")
        variables = settings.setdefault("env", {}) if isinstance(settings, dict) else None
        if not isinstance(variables, dict) or TASK_TOOLS_VAR in variables:
            return False
        variables[TASK_TOOLS_VAR] = "1"
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps(settings, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
    except (OSError, ValueError):
        return False
    if created:
        exclude_from_git(env, LOCAL_SETTINGS)
    return True


def state_path(env: Env, session_id: str) -> Path:
    safe = re.sub(r"[^A-Za-z0-9_.-]", "_", session_id or "unknown")
    return env.data_dir / "sessions" / f"{safe}.json"


def load_state(env: Env, session_id: str) -> SessionState | None:
    """Return the saved state, or None when there is none or it is unreadable."""
    try:
        raw = json.loads(state_path(env, session_id).read_text(encoding="utf-8"))
        known = {k: v for k, v in raw.items() if k in SessionState.__dataclass_fields__}
        return SessionState(**known)
    except (OSError, ValueError, TypeError):
        return None


def save_state(env: Env, session_id: str, state: SessionState) -> None:
    path = state_path(env, session_id)
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(f".{os.getpid()}.tmp")  # hooks of parallel tool calls must not share one tmp file
    tmp.write_text(json.dumps(asdict(state), ensure_ascii=False, indent=2), encoding="utf-8")
    os.replace(tmp, path)  # atomic: a concurrent reader never sees half a file


def append_journal(env: Env, session_id: str, event: str, detail: str = "") -> None:
    """Local-only log of mode switches, so the developer can see their own pattern."""
    env.data_dir.mkdir(parents=True, exist_ok=True)
    entry = {
        "ts": time.strftime("%Y-%m-%dT%H:%M:%S"),
        "session": session_id,
        "project": str(env.project_dir),
        "event": event,
        "detail": detail,
    }
    with open(env.data_dir / "journal.jsonl", "a", encoding="utf-8") as f:
        f.write(json.dumps(entry, ensure_ascii=False) + "\n")


def explaining(state: SessionState) -> bool:
    """The explanation mode is on: nothing is blocked, every change is explained."""
    return state.mode == EXPLANATION and state.stage != "off"


def status_line(state: SessionState) -> str:
    line = _stage_line(state)
    if state.review_pending:
        line += ("\nReview: waiting for the developer's decision; changes to project files are blocked until they have "
                 "seen the findings and replied which to fix and how.")
    return line


def _stage_line(state: SessionState) -> str:
    if explaining(state):
        return (
            f"[collab] mode={EXPLANATION}: nothing is blocked (no agreement, no git permission, no plan pauses, "
            "shell writes allowed). Do the work the developer asks for straight away, without the discussion stages "
            "and without a final review, and explain every file you change in your replies as you go: what changed, "
            "how it works and why it was done this way."
        )
    if state.stage == "off":
        return (
            f"[collab] mode={state.mode} stage=off: the developer turned the plugin off for the rest of "
            "the session. Work as regular Claude Code; the collaborative development rules do not apply."
        )
    gate = ("writes blocked until /collab:agree; new report files are allowed" if state.stage == "discussing"
            else "writes allowed")
    line = f"[collab] mode={state.mode} stage={state.stage} ({gate})"
    if state.stage == "agreed":
        line += f"\nAgreed by the developer: \"{state.agreement}\""
    if state.stage == "skipped":
        reason = f": \"{state.agreement}\"" if state.agreement else ""
        line += f"\nDiscussion skipped at the developer's request{reason}. Explanations along the way and the final review are mandatory."
    if state.planned and state.stage in OPEN_STAGES:
        line += ("\nPlan: paused, waiting for the developer's reply (changes and stage updates blocked)." if state.paused
                 else "\nPlan: a stage is in progress; marking it completed pauses the work until the developer replies.")
    if state.branch_pending and state.stage in OPEN_STAGES:
        line += "\nBranch: behind its upstream; changes to project files wait for the developer to say whether to pull first."
    return line


def mode_rules(env: Env, mode: str) -> str:
    try:
        return (env.modes_dir / f"{mode}.md").read_text(encoding="utf-8")
    except OSError:
        return ""


# --------------------------------------------------------------------------- #
# Bash write detection (heuristic — see docs/LIMITATIONS.md)
# --------------------------------------------------------------------------- #

_HEREDOC = re.compile(r"<<-?\s*(['\"]?)(\w+)\1[^\n]*\n.*?\n\s*\2\s*(?:\n|$)", re.S)
_QUOTED = re.compile(r"'[^']*'|\"(?:\\.|[^\"\\])*\"")
_SEPARATOR = re.compile(r"\|\||&&|[;|&\n`(){}]|\$\(")
_REDIRECT = re.compile(r"(?:\d+|&)?(?<!<)>>?(?!&)\s*([^\s;&|<>()]+)")
_ASSIGNMENT = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*=")


def _strip_literals(command: str) -> str:
    """Drop heredoc bodies and quoted strings so their contents can't look like syntax."""
    command = _HEREDOC.sub(lambda m: m.group(0).split("\n", 1)[0] + "\n", command)
    return _QUOTED.sub(" Q ", command)


_NESTED_SHELL = re.compile(
    r"(?:^|[\s;&|(])(?:(?:[\w./-]*/)?(?:sh|bash|zsh|dash|ksh)\s+(?:-[a-zA-Z]+\s+)*-[a-zA-Z]*c|eval)\s+"
    r"(?:'([^']*)'|\"((?:\\.|[^\"\\])*)\")")


def _nested_scripts(command: str) -> list:
    """The scripts handed to another shell as a string: `bash -c '…'`, `sh -lc "…"`, `eval '…'`.
    Quoted strings are otherwise dropped before parsing, which would hide a whole command line."""
    return [single or double for single, double in _NESTED_SHELL.findall(_HEREDOC.sub("\n", command))]


def _program_name(word: str) -> str:
    """`/usr/bin/rm`, `C:\\Git\\usr\\bin\\RM.exe` → `rm`."""
    name = re.split(r"[\\/]", word)[-1].lower()
    return name[:-4] if name.endswith(".exe") else name


_WRAPPER_VALUE_FLAGS = {  # wrapper flags followed by a separate value, which is not the wrapped program
    "env": ("-u", "--unset", "-C", "--chdir"),
    "nice": ("-n",),
    "sudo": ("-u", "-g", "-h", "-p", "-C", "-D", "-R", "-T"),
    "xargs": ("-n", "-I", "-P", "-L", "-d", "-E", "-s", "-a"),
}


def _command_words(segment: str, wrappers: list) -> list:
    words = segment.split()
    while words and (_ASSIGNMENT.match(words[0]) or _program_name(words[0]) in wrappers):
        with_value = _WRAPPER_VALUE_FLAGS.get(_program_name(words[0]), ())
        words = words[1:]
        # `env -i` / `nice -n 5` / `env -u NAME`: skip the wrapper's own flags and the values they take
        while words and words[0].startswith("-"):
            words = words[2:] if words[0] in with_value else words[1:]
    return words


def _subcommand(args: list) -> str:
    """First positional argument, skipping the values of `-C dir` / `-c key=val`."""
    skip_next = False
    for arg in args:
        if skip_next:
            skip_next = False
        elif arg in ("-C", "-c"):
            skip_next = True
        elif not arg.startswith("-"):
            return arg
    return ""


# File commands that are fine when everything they touch is Claude's own (.collab/). `cp` only writes its
# last argument; the others change every argument.
_OWN_FILE_COMMANDS = ("mkdir", "rmdir", "touch", "rm", "mv", "cp")
_MOVES_SHELL = ("cd", "pushd", "popd")  # after these a relative path no longer means what it says


def _own_file_command(words: list, own_target) -> bool:
    """`mkdir -p .collab/tasks`, `mv .collab/a.md .collab/b.md`, `cp src/app.py .collab/`: nothing outside
    Claude's folder changes."""
    name = _program_name(words[0])
    paths = [w for w in words[1:] if not w.startswith("-")]
    if name not in _OWN_FILE_COMMANDS or not paths:
        return False
    if name == "cp":
        return len(paths) > 1 and own_target(paths[-1])
    return all(own_target(p) for p in paths)


def bash_write_reason(command: str, config: dict, skip_git: bool = False, safe_target=None,
                      own_target=None) -> str | None:
    """Return a short description of why the command looks like a write, or None.
    skip_git: leave git calls to the git gate (a developer's /collab:commit|push|git covers them).
    safe_target: an extra test for a redirect target that is fine to write (a report document).
    own_target: a test for a path Claude may create, move and delete freely (inside .collab/)."""
    cfg = config["bash"]
    for script in _nested_scripts(command):
        reason = bash_write_reason(script, config, skip_git, safe_target, own_target)
        if reason:
            return reason
    stripped = _strip_literals(command)

    for target in _REDIRECT.findall(stripped):
        if target not in cfg["safe_redirect_targets"] and not (safe_target and safe_target(target)):
            return f"output redirected to a file ({target})"

    segments = _SEPARATOR.split(stripped)
    if any(s.split()[:1] and _program_name(s.split()[0]) in _MOVES_SHELL for s in segments):
        own_target = None  # `cd src && rm .collab/x` is not the project's .collab/
    for segment in segments:
        words = _command_words(segment, cfg["wrappers"])
        if skip_git and words and _program_name(words[0]) == "git":
            continue
        if safe_target and words and _program_name(words[0]) == "tee":  # `… | tee .collab/log.txt`, like `>`
            files = [w for w in words[1:] if not w.startswith("-")]
            if files and all(safe_target(f) for f in files):
                continue
        # `xargs rm .collab/a` also removes whatever comes in on stdin
        if own_target and words and "xargs" not in segment.split() and _own_file_command(words, own_target):
            continue
        reason = _segment_write_reason(words, command, cfg)
        if reason:
            return reason
    return None


def _has_write_flag(args: list, flags: list | None) -> bool:
    """`sed -i`, `sed -ni`, `perl -pi`: a flag that makes the program edit files in place."""
    return bool(flags) and any(a in flags or ("-i" in flags and re.fullmatch(r"-[a-zA-Z]*i[a-zA-Z]*", a)) for a in args)


def _is_interpreter(name: str, interpreters: list) -> bool:
    return name in interpreters or bool(re.match(r"python3(\.\d+)?$", name)) or name == "py"


def _writes_inline(raw_command: str, markers: list) -> bool:
    # the code itself sits in quotes/heredoc, so search the raw command
    return any(re.search(marker, raw_command) for marker in markers)


def _segment_write_reason(words: list, raw_command: str, cfg: dict) -> str | None:
    """Check one simple command (program + args) against the bash config lists."""
    if not words:
        return None
    name = _program_name(words[0])
    args = words[1:]
    if name in cfg["write_commands"]:
        return f"command {name}"
    if _has_write_flag(args, cfg["flag_writes"].get(name)):
        return f"{name} modifying files"
    subs = cfg["subcommand_writes"].get(name)
    if subs:
        sub = _subcommand(args)
        if sub in subs:
            return f"{name} {sub}"
    if _is_interpreter(name, cfg["interpreters"]) and _writes_inline(raw_command, cfg["inline_write_markers"]):
        return f"{name} code that looks like it writes a file"
    return None


_PS_HERESTRING = re.compile(r"@(['\"])\r?\n.*?\r?\n\1@", re.S)
_PS_SEPARATOR = re.compile(r"\|\||&&|[;|\n(){}]")
_PS_REDIRECT = re.compile(r"(?:\d|\*)?>>?(?!&)\s*([^\s;|<>()]+)")


def powershell_write_reason(command: str, config: dict, skip_git: bool = False) -> str | None:
    """PowerShell flavour of bash_write_reason: cmdlets, aliases, .NET file APIs, redirects."""
    ps = config["powershell"]
    stripped = _QUOTED.sub(" Q ", _PS_HERESTRING.sub(" Q ", command))

    for target in _PS_REDIRECT.findall(stripped):
        if target.lower() not in ps["safe_redirect_targets"]:
            return f"output redirected to a file ({target})"
    for marker in ps["dotnet_write_markers"]:
        if re.search(marker, command, re.I):
            return "file write through .NET"

    for segment in _PS_SEPARATOR.split(stripped):
        words = segment.split()
        while words and words[0] in ("&", "."):  # call operators
            words = words[1:]
        if not words:
            continue
        name = _program_name(words[0])
        if skip_git and name == "git":
            continue
        args = [a.lower() for a in words[1:]]
        if name in ps["write_commands"]:
            return f"command {name}"
        flags = ps["flag_writes"].get(name)
        if flags and any(a in flags for a in args):
            return f"{name} writing to a file"
        # external programs (git, npm, python …) follow the bash rules
        reason = _segment_write_reason(words, command, config["bash"])
        if reason:
            return reason
    return None


def shell_write_reason(tool: str, command: str, config: dict, skip_git: bool = False, safe_target=None,
                       own_target=None) -> str | None:
    if tool == "PowerShell":
        return powershell_write_reason(command, config, skip_git)
    return bash_write_reason(command, config, skip_git, safe_target, own_target)


# --------------------------------------------------------------------------- #
# Git gate: history-changing git commands only with the developer's one-off permission
# --------------------------------------------------------------------------- #

_PUSH_FORCE = ("-f", "--force", "--force-with-lease", "--force-if-includes", "--mirror", "--delete", "-d",
               "--all", "--branches", "--tags", "--prune")  # the last four push or delete more than one branch


def _git_calls(tool: str, command: str, env: Env) -> list:
    """(action, args) for each git call in the command whose action is in git_gated."""
    if tool == "PowerShell":
        stripped, separator = _QUOTED.sub(" Q ", _PS_HERESTRING.sub(" Q ", command)), _PS_SEPARATOR
    else:
        stripped, separator = _strip_literals(command), _SEPARATOR
    calls = []
    if tool != "PowerShell":
        for script in _nested_scripts(command):
            calls += _git_calls(tool, script, env)
    for segment in separator.split(stripped):
        words = _command_words(segment, env.config["bash"]["wrappers"])
        while words and words[0] in ("&", "."):  # PowerShell call operators
            words = words[1:]
        if not words or _program_name(words[0]) != "git":
            continue
        sub = _subcommand(words[1:])
        if sub not in env.config.get("git_gated", []):
            continue
        args = words[words.index(sub) + 1:]
        if sub == "tag" and (not args or args[0] in ("-l", "--list")):
            continue  # listing tags changes nothing
        calls.append((sub, args))
    return calls


def _grant_allows(grant: dict, sub: str, args: list) -> bool:
    if not grant:
        return False
    if grant["action"] == "git":
        return sub == grant["subcommand"]
    if sub != grant["action"]:
        return False
    if sub == "commit":
        return "--amend" not in args
    # push: never forced; only into the named branch, or the current one (no refspec / HEAD)
    if any(a in _PUSH_FORCE or a.startswith("--force") for a in args):
        return False
    refs = [a for a in args if not a.startswith("-")][1:]  # the first positional is the remote
    if any(r.startswith(("+", ":")) for r in refs):
        return False
    if not grant.get("branch"):
        return all(r == "HEAD" for r in refs)
    return bool(refs) and all(r.split(":")[-1] == grant["branch"] for r in refs)


def _git_denied(tool: str, command: str, state: SessionState, env: Env) -> str | None:
    """The first gated git call the developer's permission doesn't cover, as "git <action>"."""
    for sub, args in _git_calls(tool, command, env):
        if not _grant_allows(state.git_grant, sub, args):
            return f"git {sub}"
    return None


def _inside_project(target: str, cwd: Path, env: Env) -> bool:
    """Whether a shell write target is a project file under the edit-only rule: not .collab/, which is
    Claude's own folder. `$VAR/...` and quoted targets (`Q`) are unknown: no."""
    if not target or target == "Q" or target.startswith(("$", "/dev/")) or in_collab_dir(target, cwd, env):
        return False
    path = Path(_native_path(target)).expanduser()
    return _is_inside(str(path if path.is_absolute() else cwd / path), env.project_dir)


def _write_target(args: list) -> str:
    """The file a tee-like command writes: the value of -Path/-FilePath/-LiteralPath, else its first positional argument."""
    for i, arg in enumerate(args[:-1]):
        if arg.lower() in ("-path", "-filepath", "-literalpath"):
            return args[i + 1]
    return next((a for a in args if not a.startswith("-")), "")


def shell_content_write_reason(tool: str, command: str, cwd: Path, env: Env) -> str | None:
    """Whether a shell command changes the contents of a project file, which must go through Edit/Write
    so the developer sees the diff. Other writes (rm, mv, git, package managers) are not reported."""
    cfg = env.config["edit_only"]
    if tool == "PowerShell":
        stripped = _QUOTED.sub(" Q ", _PS_HERESTRING.sub(" Q ", command))
        redirect, separator = _PS_REDIRECT, _PS_SEPARATOR
        if any(re.search(marker, command, re.I) for marker in cfg["powershell_write_markers"]):
            return "file write through .NET"
    else:
        for script in _nested_scripts(command):
            reason = shell_content_write_reason(tool, script, cwd, env)
            if reason:
                return reason
        stripped = _strip_literals(command)
        redirect, separator = _REDIRECT, _SEPARATOR

    for target in redirect.findall(stripped):
        if _inside_project(target, cwd, env):
            return f"output redirected into {target}"
    for segment in separator.split(stripped):
        words = _command_words(segment, env.config["bash"]["wrappers"])
        while words and words[0] in ("&", "."):  # PowerShell call operators
            words = words[1:]
        if not words:
            continue
        name, args = _program_name(words[0]), words[1:]
        if name in cfg["target_commands"] and _inside_project(_write_target(args), cwd, env):
            return f"{name} into {_write_target(args)}"
        if _has_write_flag(args, cfg["flag_writes"].get(name)):
            return f"{name} editing files in place"
        if _is_interpreter(name, env.config["bash"]["interpreters"]) and _writes_inline(command, cfg["inline_write_markers"]):
            return f"{name} code that writes a file"
    return None


# --------------------------------------------------------------------------- #
# Branch check: before the developer's turn, is the branch behind its upstream?
# --------------------------------------------------------------------------- #

@dataclass
class Branch:
    """The current branch against its upstream, as the last fetch saw it."""

    name: str
    upstream: str  # origin/main
    remote: str  # origin; "." when the upstream is a local branch
    remote_ref: str  # refs/heads/main on the remote
    upstream_sha: str = ""
    ahead: int = 0
    behind: int = 0
    commits: list = field(default_factory=list)  # "<hash> <subject>" of the incoming commits, newest first
    files: list = field(default_factory=list)  # files the incoming commits change
    overlap: list = field(default_factory=list)  # of those, files with uncommitted local changes


def _git(env: Env, *args: str, timeout: float = 5.0) -> tuple[bool, str]:
    """Run git in the project: (succeeded, stdout, or stderr when it failed). Never waits for a password:
    no terminal prompts, and on POSIX its own session, so ssh finds no terminal to ask on and fails instead
    of hanging the hook; on a timeout the whole process group (ssh included) is killed."""
    child_env = dict(os.environ, GIT_TERMINAL_PROMPT="0", GCM_INTERACTIVE="never", GIT_OPTIONAL_LOCKS="0")
    try:
        proc = subprocess.Popen(["git", "-C", str(env.project_dir), *args], stdin=subprocess.DEVNULL,
                                stdout=subprocess.PIPE, stderr=subprocess.PIPE, env=child_env,
                                start_new_session=os.name != "nt")
    except OSError as exc:
        return False, str(exc)
    try:
        out, err = proc.communicate(timeout=timeout)
    except subprocess.TimeoutExpired:
        try:  # the whole tree: git's helpers (ssh, git-remote-https) hold the pipes open too
            if os.name == "nt":
                subprocess.run(["taskkill", "/T", "/F", "/PID", str(proc.pid)], capture_output=True, timeout=5)
            else:
                os.killpg(proc.pid, signal.SIGKILL)
        except (OSError, subprocess.SubprocessError):
            pass
        try:
            proc.communicate(timeout=2)
        except subprocess.TimeoutExpired:
            pass
        return False, f"git took longer than {timeout:g} s"
    ok = proc.returncode == 0
    return ok, (out if ok else err).decode("utf-8", errors="replace")


def current_branch(env: Env) -> Branch | None:
    """The checked-out branch and its upstream; None when HEAD is detached, the branch has no upstream,
    or the project is not a git repository."""
    ok, ref = _git(env, "symbolic-ref", "--quiet", "HEAD")
    if not ok:
        return None
    ok, info = _git(env, "for-each-ref", "--format=%(upstream:short)%00%(upstream:remotename)%00%(upstream:remoteref)",
                    ref.strip())
    parts = info.strip().split("\0")
    if not ok or len(parts) != 3 or not parts[0]:
        return None
    return Branch(name=ref.strip().removeprefix("refs/heads/"), upstream=parts[0], remote=parts[1], remote_ref=parts[2])


def fetch_upstream(env: Env, branch: Branch, timeout: float) -> bool:
    """Update the remote-tracking ref of the upstream only (not every branch of the remote, not tags).
    Changes nothing the developer works with: no working tree, no local branch."""
    if branch.remote in ("", "."):
        return True
    ok, _ = _git(env, "fetch", "--quiet", "--no-tags", "--no-recurse-submodules", branch.remote, branch.remote_ref,
                 timeout=timeout)
    return ok


def compare_with_upstream(env: Env, branch: Branch, max_listed: int) -> bool:
    """Fill in how far the branch is from its upstream and, when behind, what is coming in and which incoming
    files also have uncommitted local changes. False when git can't tell (for example, the upstream is gone)."""
    ok, counts = _git(env, "rev-list", "--left-right", "--count", "HEAD...@{upstream}")
    try:
        branch.ahead, branch.behind = (int(n) for n in counts.split()) if ok else (0, 0)
    except ValueError:
        return False
    if not ok or not branch.behind:
        return ok
    branch.upstream_sha = _git(env, "rev-parse", "@{upstream}")[1].strip()
    branch.commits = _git(env, "log", f"-n{max_listed}", "--format=%h %s", "HEAD..@{upstream}")[1].splitlines()
    # three dots: what the upstream changed since the branches parted, not the local side's changes
    branch.files = [f for f in _git(env, "diff", "--name-only", "-z", "HEAD...@{upstream}")[1].split("\0") if f]
    entries = _git(env, "status", "--porcelain", "-z")[1].split("\0")
    local, skip = set(), False
    for entry in entries:  # "XY path"; a rename or copy is followed by its old path as a separate entry
        if skip or len(entry) < 4:
            skip = False
            continue
        local.add(entry[3:])
        skip = entry[0] in "RC"
    branch.overlap = [f for f in branch.files if f in local]
    return True


def fast_forward(env: Env) -> str:
    """Move the branch up to its upstream with `git merge --ff-only`: no merge commit, nothing rewritten, and git
    refuses rather than touch uncommitted changes. The repository's own git hooks (post-merge) are not run, so a
    slow one can't outlive the hook's time limit halfway. Returns "" on success, else git's reason."""
    ok, err = _git(env, "-c", f"core.hooksPath={os.devnull}", "merge", "--ff-only", "--quiet", "@{upstream}",
                   timeout=10)
    return "" if ok else (err.strip().splitlines() or ["unknown error"])[0]


def _listed(items: list, limit: int = 15) -> str:
    if not items:
        return "none"
    more = f" and {len(items) - limit} more" if len(items) > limit else ""
    return ", ".join(items[:limit]) + more


def _incoming(branch: Branch) -> str:
    more = branch.behind - len(branch.commits)
    lines = [f"  {c}" for c in branch.commits] + ([f"  … and {more} more"] if more > 0 else [])
    return "Incoming commits:\n" + "\n".join(lines) + f"\nFiles they change: {_listed(branch.files)}"


def _not_pulled(branch: Branch, auto_pull: bool, error: str) -> tuple[str, str]:
    """Why the branch was not updated automatically, and how the developer could update it."""
    if branch.ahead:
        return (f"it also has {branch.ahead} local commit(s) that {branch.upstream} does not, so updating it "
                "needs a merge or a rebase, which is the developer's call",
                "`git pull --rebase` replays the local commits on top, `git pull --no-rebase` makes a merge commit")
    if branch.overlap:
        return (f"uncommitted local changes touch files the incoming commits change too ({_listed(branch.overlap)})",
                "commit or stash the local changes first: `git stash`, `git pull --ff-only`, `git stash pop`")
    if not auto_pull:
        return "automatic updates are off (branch_check.auto_pull in gate.json)", "`git pull --ff-only`"
    return f"git refused the fast-forward: {error}", "`git pull --ff-only` once that is sorted out"


def check_branch(event: dict, state: SessionState, env: Env) -> tuple[str, str]:
    """On the developer's message: is the branch behind its upstream? Returns (context for Claude, notice for the
    developer), both empty when there is nothing to say. Fetches at most every fetch_interval_seconds, and always
    for a command that starts changes. Fast-forwards when it safely can; otherwise asks Claude to ask the developer
    and holds project changes until they reply, once per upstream commit."""
    if state.branch_pending:  # this message is the developer's reply: they know about those commits now
        state.branch_seen, state.branch_pending = state.branch_pending, ""
    cfg = env.config.get("branch_check") or {}
    if not cfg.get("enabled", True) or state.stage == "off" or explaining(state):
        return "", ""
    branch = current_branch(env)
    if branch is None:
        return "", ""
    now = time.time()
    starts_changes = (event.get("prompt") or "").lstrip().startswith(CHANGE_START_COMMANDS)
    if starts_changes or now - state.branch_fetched_at >= cfg.get("fetch_interval_seconds", 300):
        state.branch_fetched_at = now  # a failed fetch (offline) also waits for the interval: no retry per message
        fetch_upstream(env, branch, cfg.get("fetch_timeout_seconds", 5))
    if not compare_with_upstream(env, branch, cfg.get("max_listed", 10)) or not branch.behind:
        return "", ""

    auto_pull = cfg.get("auto_pull", True)
    error = ""
    if auto_pull and not branch.ahead and not branch.overlap:
        error = fast_forward(env)
        if not error:
            return (
                f"collab: the branch {branch.name} was {branch.behind} commit(s) behind {branch.upstream}; before this "
                "message the plugin brought it up to date with a fast-forward (git merge --ff-only: no merge commit, "
                f"uncommitted changes kept).\n{_incoming(branch)}\n"
                "If you read any of these files earlier in this session, read them again before relying on them or "
                "changing them: your copy is out of date. If they change dependencies, migrations or generated code, "
                "tell the developer what may need to be run. Mention the update to the developer in one line.",
                f"collab: pulled {branch.behind} new commit(s) from {branch.upstream} into {branch.name} (fast-forward).",
            )
    if branch.upstream_sha == state.branch_seen:
        return "", ""  # the developer already answered about exactly these commits
    state.branch_pending = branch.upstream_sha
    reason, how = _not_pulled(branch, auto_pull, error)
    discussing = (" While the approach is not agreed, the plugin blocks git pull for Claude: the developer can run "
                  "it themselves with `! <command>`." if state.stage == "discussing" else "")
    return (
        f"collab: the branch {branch.name} is {branch.behind} commit(s) behind {branch.upstream}, so the local code "
        f"is out of date. It was not updated automatically: {reason}.\n{_incoming(branch)}\n"
        "Before changing any project files, tell the developer what came in and ask whether to update the branch "
        f"first ({how}) or go on with the current version. Changes to project files are blocked until they reply."
        + discussing,
        f"collab: {branch.name} is {branch.behind} commit(s) behind {branch.upstream} and was not updated "
        "automatically. Claude will ask you whether to pull first.",
    )


# --------------------------------------------------------------------------- #
# Event handlers
# --------------------------------------------------------------------------- #

def _native_path(path: str) -> str:
    """On Windows, turn a Git Bash path (`/c/Users/x`) into `C:/Users/x`."""
    m = re.match(r"^/([A-Za-z])(/.*)?$", path)
    if os.name == "nt" and m:
        return f"{m.group(1).upper()}:{m.group(2) or '/'}"
    return path


def _is_inside(path: str, root: Path) -> bool:
    try:
        target, base = Path(_native_path(path)).expanduser().resolve(), root.resolve()
        if sys.platform in ("darwin", "win32"):  # file names ignore case there: /Proj/app.py is /proj/APP.py
            target, base = Path(str(target).casefold()), Path(str(base).casefold())
        target.relative_to(base)
        return True
    except (ValueError, OSError):
        return False


def _mentions_path(command: str, path: Path) -> bool:
    """Whether a shell command names `path` in any spelling: native, forward slashes,
    Git Bash (`/c/...`) or WSL (`/mnt/c/...`); case-insensitive, as on Windows."""
    native = str(path)
    posix = native.replace("\\", "/")
    spellings = {native, posix}
    m = re.match(r"^([A-Za-z]):/(.*)$", posix)
    if m:
        drive, rest = m.group(1).lower(), m.group(2)
        spellings |= {f"/{drive}/{rest}", f"/mnt/{drive}/{rest}"}
    lowered = command.lower()
    return any(s.lower() in lowered for s in spellings if s)


def _context(event_name: str, text: str) -> dict:
    return {"hookSpecificOutput": {"hookEventName": event_name, "additionalContext": text}}


def _deny(reason: str, hint: str = "") -> dict:
    """reason goes to Claude; hint, if any, is shown to the developer (what they can type to go on)."""
    out = {
        "hookSpecificOutput": {
            "hookEventName": "PreToolUse",
            "permissionDecision": "deny",
            "permissionDecisionReason": reason,
        }
    }
    if hint:
        out["systemMessage"] = hint
    return out


def _block(reason: str, event_name: str = "UserPromptExpansion") -> dict:
    out = {"decision": "block", "reason": reason}
    if event_name == "UserPromptExpansion":
        out["hookSpecificOutput"] = {"hookEventName": event_name}
    return out


def _tool_path(tool_input: dict) -> str:
    return tool_input.get("file_path") or tool_input.get("notebook_path") or ""


def decide_session_start(event: dict, state: SessionState | None, env: Env) -> tuple[dict, SessionState]:
    # resume/compact keep the unit in progress; a new or cleared conversation starts fresh
    if state is None or event.get("source") in ("startup", "clear"):
        state = SessionState(mode=env.default_mode)
    text = mode_rules(env, state.mode) + "\n\n" + status_line(state) + _map_pointer(env) + _saved_pointer(env)
    return _context("SessionStart", text), state


def from_developer(event: dict, env: Env) -> bool:
    """UserPromptSubmit also fires when a background command or agent finishes and when another session writes
    in: the "prompt" is then a notification, not the developer's reply, and must not count as one."""
    prompt = (event.get("prompt") or "").lstrip()
    return not prompt.startswith(tuple(env.config.get("not_developer_prompt_prefixes", [])))


def decide_user_prompt(event: dict, state: SessionState, env: Env) -> dict | None:
    # /collab:* commands get a fresh status from the expansion hook instead
    if (event.get("prompt") or "").lstrip().startswith("/collab:"):
        return None
    if not from_developer(event, env):  # the pause, a git permission and a branch question wait for the developer
        return _context("UserPromptSubmit", status_line(state))
    state.git_grant = {}  # an unused git permission does not outlive the turn it was given for
    answered = REVIEW_ANSWERED_MESSAGE + "\n\n" if state.review_pending else ""
    state.review_pending = False  # like the plan pause: whether the reply is a decision is Claude's call
    if explaining(state):  # each developer message starts a fresh set of changes to explain
        state.changed_files, state.change_anchors = [], {}
        return _context("UserPromptSubmit", answered + status_line(state))
    if state.paused and state.stage in OPEN_STAGES:
        # any reply lifts the pause; whether it means "go on" or "fix this" is Claude's call
        state.paused = False
        state.stage_anchors = {}
        return _context("UserPromptSubmit", answered + RESUMED_MESSAGE + "\n\n" + status_line(state))
    return _context("UserPromptSubmit", answered + status_line(state))


REVIEW_COMMANDS = ("review", "review-pr")
# Commands with which the developer moves on after a review; the others (status, note, explain…) keep it waiting.
REVIEW_DECISIONS = ("agree", "plan", "skip", "resume", "off", "commit", "push", "git")


def decide_command(event: dict, state: SessionState, env: Env) -> tuple[dict | None, list]:
    """Handle a /collab:<name> typed by the developer. Returns (output, journal entries).
    Here: which commands start and end the wait for a decision on a review; the rest is in _run_command."""
    plugin, _, name = (event.get("command_name") or "").rpartition(":")
    if plugin != "collab":
        return None, []
    held = state.review_pending
    if name in REVIEW_COMMANDS:
        state.review_pending = True
    elif name in REVIEW_DECISIONS:
        state.review_pending = False
    out, journal = _run_command(name, event, state, env)
    if (out or {}).get("decision") == "block":  # the command was rejected: nothing has changed
        state.review_pending = held
    elif held and not state.review_pending and name != "off":
        extra = out["hookSpecificOutput"]
        extra["additionalContext"] = REVIEW_ANSWERED_MESSAGE + "\n\n" + extra["additionalContext"]
    return out, journal


def _run_command(name: str, event: dict, state: SessionState, env: Env) -> tuple[dict | None, list]:
    args = (event.get("command_args") or "").strip()
    min_words = env.config.get("min_agree_words", 6)

    if explaining(state) and name in EXPLANATION_UNNEEDED:
        return _block(EXPLANATION_UNNEEDED[name]), []
    if explaining(state) and name == "plan":  # no restatement, no hard pauses: Claude plans the task itself
        return _context("UserPromptExpansion", EXPLANATION_PLAN_MESSAGE + "\n\n" + status_line(state)), [("plan", args)]

    if name in ("agree", "plan"):
        if state.stage == "off":
            return _block("collab is off in this session (/collab:off). Turn it back on with /collab:on."), []
        if len(args.split()) < min_words:
            return _block(
                f"Describe the chosen approach and why it was chosen in your own words (at least {min_words} words). "
                f"For example: /collab:{name} offset pagination with limit/offset, because the table is small and we need navigation by page number"
            ), []
        state.open_unit("agreed", args)
        note = ("The developer confirmed the approach. Check the restatement against the discussion: if it diverges from "
                "what was agreed or misses something significant, point that out briefly before writing code. ")
        if name == "plan":
            state.planned = state.paused = True  # the plan itself is the first pause: no code before the developer sees it
            note += PLAN_START_MESSAGE
        else:
            note += "Then implement, explaining decisions along the way."
        return _context("UserPromptExpansion", note + "\n\n" + status_line(state)), [(name, args)]

    if name == "map":  # works in every stage: it writes only .collab/project-map.md, never code
        note = (f"The developer asked for a project map. Write it to {MAP_PATH.as_posix()} (writable in every stage, "
                "kept out of git). Follow the command's instructions.")
        return _context("UserPromptExpansion", note + "\n\n" + status_line(state)), [("map", args)]

    if name == "review":  # works in every stage: it only reads
        note = ("The developer asked for an independent review. Follow the command's instructions. "
                + REVIEW_STARTED_MESSAGE)
        return _context("UserPromptExpansion", note + "\n\n" + status_line(state)), [("review", args)]

    if name == "review-pr":  # works in every stage: the PR is checked out into .collab/, the code stays as it is
        if not args:
            return _block("Say which pull request to review: /collab:review-pr <PR link | number | branch> "
                          "[into <base branch>] [what to check], for example /collab:review-pr feature/refunds "
                          "check the rounding"), []
        note = ("The developer asked for an independent review of a pull request. Do not change project files or switch "
                f"branches: check the PR out under {COLLAB_DIR.as_posix()}/ (kept out of git). Follow the command's "
                "instructions. " + REVIEW_STARTED_MESSAGE)
        return _context("UserPromptExpansion", note + "\n\n" + status_line(state)), [("review-pr", args)]

    if name == "before-changes":  # analysis in every stage: the stage and the gate stay as they are
        note = ("The developer asked what the planned change could break, before it is made. This is analysis: do not "
                "change project files while doing it. Follow the command's instructions.")
        return _context("UserPromptExpansion", note + "\n\n" + status_line(state)), [("before-changes", args)]

    if name == "note":
        if not args:
            return _block("Write the rule for the reviewer: /collab:note <rule>, for example "
                          "/collab:note no production DB yet: don't report unapplied migrations"), []
        # run() writes the file: decide_* stay free of disk access
        note = (f"The developer added a reviewer note; the plugin wrote it word for word to {NOTES_PATH.as_posix()}: "
                f"\"{args}\". Confirm it in one line. Do not edit that file yourself.")
        return _context("UserPromptExpansion", note + "\n\n" + status_line(state)), [("note", args)]

    if name in ("commit", "push", "git"):
        if state.stage == "off":
            return _block("collab is off in this session (/collab:off): git is not restricted, just ask Claude."), []
        words = args.split()
        if name == "git":
            if words and words[0] == "git":
                words = words[1:]
            sub = words[0] if words else ""
            if sub not in env.config.get("git_gated", []):
                gated = ", ".join(env.config.get("git_gated", []))
                return _block(f"/collab:git <command> [why]: give a git command that needs permission ({gated}). "
                              f"Other git commands ({sub or 'status, log, add…'}) need none: just ask Claude."), []
        else:
            sub = name
        state.git_grant = {"action": name, "subcommand": sub, "branch": words[0] if name == "push" and words else ""}
        note = {
            "commit": "The developer allowed one commit (/collab:commit). Follow the command's instructions.",
            "push": "The developer allowed one push (/collab:push). Follow the command's instructions.",
            "git": f"The developer allowed one `git {sub}` call (/collab:git). Follow the command's instructions.",
        }[name]
        return _context("UserPromptExpansion", note + "\n\n" + status_line(state)), [(name, args)]

    if name == "skip":  # the reason is optional: shown in the status when given
        state.open_unit("skipped", args)
        return _context("UserPromptExpansion", status_line(state)), [("skip", args)]

    if name == "off":  # the reason is optional: kept in the journal when given
        state.open_unit("off", args)
        return _context("UserPromptExpansion", status_line(state)), [("off", args)]

    if name == "explain":
        if state.stage == "off":
            return _block("collab is off in this session (/collab:off). Turn it back on with /collab:on."), []
        # options only: the stage stays as is, so writes remain blocked until /collab:agree
        return _context("UserPromptExpansion", status_line(state)), [("explain", args)]

    if name == "on":
        state.open_unit("discussing")
        return _context("UserPromptExpansion", status_line(state)), [("on", "")]

    if name == "resume":
        if state.stage == "off":
            return _block("collab is off in this session (/collab:off). Turn it back on with /collab:on."), []
        if state.stage in OPEN_STAGES:
            return _block("A unit of work is already open: there is nothing to resume. /collab:status shows it."), []
        if not state.last_unit:
            return _block("No closed unit of work to resume in this session. Agree on the approach with /collab:agree."), []
        last, state.last_unit = state.last_unit, {}
        state.open_unit(last["stage"], last["agreement"])
        note = ("The developer reopened the last unit of work with the same agreement: it was closed before the work "
                "was finished. Continue with what the agreement covers and is not done yet, and give the final review "
                "only when all of it is done.")
        return _context("UserPromptExpansion", note + "\n\n" + status_line(state)), [("resume", last["agreement"])]

    if name == "done":
        state.close_unit()
        return _context("UserPromptExpansion", "The developer closed the unit of work.\n\n" + status_line(state)), [("done", "")]

    if name == "mode":
        if args not in MODES:
            return _block(f"Mode: /collab:mode <{'|'.join(MODES)}>. Current: {state.mode}."), []
        if (args == EXPLANATION) != explaining(state):
            # into the explanation mode (from any stage, off included) or out of it: start from a clean slate,
            # so neither an old agreement nor changes made without one carry over
            state.open_unit("discussing")
        state.mode = args
        return _context("UserPromptExpansion", mode_rules(env, args) + "\n\n" + status_line(state)), [("mode", args)]

    if name == "status":
        info = f"{status_line(state)}\nChanges in the current unit: {state.changes}; units closed this session: {state.units_closed}."
        return _context("UserPromptExpansion", info), []

    return None, []


_TO_FULL = "switch to the full process first with /collab:mode collaborative (or learning, review)."
EXPLANATION_UNNEEDED = {  # commands that only make sense with the gate on
    "agree": "In the explanation mode nothing needs agreeing: just ask Claude. To agree on an approach, " + _TO_FULL,
    "skip": "In the explanation mode there is no discussion to skip: just ask Claude.",
    "resume": "In the explanation mode there are no units of work to reopen: just ask Claude to go on.",
    "done": "In the explanation mode there are no units of work to close.",
    "commit": "In the explanation mode git is not restricted: just ask Claude to commit.",
    "push": "In the explanation mode git is not restricted: just ask Claude to push.",
    "git": "In the explanation mode git is not restricted: just ask Claude.",
}


def _gate_hint(state: SessionState) -> str:
    """What the developer can type when the discussion gate blocks a write; right after a unit closed,
    reopening it is the likelier wish."""
    if state.last_unit:
        return (f"{GATE_HINT} If the last unit of work (\"{state.last_unit['agreement']}\") was closed before it "
                "was finished: /collab:resume.")
    return GATE_HINT


def decide_pre_tool_use(event: dict, state: SessionState, env: Env) -> dict | None:
    tool = event.get("tool_name", "")
    tool_input = event.get("tool_input") or {}
    write_tools = env.config["write_tools"]

    # Self-approval guard applies in every stage, including off.
    if tool in write_tools and _is_inside(_tool_path(tool_input), env.data_dir):
        return _deny(SELF_PROTECT_MESSAGE)
    if tool in SHELL_TOOLS and _mentions_path(tool_input.get("command") or "", env.data_dir):
        return _deny(SELF_PROTECT_MESSAGE)
    # reviewer notes: written only by the hook on /collab:note; reading them stays open
    if tool in write_tools and _is_inside(_tool_path(tool_input), notes_file(env)):
        return _deny(NOTES_PROTECT_MESSAGE)
    command = tool_input.get("command") or ""
    # (any letter case: on macOS and Windows REVIEWER-NOTES.md is the same file)
    if tool in SHELL_TOOLS and NOTES_PATH.name in command.lower() and shell_write_reason(tool, command, env.config):
        return _deny(NOTES_PROTECT_MESSAGE)
    cwd = Path(event.get("cwd") or env.project_dir)
    if state.review_pending:  # in every mode and stage: after a review the developer decides first
        change = _project_change(tool, tool_input, cwd, state, env)
        if change:
            by_command = not explaining(state) and state.stage == "discussing"
            return _deny(f"{REVIEW_HELD_MESSAGE} (detected: {change})",
                         REVIEW_HINT + (" (/collab:skip fix findings 1, 3)." if by_command else "."))
    if explaining(state):  # the only rules left: the plugin's state, the reviewer notes, the decision on a review
        return None
    # .collab/ (the project map, analysis, reports) is Claude's folder, not code: writable in every stage,
    # also on a plan pause and while the branch question is open
    if tool in write_tools and in_collab_dir(_tool_path(tool_input), cwd, env):
        return None
    # so is a report Claude was asked for: a new document in the discussion stage, and afterwards the same file
    if tool in write_tools and is_report(_tool_path(tool_input), cwd, state, env, register=state.stage == "discussing"):
        return None
    collab_target = lambda target: in_collab_dir(target, cwd, env)  # noqa: E731 — `cmd > .collab/x.txt` is fine
    collab_file = lambda target: collab_file_target(target, cwd, env)  # noqa: E731 — so is `mkdir .collab/tasks`

    if state.stage != "off" and tool in SHELL_TOOLS:
        denied = _git_denied(tool, tool_input.get("command") or "", state, env)
        if denied:
            return _deny(f"{GIT_MESSAGE} (detected: {denied})", GIT_HINT)
    skip_git = bool(state.git_grant)  # the developer's permission also covers staging etc. for it

    # the branch is behind its upstream and the developer has not said yet whether to pull first
    if (state.stage in OPEN_STAGES and state.branch_pending and tool in write_tools
            and _is_inside(_tool_path(tool_input), env.project_dir)):
        return _deny(BRANCH_MESSAGE, BRANCH_HINT)
    if state.stage in OPEN_STAGES and state.paused:
        if tool in write_tools and _is_inside(_tool_path(tool_input), env.project_dir):
            return _deny(PAUSED_MESSAGE, PAUSED_HINT)
        if tool in SHELL_TOOLS:
            reason = shell_write_reason(tool, tool_input.get("command") or "", env.config, skip_git, collab_target,
                                        collab_file)
            return _deny(f"{PAUSED_MESSAGE} (detected: {reason})", PAUSED_HINT) if reason else None
        if tool == "TaskUpdate" and tool_input.get("status") in ("in_progress", "completed"):
            return _deny(PAUSED_MESSAGE, PAUSED_HINT)
        return None
    if state.stage in OPEN_STAGES and tool in SHELL_TOOLS:
        reason = shell_content_write_reason(tool, tool_input.get("command") or "", cwd, env)
        return _deny(f"{EDIT_ONLY_MESSAGE} (detected: {reason})") if reason else None
    if state.stage != "discussing":
        return None
    if tool in write_tools:
        path = _tool_path(tool_input)
        if path and not _is_inside(path, env.project_dir):
            return None  # notes, memory, scratchpad — outside the code under discussion
        return _deny(GATE_MESSAGE, _gate_hint(state))
    if tool in SHELL_TOOLS:
        # `pytest > test-report.txt`: output saved into a new report file is not a change to the code
        reason = shell_write_reason(tool, tool_input.get("command") or "", env.config, skip_git,
                                    lambda target: collab_target(target) or is_report(target, cwd, state, env, register=True),
                                    collab_file)
        if reason:
            return _deny(f"{GATE_MESSAGE} (detected: {reason})", _gate_hint(state))
    return None


def _project_change(tool: str, tool_input: dict, cwd: Path, state: SessionState, env: Env) -> str | None:
    """What in the project this call would change while a review waits for the developer, or None. Not counted:
    .collab/, a new report document, anything outside the project (a scratch copy the reviewer tests on)."""
    def outside(target: str) -> bool:
        if not target or target == "Q" or target.startswith("$"):
            return False  # unknown
        path = Path(_native_path(target)).expanduser()
        return not _is_inside(str(path if path.is_absolute() else cwd / path), env.project_dir)

    def safe(target: str) -> bool:
        return (outside(target) or in_collab_dir(target, cwd, env)
                or is_report(target, cwd, state, env, register=True))

    if tool in env.config["write_tools"]:
        path = _tool_path(tool_input)
        return None if path and safe(path) else f"{tool} {_shown(path, env)}"
    if tool in SHELL_TOOLS:
        return shell_write_reason(tool, tool_input.get("command") or "", env.config, safe_target=safe,
                                  own_target=lambda target: outside(target) or collab_file_target(target, cwd, env))
    return None


def _document_path(path: str, cwd: Path, env: Env) -> str:
    """The absolute path if it could be a report: a document type, inside the project, not a file that tools
    read as instructions or config (CLAUDE.md, SKILL.md, anything under a dot-directory). Else ""."""
    cfg = env.config.get("documents") or {}
    if not cfg.get("enabled", True) or not path or path == "Q" or path.startswith("$"):
        return ""
    target = Path(_native_path(path)).expanduser()
    target = target if target.is_absolute() else cwd / target
    if target.suffix.lower() not in cfg.get("extensions", []) or not _is_inside(str(target), env.project_dir):
        return ""
    try:
        inner = target.resolve().relative_to(env.project_dir.resolve())
    except ValueError:  # the project root in another letter case: fall back to the name alone
        inner = Path(target.name)
    reserved = [name.lower() for name in cfg.get("not_documents", [])]
    if inner.name.lower() in reserved or any(part.startswith(".") for part in inner.parts):
        return ""
    return str(target)


def is_report(path: str, cwd: Path, state: SessionState, env: Env, register: bool = False) -> bool:
    """A report or another document Claude writes on request (a review report, test results, notes) is not a
    change to the code under discussion: no agreement needed. That covers a *new* document file and the ones
    this session already created that way; an existing document (README, docs) is still a project change.
    register: remember a new one, so that it can be edited later in the session."""
    target = _document_path(path, cwd, env)
    if not target:
        return False
    if target in state.documents:
        return True
    if not register or Path(target).exists():
        return False
    state.documents.append(target)
    return True


def _shown(path: str, env: Env) -> str:
    """A path as the developer reads it: relative to the project when it is inside."""
    try:
        return str(Path(path).resolve().relative_to(env.project_dir.resolve()))
    except ValueError:
        return path


def _explain_reminder(path: str, env: Env) -> str:
    return (
        f"collab: file {_shown(path, env)} changed. Before calling the next tool, write the developer an "
        "explanation of this change (if you have not yet): what changed in the file and why, and for each "
        "new or changed function, a card following the \"Code explanation format\" "
        "(parameters, result, the functions used and why them, \"in plain words\": 3–8 lines of pseudocode "
        "in plain language); depth per the mode. For a mechanical edit (import, rename) one sentence "
        "is enough. If you already explained it, do not repeat yourself."
    )


def _explain_context(path: str, env: Env) -> dict:
    # Context, not "decision: block": Claude Code shows a blocking PostToolUse answer to the developer as
    # "hook reported a problem", and a reminder is not one. The write is not undone either way; the Stop
    # check is what makes sure each file ends up explained.
    return _context("PostToolUse", _explain_reminder(path, env))


def _stage_done_message(state: SessionState, env: Env) -> str:
    files = ", ".join(_shown(p, env) for p in state.stage_anchors)
    what = (f"explain each file changed in it ({files}): what changed and why, and a card for each new or changed "
            "function following the \"Code explanation format\"" if files else "explain what was done in it")
    return (
        f"collab: plan stage completed. Now, in your reply to the developer, {what}. Then end your reply with a "
        "question whether to continue with the next stage. Do not start the next stage: changes and stage "
        "updates are blocked until the developer replies. If this was the last stage, give the final review instead."
    )


def decide_post_tool_use(event: dict, state: SessionState, env: Env) -> dict | None:
    """Track changes in the open unit; on the first change of each file, ask for an explanation.
    In a planned unit, a stage marked completed pauses the work until the developer replies."""
    tool = event.get("tool_name", "")
    tool_input = event.get("tool_input") or {}
    if state.git_grant and tool in SHELL_TOOLS and any(
            _grant_allows(state.git_grant, sub, args) for sub, args in _git_calls(tool, tool_input.get("command") or "", env)):
        state.git_grant = {}  # one permission, one git call — in any stage
    if explaining(state):
        return _track_explained_change(event, state, env)
    if state.stage not in OPEN_STAGES:
        return None
    if tool == "TaskUpdate" and state.planned and not state.paused and tool_input.get("status") == "completed":
        state.paused = True
        return {"decision": "block", "reason": _stage_done_message(state, env)}
    if tool in env.config["write_tools"]:
        path, cwd = _tool_path(tool_input), Path(event.get("cwd") or env.project_dir)
        if path and (in_collab_dir(path, cwd, env) or is_report(path, cwd, state, env)):
            return None  # .collab/ and reports are not code changes: no tracking, no explanation needed
        if path and _is_inside(path, env.project_dir) and path not in state.stage_anchors:
            state.stage_anchors[path] = event.get("tool_use_id") or ""
        if path and _is_inside(path, env.project_dir) and path not in state.changed_files:
            state.changed_files.append(path)
            state.change_anchors[path] = event.get("tool_use_id") or ""
            if state.mode in env.config.get("explain_after_write_modes", MODES):
                return _explain_context(path, env)
    elif tool in SHELL_TOOLS and shell_write_reason(tool, tool_input.get("command") or "", env.config):
        state.bash_writes += 1
    return None


def _track_explained_change(event: dict, state: SessionState, env: Env) -> dict | None:
    """Explanation mode: remember the project files changed since the developer's message (not .collab/), and
    on the first change of each one ask for its explanation."""
    tool, tool_input = event.get("tool_name", ""), event.get("tool_input") or {}
    path, cwd = _tool_path(tool_input), Path(event.get("cwd") or env.project_dir)
    if (tool not in env.config["write_tools"] or not path or not _is_inside(path, env.project_dir)
            or in_collab_dir(path, cwd, env) or path in state.changed_files):
        return None
    state.changed_files.append(path)
    state.change_anchors[path] = event.get("tool_use_id") or ""
    if state.mode in env.config.get("explain_after_write_modes", MODES):
        return _explain_context(path, env)
    return None


def _ends_with_question(message: str) -> bool:
    paragraphs = [p for p in re.split(r"\n\s*\n", message.strip()) if p.strip()]
    return bool(paragraphs) and "?" in paragraphs[-1]


def _names_file(text: str, path: str) -> bool:
    return bool(re.search(rf"(?<![\w.]){re.escape(Path(path).name)}(?!\w)", text))


def _transcript_events(path: str) -> list | None:
    """Claude's texts and tool calls in the session transcript, in order: ("text", text) / ("tool", id).
    None when the transcript can't be read."""
    events = []
    try:
        with open(path, encoding="utf-8") as f:
            for line in f:
                if '"assistant"' not in line:
                    continue
                try:
                    record = json.loads(line)
                except ValueError:
                    continue
                content = (record.get("message") or {}).get("content")
                if record.get("type") != "assistant" or not isinstance(content, list):
                    continue
                for block in content:
                    if block.get("type") == "text":
                        events.append(("text", block.get("text") or ""))
                    elif block.get("type") == "tool_use":
                        events.append(("tool", block.get("id") or ""))
    except (OSError, TypeError):
        return None
    return events


def _explained_along_the_way(events: list, anchors: dict, final_message: str, env: Env) -> set:
    """Changed files that a text of Claude's explains: at least explain_min_chars long, naming the file,
    written after the tool call before the file's first change, and not part of the final review."""
    min_chars = env.config.get("explain_min_chars", 200)
    tool_at = {value: i for i, (kind, value) in enumerate(events) if kind == "tool"}
    explained = set()
    for path, anchor in anchors.items():
        if anchor not in tool_at:
            continue
        # start after the previous call, so "now I'll change X in api.py" right before the edit counts
        start = max((j for j in range(tool_at[anchor]) if events[j][0] == "tool"), default=-1)
        if any(kind == "text" and len(text) >= min_chars and _names_file(text, path)
               and text.strip() not in final_message
               and not re.search(env.config["review_heading_pattern"], text, re.M)
               for kind, text in events[start + 1:]):
            explained.add(path)
    return explained


def _files_missing_from_review(message: str, files: list, env: Env) -> list:
    """Files the review does not cover. A file is covered by its own heading, or by a table row, list item or
    sentence that names it and says something about it (review_line_min_chars besides the name): reviews list
    files in a table as often as under "#### <file>" headings, and asking for the headings made Claude repeat
    the whole review."""
    spare = env.config.get("review_line_min_chars", 30)
    lines = message.splitlines()

    def covered(path: str) -> bool:
        name = Path(path).name
        return any(_names_file(line, path) and (line.lstrip().startswith("#") or len(line.strip()) - len(name) >= spare)
                   for line in lines)

    return [f for f in files if not covered(f)]


def _review_problems(event: dict, state: SessionState, env: Env, message: str) -> list:
    problems = []
    if not re.search(env.config["verification_heading_pattern"], message, re.M):
        problems.append(
            "collab: the final review has no \"### Verification\" section (heading literally in English). Reply with "
            "that section only: which tests and checks were actually run and with what result, what remains "
            "unverified. If tests were not run, say so."
        )
    missing = _files_missing_from_review(message, state.changed_files, env)
    if missing:  # read the transcript only when the review itself doesn't cover every file
        events = _transcript_events(event.get("transcript_path") or "") or []
        explained = _explained_along_the_way(events, state.change_anchors, message, env)
        missing = [p for p in missing if p not in explained]
    if missing:
        problems.append(
            f"collab: these changed files are not explained, neither along the way nor in the review: "
            f"{', '.join(_shown(p, env) for p in missing)}. "
            "Your replies to the developer have no explanation of them: your thinking is not shown, and code "
            "inside Write/Edit calls does not count. So don't say they were explained earlier; just explain them now. "
            "Reply with a \"### Explanation by file\" section for these files only, a \"#### <file>\" heading for "
            "each: what changed in it and why, and for each new or changed function a card following "
            "the \"Code explanation format\" (\"In plain words\" pseudocode for non-trivial logic). "
            "A mechanical edit (import, rename) needs one sentence."
        )
    if problems:
        problems.append("Do not repeat the final review: the developer already has it. Reply with the missing part only.")
    return problems


def _stage_unexplained(event: dict, state: SessionState, env: Env, message: str) -> list:
    """Files changed in this stage that neither the pause message nor an earlier text of the stage explains."""
    min_chars = env.config.get("explain_min_chars", 200)
    missing = [p for p in state.stage_anchors if not (len(message) >= min_chars and _names_file(message, p))]
    if missing:
        events = _transcript_events(event.get("transcript_path") or "") or []
        explained = _explained_along_the_way(events, {p: state.stage_anchors[p] for p in missing}, "", env)
        missing = [p for p in missing if p not in explained]
    return missing


def _stop_explaining(event: dict, state: SessionState, env: Env) -> dict | None:
    """Explanation mode: the turn may end once every file it changed is explained, along the way or in this
    last reply. Sends Claude back once, for the unexplained files only; nothing else is checked."""
    message = event.get("last_assistant_message") or ""
    missing = [] if event.get("stop_hook_active") else _files_missing_from_review(message, state.changed_files, env)
    if missing:
        events = _transcript_events(event.get("transcript_path") or "") or []
        explained = _explained_along_the_way(events, {p: state.change_anchors.get(p, "") for p in missing}, "", env)
        missing = [p for p in missing if p not in explained]
    state.changed_files, state.change_anchors = [], {}  # asked once; the next turn starts a fresh set
    if not missing:
        return None
    return _block(
        f"collab (explanation mode): you changed these files without explaining them to the developer: "
        f"{', '.join(_shown(p, env) for p in missing)}. Your thinking is not shown and code inside Write/Edit calls "
        "does not count, so don't say they were explained earlier. Reply with an explanation of these files only, "
        "a \"#### <file>\" heading for each: what changed and why, and for each new or changed function a card "
        "following the \"Code explanation format\" (\"In plain words\" pseudocode for non-trivial logic). "
        "A mechanical edit (import, rename) needs one sentence. No final review is needed.",
        "Stop",
    )


def _stop_hidden_findings(event: dict, state: SessionState, env: Env) -> dict | None:
    """The turn may end once the developer has been shown every finding of the review report: the report itself
    reaches only Claude. Asked once per report."""
    findings, state.review_findings = state.review_findings, []
    message = event.get("last_assistant_message") or ""
    hidden = [f for f in findings if not _shows_finding(message, f)]
    if hidden:  # shown earlier in the turn, before a tool call?
        texts = [value for kind, value in _transcript_events(event.get("transcript_path") or "") or [] if kind == "text"]
        hidden = [f for f in hidden if not any(_shows_finding(text, f) for text in texts)]
    if not hidden:
        return None
    listed = ", ".join(f"{f['number']} ({f['place']})" if f["place"] else f["number"] for f in hidden)
    return _block(
        f"collab: the review report has findings your reply does not show: {listed}. The developer sees only your "
        "replies, not the reviewer's report. Give them these findings as the reviewer wrote them: the place, what is "
        "wrong, why it matters, the proposed solution. Don't repeat the ones you have shown, don't fix anything, and "
        "end by asking which findings to fix and how.",
        "Stop",
    )


def decide_stop(event: dict, state: SessionState, env: Env) -> dict | None:
    if state.review_findings:
        out = _stop_hidden_findings(event, state, env)
        if out:
            return out
    if explaining(state):
        return _stop_explaining(event, state, env)
    if state.stage not in OPEN_STAGES:
        return None
    message = event.get("last_assistant_message") or ""
    retrying = bool(event.get("stop_hook_active"))

    # the reply that adds what the review lacked has no review heading of its own: it still closes the unit
    if re.search(env.config["review_heading_pattern"], message, re.M) or (retrying and state.review_sent_back):
        problems = [] if retrying else _review_problems(event, state, env, message)
        if problems:
            state.review_sent_back = True
            return _block("\n\n".join(problems), "Stop")
        agreement = state.agreement
        state.close_unit()
        return {"systemMessage": _closed_message(agreement)}

    if state.planned and state.paused:  # a pause in the plan is a valid stop once the stage is explained
        missing = [] if retrying else _stage_unexplained(event, state, env, message)
        if missing:
            return _block(
                f"collab: before pausing, explain the files changed in this stage: {', '.join(_shown(p, env) for p in missing)}. "
                "For each: what changed and why, and a card for each new or changed function following the "
                "\"Code explanation format\". Only text in your reply counts: your thinking is not shown.",
                "Stop",
            )
        return None

    if state.changes == 0 or retrying or state.review_pending or _ends_with_question(message):
        return None  # a review waiting for the developer's decision is a valid stop, like a question
    if event.get("background_tasks"):  # waiting for a background command or agent: the turn resumes when it reports
        return None
    return _block(
        f"collab: {state.changes} file(s)/command(s) changed in this unit of work and there is no final review. "
        "Do not close the unit early: first check the agreement point by point. If anything it covers is not done "
        "yet, continue with it, or end your reply with a question to the developer. Only when all of it is done, "
        f"give the final review: {REVIEW_HEADINGS}",
        "Stop",
    )


def _closed_message(agreement: str) -> str:
    what = f" (\"{agreement}\")" if agreement else ""
    return (f"collab: unit of work closed{what}. Writing is blocked again until a new agreement. "
            "If the work is not finished, run /collab:resume to reopen it with the same agreement.")


# --------------------------------------------------------------------------- #
# Entry point
# --------------------------------------------------------------------------- #

def run(event_name: str, event: dict, env: Env) -> dict | None:
    if event_name == "subagent-stop":
        hold_for_review(event, env)  # first: a failed save must not open the changes
        return save_review_report(event, env)
    session_id = event.get("session_id", "")
    state = load_state(env, session_id)

    if event_name == "session-start":
        out, state = decide_session_start(event, state, env)
        save_state(env, session_id, state)
        if enable_task_tools(env):
            out["hookSpecificOutput"]["additionalContext"] += "\n\n" + TASK_TOOLS_CONTEXT
            out["systemMessage"] = TASK_TOOLS_NOTICE
        return out

    if state is None:  # plugin enabled mid-session: start from defaults
        state = SessionState(mode=env.default_mode)

    if event_name == "user-prompt-submit":
        # first, so the status line below already shows a branch question raised by this message
        context, notice = check_branch(event, state, env) if from_developer(event, env) else ("", "")
        out = decide_user_prompt(event, state, env)
        if context:
            out = out or _context("UserPromptSubmit", "")
            extra = out["hookSpecificOutput"]
            extra["additionalContext"] = (extra["additionalContext"] + "\n\n" + context).strip()
            out["systemMessage"] = notice
    elif event_name == "user-prompt-expansion":
        out, journal = decide_command(event, state, env)
        for kind, detail in journal:
            append_journal(env, session_id, kind, detail)
            state.to_save = {"command": kind, "args": detail, "turns": 2} if kind in SAVED_REPLIES else {}
            if kind == "note" and not write_reviewer_note(env, detail):
                out["hookSpecificOutput"]["additionalContext"] += (
                    "\nThe project is not a git repository, so the notes file could not be excluded from git: "
                    "tell the developer.")
            if kind == "map" and not exclude_from_git(env, COLLAB_DIR, directory=True):
                out["hookSpecificOutput"]["additionalContext"] += (
                    "\nThe project is not a git repository, so the map could not be excluded from git: "
                    "tell the developer.")
            if kind == "review-pr" and not exclude_from_git(env, COLLAB_DIR, directory=True):
                out["hookSpecificOutput"]["additionalContext"] += (
                    "\nThe project is not a git repository, so there is no pull request to fetch: tell the developer "
                    "and stop.")
    elif event_name == "pre-tool-use":
        known = len(state.documents)
        out = decide_pre_tool_use(event, state, env)
        if len(state.documents) != known:  # the only thing this event records: a new report file it let through
            save_state(env, session_id, state)
        return out
    elif event_name == "post-tool-use":
        out = decide_post_tool_use(event, state, env)
        # whatever Claude puts in .collab/ stays local: keep the folder out of git (once; a no-op afterwards)
        path = _tool_path(event.get("tool_input") or {})
        if (event.get("tool_name") in env.config["write_tools"]
                and in_collab_dir(path, Path(event.get("cwd") or env.project_dir), env)):
            exclude_from_git(env, COLLAB_DIR, directory=True)
    elif event_name == "stop":
        before = replace(state)
        out = decide_stop(event, state, env)
        try:
            notice = save_replies(event, before, state, out, env)
        except OSError as exc:  # a full disk or a read-only project must not keep the unit of work open
            notice = f"collab: could not save to {COLLAB_DIR.as_posix()}/: {exc}"
        if notice:
            out = out or {}
            out["systemMessage"] = "\n".join(filter(None, (out.get("systemMessage"), notice)))
    else:
        raise ValueError(f"unknown event {event_name!r}")

    save_state(env, session_id, state)
    return out


def main(argv: list) -> int:
    event_name = argv[1] if len(argv) > 1 else ""
    # Windows defaults stdio to a legacy code page (cp1251/cp1252): read and write UTF-8 explicitly.
    for stream in (sys.stdout, sys.stderr):
        if hasattr(stream, "reconfigure"):
            stream.reconfigure(encoding="utf-8", errors="replace")
    try:
        raw = sys.stdin.buffer.read() if hasattr(sys.stdin, "buffer") else sys.stdin.read().encode("utf-8")
        event = json.loads(raw.decode("utf-8", errors="replace") or "{}")
    except ValueError:
        event = {}
    try:
        env = env_from_os(event)
        out = run(event_name, event, env)
        if os.environ.get("COLLAB_DEBUG") == "1":
            with open(env.data_dir / "debug.jsonl", "a", encoding="utf-8") as f:
                f.write(json.dumps({"event": event_name, "input": event, "output": out}, ensure_ascii=False) + "\n")
    except Exception as exc:  # noqa: BLE001 — a hook must answer, whatever broke
        if event_name == "pre-tool-use":
            # The gate fails closed: a bug must not silently open writes.
            out = _deny(f"collab: internal hook error ({exc}); writing is blocked. "
                        "Tell the developer: it can be bypassed by disabling the plugin (/plugin).")
        else:
            print(f"collab hook error ({event_name}): {exc}", file=sys.stderr)
            return 1
    if out:
        # ASCII-escaped JSON survives any console encoding; Claude Code decodes the \u escapes
        print(json.dumps(out, ensure_ascii=True))
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv))
