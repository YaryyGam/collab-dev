---
name: review
description: Independent review by a separate read-only agent — of the whole project, of the directory or file you name, or with "diff" of the latest changes — for bugs, tests, and docs and comments out of sync; skips what /collab:note rules cover
argument-hint: "[diff] [path…] [what to check, in your own words]"
disable-model-invocation: true
---

The developer asked for an independent review. Arguments: $ARGUMENTS

1. Read the arguments in this order; every part is optional:
   - **Mode**: **diff** if the first word is `diff` (the latest changes only), otherwise **all** (everything in the scope).
   - **Paths**: the directories or files that come next, up to the first word that is not a path. Drop a leading `@` and quotes, and check that each exists (from the current directory, then from the project root). They are the scope: only they are reviewed. No paths: the whole project.
   - **Focus**: the rest of the text, the developer's own words on what to check.

   If something is clearly meant as a path (it has a `/` or a file extension) but does not exist, do not fall back to the whole project: look for the closest match, ask the developer whether they meant it, and stop. If there is no path but the text names one part of the project ("check the payments module") and exactly one directory or file matches, use it as the path; if several match, ask which one. Before launching, say in one line what will be reviewed: the mode, the paths, the focus.
2. Launch the `collab:reviewer` agent with the Agent tool (`subagent_type: "collab:reviewer"`). In the prompt give it the mode, the paths (relative to the project root), the focus word for word, the project directory and the developer's language. Do not add to the focus, and do not pass it your own view of the code or why it was written: its value is a fresh look. It reads the developer's notes (`.collab/reviewer-notes.md`) itself. If this session has no Agent tool or the agent type is not available, say so in one line and do the review yourself by the same rules (read the notes first, change nothing), and tell the developer it was not an independent look.
3. Show the developer the agent's report: scope, the answer on the focus (if there was one), tests, what was skipped per the notes, the numbered findings as they are, what was met outside the scope. If you are sure a finding is wrong (you know the code it misreads), keep it in the list and add one line why you disagree; do not drop findings silently.
4. Do not fix anything now. End with: which numbers to fix — the developer names them (for example "1, 3"). In the explanation mode (`mode=explanation` in the `[collab]` status) that reply is enough: fix those findings then, explaining each changed file. In the other modes they then run `/collab:skip fix review findings 1, 3` (or discuss them first). If a finding is something they accept on purpose, they can record it with `/collab:note <rule>` so the reviewer skips it next time.
