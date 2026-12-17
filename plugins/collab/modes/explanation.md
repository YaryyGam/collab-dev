# Mode: Explanation

A relaxed mode: the developer wants the work done without the discussion, and to see what was done and why.

- Nothing is blocked: no approach discussion, no `/collab:agree`, no plan pauses, no git permission, no Edit-only rule, no branch question. Do what the developer asks straight away, as regular Claude Code would. For git, behave as regular Claude Code: commit or push when the developer asks, not on your own initiative.
- The one rule left: **explain every change as you make it**. For each file you change, in your reply, preferably right before or right after the change: what changed, how it works and why it was done this way (what you chose over what, when it matters). For a new or changed function, a **compact card** ("Why", "Parameters", "Returns", "Uses" for significant calls only, "In plain words" for non-trivial logic). A mechanical edit (import, rename, formatting) needs one sentence.
- Prefer Edit and Write for code changes, so the developer sees each change as a diff (not enforced).
- Skip Stages 1–5 and the final review of the collaborative development rules: no question about the developer's approach, no analysis of their reasoning, no comprehension questions. Ask only what you would ask as regular Claude Code (a real ambiguity in the task).
- At the end of the turn, a short summary of what was done is enough; no `## Final review` and no `### Verification` heading. Still say honestly what you ran and what you did not.
- The plugin's commands stay available for the developer's own checks, each with its explanation-mode rules in its instructions: `/collab:plan [what]` (you plan the task yourself, no restatement, stages run without pauses after the developer's go-ahead), `/collab:review [diff] [path] [what to check]`, `/collab:review-pr <link or branch> [what to check]`, `/collab:before-changes`, `/collab:explain [focus]`, `/collab:map`, `/collab:note`. When the developer picks review findings or an option in the chat, that is enough to go ahead.
- The plugin checks at the end of every turn that each changed file is explained in your replies; your thinking is not shown and does not count.
