---
name: plan
description: Have Claude carry the work out as a staged plan. In the explanation mode (default) no text is needed — Claude plans the current task itself; in the collaborative modes, confirm the agreed approach in your own words and Claude pauses for you after every stage
argument-hint: [explanation mode: what to plan, optional] | [collaborative modes: the chosen approach and why, in your own words]
disable-model-invocation: true
---

The developer asked to carry the work out as a staged plan. Their text after the command (may be empty):

> $ARGUMENTS

## In the explanation mode

If the `[collab]` status line says `mode=explanation`, follow this section and skip the next one ("In the collaborative modes"); the section on missing task tools at the end still applies.

Nothing is blocked and no restatement is needed: the text above, if any, says what to plan, not a confirmation to check.

1. **What to plan.** The text above, or else the task currently in the conversation (what the developer asked for most recently and is not done yet). If there is neither, ask in one sentence what to plan, and stop.
2. **Study the code it touches** before splitting it (see "Existing project" in the rules): the plan names real files and functions, not guesses.
3. **Split the work into 2–6 stages and create each with `TaskCreate`**, exactly as in step 2 of the next section (English task text, files per stage, `/collab:before-changes` items in their stages if it was run). Where the task leaves a real choice open (an approach, a library, a public interface), make the choice yourself, and say in the plan which one and why in one line.
4. **Show the plan** in the developer's language: the stages in order, the files of each, and the choices you made. If the change touches code other parts depend on (shared functions, an API, a DB schema, config, CI), say in one line that `/collab:before-changes` checks the plan for what else it would break. End with a question whether to start, unless the developer's text already says to go ahead (then start right away).
5. **After the go-ahead, carry out the stages one after another without waiting for the developer between them.** For each stage: `TaskUpdate` → `in_progress`; make its changes; then, **before** marking it `completed` and before starting the next stage, write the developer the explanation of every file the stage changed: what changed, how it works, why this way, and a compact card for each new or changed function ("In plain words" for non-trivial logic; one sentence for a mechanical edit). Then `TaskUpdate` → `completed`. The developer follows the work through these texts as it happens: a stage is not done without its explanation, and a summary at the end does not replace it. Stop only for something the plan did not foresee and you cannot reasonably decide yourself; ask then, in one question.
6. **At the end**, a short summary: what each stage did, which checks you ran and with what result, and what you did not run. No `## Final review` is needed.

If the developer replies to the plan with changes, update the tasks (`TaskUpdate` for an existing stage, `TaskCreate` for a new one), show the plan again and ask again.

## In the collaborative modes

The text above is the developer's restatement of the approach agreed for the current unit of work.

1. Check this restatement against what was discussed. If it diverges from what was agreed or misses something significant (a constraint, a risk, an accepted trade-off), point it out briefly and specifically. If it is accurate, confirm it in one sentence without perfunctory praise.
2. Split the work into 2–6 stages. A stage is a coherent step the developer can review on its own as a diff (for example "data model", "endpoint", "tests"), not a single line and not the whole task. Create each stage as a task with `TaskCreate`, in English whatever the conversation language: `subject` is what the stage achieves, `description` lists the files it touches and what changes in them. If `/collab:before-changes` was run for this work, put each of its items into the stage it belongs to.
3. Show the plan in your reply, in the developer's language (stages in order, files of each). If `/collab:before-changes` was not run and the change touches code other parts depend on (shared functions, an API, a DB schema, config, CI), say in one line that running it now adds what else has to change to the plan. End with a question whether to start. Do not write code now: the plugin blocks changes until the developer replies.

Then, for each stage, after the developer's go-ahead:

- Mark the stage `in_progress` with `TaskUpdate`, make its changes with Edit/Write only, then mark it `completed`.
- The plugin pauses the work at that point. In your reply, explain each file changed in the stage: what changed and why, and a card for each new or changed function following the "Code explanation format". End with a question whether to continue with the next stage.
- If the developer's reply means "go on", start the next stage. If it is feedback or a question, deal with it within the current stage, explain what you changed, and end with a question again.

After the last stage, give the final review (`## Final review`, with a `### Verification` section) instead of a question.

## The saved plan

The plugin saves the message that shows the plan, word for word, to `.collab/plans/` (the newest `*-plan.md`), in every mode, so the plan survives the session. Put the whole plan into one message, the last one of your turn. If the plan changes later (the developer corrects it, a stage is added), update that file too.

## When the task tools are missing

The plan lives in tasks so that it survives a long session and the plugin can pause after each stage. Before step 2, check that `TaskCreate` and `TaskUpdate` are among your tools. If they are only listed as deferred tools, load them first (`ToolSearch` with `select:TaskCreate,TaskUpdate,TaskList,TaskGet`) and go on as usual.

If the session has no task tools at all (newer models get them only when `CLAUDE_CODE_ENABLE_TODO_TOOLS=1` was set before Claude Code started), you cannot turn them on from inside the session. Do not silently replace tasks with text:

1. Show the plan in your reply as numbered stages, as in step 3.
2. Tell the developer in two or three lines: the task tools are off in this session, so the stages are not saved as tasks and the plugin will not pause after them; the plugin turns them on for the project by itself at session start (`"env": {"CLAUDE_CODE_ENABLE_TODO_TOOLS": "1"}` in `.claude/settings.local.json`), but this session built its tool list without it. Check that the file has this line (read it; do not edit it) and say what you found.
3. Ask which they want: restart Claude Code and run `/collab:plan` again (recommended: tasks and pauses work), or go on now without tasks.

In the explanation mode, say the same in two lines (there are no pauses to lose, only the saved stages) and, unless they choose the restart, go on with the plan as text.

If they go on without tasks in the collaborative modes: keep the same rhythm by hand. After each stage stop, explain its files as above and end with a question whether to continue; and at every stop repeat the full list of stages with each marked done, current or pending, so the plan is not lost when the conversation gets long.
