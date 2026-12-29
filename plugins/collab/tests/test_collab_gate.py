"""Unit tests for the deterministic part of the plugin: scripts/collab_gate.py.

Run: python3 -m unittest discover -s plugins/collab/tests -v
"""
import io
import json
import os
import subprocess
import sys
import tempfile
import time
import unittest
from contextlib import redirect_stdout
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "scripts"))
import collab_gate as g  # noqa: E402

CONFIG = g.load_config()


def gated_state(**fields):
    """Most tests check the gate, which the default explanation mode turns off: they run in collaborative."""
    fields.setdefault("mode", "collaborative")
    return g.SessionState(**fields)


class GateTestCase(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        root = Path(self._tmp.name)
        self.project = root / "project"
        self.project.mkdir()
        self.env = g.Env(data_dir=root / "data", project_dir=self.project, config=CONFIG, default_mode="collaborative")

    def tearDown(self):
        self._tmp.cleanup()

    def pre(self, state, tool, **tool_input):
        return g.decide_pre_tool_use({"tool_name": tool, "tool_input": tool_input}, state, self.env)

    def command(self, state, name, args=""):
        return g.decide_command({"command_name": name, "command_args": args}, state, self.env)

    @staticmethod
    def decision(out):
        return (out or {}).get("hookSpecificOutput", {}).get("permissionDecision")


class BashWriteDetection(unittest.TestCase):
    WRITES = [
        "echo hi > src/app.py",
        "cat >> notes.txt",
        "printf x &> out.log",
        "cat > src/a.py <<'EOF'\nprint(1)\nEOF",
        "sed -i '' 's/a/b/' file.py",
        "sed -ni 's/a/b/p' file.py",
        "perl -pi -e 's/a/b/' f",
        "rm -rf build",
        "mkdir -p src/new",
        "ls && mv a.py b.py",
        "find . -name '*.pyc' -delete",
        "git commit -m 'x'",
        "git -C repo checkout main",
        "npm install lodash",
        "FOO=1 sudo tee /etc/x",
        "ls | xargs rm",
        "python3 -c \"open('a.py', 'w').write('x')\"",
        "node -e \"require('fs').writeFileSync('a.js', '')\"",
        "python3 - <<'EOF'\nfrom pathlib import Path\nPath('a').write_text('x')\nEOF",
    ]
    READS = [
        "ls -la",
        "cat src/app.py",
        "grep -rn 'a > b' src",
        "echo \"x -> y\"",
        "git status && git diff HEAD~1",
        "git log --oneline -5",
        "pytest -q 2>&1 | tail -20",
        "npm test 2>/dev/null",
        "find . -iname '*.py'",
        "sed -n '1,20p' file.py",
        "python3 -m pytest tests",
        "python3 - <<'EOF'\nprint(1 > 0)\nEOF",
        "jq '.a > 1' data.json",
    ]

    def test_detects_writes(self):
        for cmd in self.WRITES:
            with self.subTest(cmd=cmd):
                self.assertIsNotNone(g.bash_write_reason(cmd, CONFIG))

    def test_ignores_reads(self):
        for cmd in self.READS:
            with self.subTest(cmd=cmd):
                self.assertIsNone(g.bash_write_reason(cmd, CONFIG))


class PreToolUseGate(GateTestCase):
    def test_discussing_denies_writes_inside_project(self):
        state = gated_state()
        self.assertEqual(self.decision(self.pre(state, "Write", file_path=str(self.project / "a.py"))), "deny")
        self.assertEqual(self.decision(self.pre(state, "Edit", file_path=str(self.project / "a.py"))), "deny")
        self.assertEqual(self.decision(self.pre(state, "NotebookEdit", notebook_path=str(self.project / "n.ipynb"))), "deny")
        self.assertEqual(self.decision(self.pre(state, "Bash", command="rm a.py")), "deny")

    def test_discussing_allows_reads_and_writes_outside_project(self):
        state = gated_state()
        self.assertIsNone(self.pre(state, "Bash", command="git diff"))
        self.assertIsNone(self.pre(state, "Write", file_path="/tmp/scratch/notes.md"))

    def test_open_stages_allow_writes(self):
        for stage in ("agreed", "skipped", "off"):
            with self.subTest(stage=stage):
                state = gated_state(stage=stage)
                self.assertIsNone(self.pre(state, "Write", file_path=str(self.project / "a.py")))
                self.assertIsNone(self.pre(state, "Bash", command="rm a.py"))

    def test_plugin_state_is_protected_in_every_stage(self):
        target = self.env.data_dir / "sessions" / "s.json"
        for stage in ("discussing", "agreed", "skipped", "off"):
            with self.subTest(stage=stage):
                state = gated_state(stage=stage)
                self.assertEqual(self.decision(self.pre(state, "Write", file_path=str(target))), "deny")
                self.assertEqual(self.decision(self.pre(state, "Bash", command=f"cat {target}")), "deny")

    def test_deny_reason_explains_how_to_unlock(self):
        out = self.pre(gated_state(), "Write", file_path=str(self.project / "a.py"))
        self.assertIn("/collab:agree", out["hookSpecificOutput"]["permissionDecisionReason"])


class Commands(GateTestCase):
    AGREEMENT = "offset pagination through limit and offset because the table is small"

    def test_agree_requires_own_words(self):
        state = gated_state()
        out, journal = self.command(state, "collab:agree", "ok")
        self.assertEqual(out["decision"], "block")
        self.assertEqual(state.stage, "discussing")
        self.assertEqual(journal, [])

    def test_agree_opens_unit(self):
        state = gated_state(changed_files=["old.py"])
        out, journal = self.command(state, "collab:agree", self.AGREEMENT)
        self.assertNotIn("decision", out)
        self.assertEqual(state.stage, "agreed")
        self.assertEqual(state.agreement, self.AGREEMENT)
        self.assertEqual(state.changed_files, [])
        self.assertIn(self.AGREEMENT, out["hookSpecificOutput"]["additionalContext"])
        self.assertEqual(journal, [("agree", self.AGREEMENT)])

    def test_agree_while_off_is_refused(self):
        state = gated_state(stage="off")
        out, _ = self.command(state, "collab:agree", self.AGREEMENT)
        self.assertEqual(out["decision"], "block")
        self.assertEqual(state.stage, "off")

    def test_skip_and_off_need_no_reason(self):
        for name, stage in (("collab:skip", "skipped"), ("collab:off", "off")):
            with self.subTest(name=name):
                state = gated_state()
                out, journal = self.command(state, name, "  ")
                self.assertNotIn("decision", out)
                self.assertEqual((state.stage, journal), (stage, [(name.split(":")[1], "")]))
        state = gated_state()
        self.command(state, "collab:skip")
        self.assertNotIn('""', g.status_line(state))
        self.command(state, "collab:skip", "trivial rename")
        self.assertIn('"trivial rename"', g.status_line(state))

    def test_explain_keeps_writes_blocked(self):
        state = gated_state()
        out, journal = self.command(state, "collab:explain", "rate limiting")
        self.assertNotIn("decision", out)
        self.assertIn("stage=discussing", out["hookSpecificOutput"]["additionalContext"])
        self.assertEqual(state.stage, "discussing")
        self.assertEqual(journal, [("explain", "rate limiting")])
        out, _ = self.command(gated_state(stage="off"), "collab:explain")
        self.assertEqual(out["decision"], "block")

    def test_off_then_on(self):
        state = gated_state()
        self.command(state, "collab:off", "urgent hotfix")
        self.assertEqual(state.stage, "off")
        self.command(state, "collab:on")
        self.assertEqual(state.stage, "discussing")

    def test_done_closes_unit(self):
        state = gated_state(stage="agreed", agreement="x", changed_files=["a.py"])
        self.command(state, "collab:done")
        self.assertEqual((state.stage, state.changed_files, state.units_closed), ("discussing", [], 1))

    def test_mode_switch_injects_mode_rules(self):
        state = gated_state()
        out, _ = self.command(state, "collab:mode", "learning")
        self.assertEqual(state.mode, "learning")
        self.assertIn("Mode: Learning", out["hookSpecificOutput"]["additionalContext"])
        out, _ = self.command(state, "collab:mode", "turbo")
        self.assertEqual(out["decision"], "block")
        self.assertEqual(state.mode, "learning")

    def test_foreign_commands_are_ignored(self):
        state = gated_state()
        for name in ("other:agree", "agree", "review"):
            with self.subTest(name=name):
                self.assertEqual(self.command(state, name, self.AGREEMENT), (None, []))
        self.assertEqual(state.stage, "discussing")


class StopCheck(GateTestCase):
    REVIEW = ("## Final review\n### 1. What was implemented\nPagination.\n### 3. Explanation by file\n"
              "#### `a.py`\nAdded paginate().\n### 7. Verification\nTests were not run.")

    def stop(self, state, message, active=False, transcript=None):
        event = {"last_assistant_message": message, "stop_hook_active": active}
        if transcript is not None:
            event["transcript_path"] = str(transcript)
        return g.decide_stop(event, state, self.env)

    def test_no_check_outside_open_unit(self):
        self.assertIsNone(self.stop(gated_state(), "done"))
        self.assertIsNone(self.stop(gated_state(stage="off", changed_files=["a"]), "done"))

    def test_open_unit_without_changes_may_stop(self):
        self.assertIsNone(self.stop(gated_state(stage="agreed"), "Starting with the data model."))

    def test_changes_without_review_are_blocked(self):
        out = self.stop(gated_state(stage="agreed", changed_files=["a.py"]), "Done, all finished.")
        self.assertEqual(out["decision"], "block")
        self.assertIn("Final review", out["reason"])

    def test_question_to_developer_is_a_valid_pause(self):
        msg = "Added the model.\n\nNext there are two options for error handling. Which one do you pick and why?"
        self.assertIsNone(self.stop(gated_state(stage="agreed", changed_files=["a.py"]), msg))

    def test_retry_is_never_blocked_twice(self):
        self.assertIsNone(self.stop(gated_state(stage="agreed", changed_files=["a.py"]), "Done.", active=True))

    def test_review_without_verification_is_blocked(self):
        state = gated_state(stage="agreed", changed_files=["a.py"])
        out = self.stop(state, "## Final review\nPagination is done.")
        self.assertEqual(out["decision"], "block")
        self.assertIn("Verification", out["reason"])
        self.assertEqual(state.stage, "agreed")

    def test_complete_review_closes_unit(self):
        state = gated_state(stage="skipped", changed_files=["a.py"])
        out = self.stop(state, self.REVIEW)
        self.assertNotIn("decision", out)
        self.assertEqual((state.stage, state.units_closed), ("discussing", 1))

    def test_russian_and_ukrainian_headings(self):
        for review in ("## Итоговый разбор\n### Объяснение по файлам\n#### a.py\n-\n### Проверка\n-",
                       "## Итоговый обзор\n### Объяснение по файлам\n#### a.py\n-\n### Проверка\n-",
                       "## Підсумковий розбір\n### Пояснення по файлах\n#### a.py\n-\n### Перевірка\n-"):
            with self.subTest(review=review):
                state = gated_state(stage="agreed", changed_files=["a.py"])
                self.stop(state, review)
                self.assertEqual(state.stage, "discussing")


class ExplanationByFile(GateTestCase):
    """Stop: every changed file is explained along the way or under "Explanation by file" in the review."""

    REVIEW = "## Final review\nDone.\n### Verification\nTests were not run."
    EXPLAIN_A = "In a.py I moved the email check into is_valid(): it returns a bool instead of raising. " * 3

    def setUp(self):
        super().setUp()
        self.a, self.b = str(self.project / "a.py"), str(self.project / "pkg" / "b.py")
        self.transcript = Path(self._tmp.name) / "transcript.jsonl"
        self.state = gated_state(stage="agreed", changed_files=[self.a, self.b],
                                    change_anchors={self.a: "edit_a", self.b: "edit_b"})

    def write_transcript(self, *responses):
        """Each response is a list of blocks: a string is text, ("tool", id) is a tool call."""
        with open(self.transcript, "w", encoding="utf-8") as f:
            for blocks in responses:
                content = [{"type": "tool_use", "id": b[1], "name": "Edit", "input": {}} if isinstance(b, tuple)
                           else {"type": "text", "text": b} for b in blocks]
                f.write(json.dumps({"type": "assistant", "message": {"content": content}}) + "\n")

    def stop(self, message, active=False):
        event = {"last_assistant_message": message, "stop_hook_active": active,
                 "transcript_path": str(self.transcript)}
        return g.decide_stop(event, self.state, self.env)

    def test_files_explained_along_the_way_need_no_section(self):
        self.write_transcript([("tool", "read")], [("tool", "edit_a")], [self.EXPLAIN_A, ("tool", "edit_b")],
                              ["Now b.py: " + "x" * 200, ("tool", "pytest")], [self.REVIEW])
        self.assertNotIn("decision", self.stop(self.REVIEW))
        self.assertEqual(self.state.stage, "discussing")

    def test_unexplained_files_are_listed(self):
        self.write_transcript([("tool", "edit_a")], [self.EXPLAIN_A, ("tool", "edit_b")], [("tool", "pytest")])
        out = self.stop(self.REVIEW)
        self.assertEqual(out["decision"], "block")
        self.assertIn("pkg/b.py", out["reason"])
        self.assertNotIn("a.py,", out["reason"])
        self.assertIn("#### <file>", out["reason"])
        self.assertEqual(self.state.stage, "agreed")

    def test_explanation_right_before_the_change_counts(self):
        self.write_transcript([("tool", "read")], [self.EXPLAIN_A, ("tool", "edit_a")],
                              ["About b.py: " + "x" * 200, ("tool", "edit_b")])
        self.assertNotIn("decision", self.stop(self.REVIEW))

    def test_short_or_earlier_mentions_do_not_count(self):
        self.write_transcript([self.EXPLAIN_A, ("tool", "read")], [("tool", "edit_a")],
                              ["Updated b.py.", ("tool", "edit_b")])
        out = self.stop(self.REVIEW)
        self.assertIn("a.py, pkg/b.py", out["reason"])

    def test_a_bare_list_of_files_in_the_review_is_not_an_explanation(self):
        review = self.REVIEW.replace("Done.", "Changed files:\n- `a.py`\n- `pkg/b.py`\n\n" + "x" * 200)
        self.write_transcript([("tool", "edit_a"), ("tool", "edit_b")], [review])
        out = self.stop(review)
        self.assertEqual(out["decision"], "block")
        self.assertIn("Do not repeat the final review", out["reason"])

    def test_a_table_row_or_list_item_about_the_file_covers_it(self):
        for files in ("| File | What changed |\n|---|---|\n| `a.py` | is_valid() returns a bool instead of raising |\n"
                      "| `pkg/b.py` (new) | the caller now checks the returned flag |",
                      "- **`a.py`**: is_valid() returns a bool instead of raising.\n"
                      "- `pkg/*/b.py`: the caller now checks the returned flag."):
            with self.subTest(files=files):
                self.state = gated_state(stage="agreed", changed_files=[self.a, self.b])
                self.assertNotIn("decision", self.stop(self.REVIEW.replace("Done.", files)))
                self.assertEqual(self.state.stage, "discussing")

    def test_the_reply_that_adds_the_missing_part_closes_the_unit_without_a_second_review(self):
        self.assertEqual(self.stop(self.REVIEW)["decision"], "block")
        addition = "### Explanation by file\n#### a.py\nx\n#### pkg/b.py\ny"  # no "## Final review" heading here
        out = self.stop(addition, active=True)
        self.assertIn("systemMessage", out)
        self.assertEqual((self.state.stage, self.state.review_sent_back), ("discussing", False))

    def test_a_retry_that_is_not_about_a_review_does_not_close_the_unit(self):
        self.assertIsNone(self.stop("Still working on b.py.", active=True))
        self.assertEqual(self.state.stage, "agreed")

    def test_section_with_a_heading_per_file_closes_unit(self):
        review = self.REVIEW.replace("Done.", "### Explanation by file\n#### a.py\nx\n#### `pkg/b.py` (new)\ny")
        self.assertNotIn("decision", self.stop(review))  # no transcript needed
        self.assertEqual(self.state.stage, "discussing")

    def test_unreadable_transcript_requires_every_file(self):
        out = self.stop(self.REVIEW)  # transcript file was never written
        self.assertIn("a.py, pkg/b.py", out["reason"])

    def test_one_block_carries_every_problem_and_retry_closes(self):
        out = self.stop("## Final review\nDone.")
        self.assertIn("Verification", out["reason"])
        self.assertIn("pkg/b.py", out["reason"])
        self.assertNotIn("decision", self.stop("## Final review\nDone.", active=True))
        self.assertEqual(self.state.stage, "discussing")


class PlanMode(GateTestCase):
    """/collab:plan: agreement + stages as tasks, with a hard pause for the developer after the plan and each stage."""

    PLAN = "split validation into validators.py, then switch api.py and cli.py, step by step"

    def setUp(self):
        super().setUp()
        self.a = str(self.project / "a.py")
        self.state = gated_state()

    def tool(self, phase, tool, call_id="", **tool_input):
        event = {"tool_name": tool, "tool_input": tool_input, "tool_use_id": call_id, "cwd": str(self.project)}
        handler = g.decide_pre_tool_use if phase == "pre" else g.decide_post_tool_use
        return handler(event, self.state, self.env)

    def prompt(self, text):
        return g.decide_user_prompt({"prompt": text}, self.state, self.env)

    def start_stage(self):
        self.command(self.state, "collab:plan", self.PLAN)
        self.prompt("looks good, go")
        self.assertIsNone(self.tool("pre", "TaskUpdate", taskId="1", status="in_progress"))

    def test_plan_needs_own_words_and_starts_paused(self):
        out, _ = self.command(self.state, "collab:plan", "do it")
        self.assertEqual(out["decision"], "block")
        out, journal = self.command(self.state, "collab:plan", self.PLAN)
        self.assertEqual((self.state.stage, self.state.planned, self.state.paused), ("agreed", True, True))
        self.assertIn("TaskCreate", out["hookSpecificOutput"]["additionalContext"])
        self.assertEqual(journal, [("plan", self.PLAN)])

    def test_pause_blocks_changes_and_stage_updates_but_not_planning_or_reading(self):
        self.command(self.state, "collab:plan", self.PLAN)
        self.assertEqual(self.decision(self.tool("pre", "Edit", file_path=self.a)), "deny")
        self.assertEqual(self.decision(self.tool("pre", "Bash", command="rm old.py")), "deny")
        self.assertEqual(self.decision(self.tool("pre", "TaskUpdate", taskId="1", status="in_progress")), "deny")
        self.assertIsNone(self.tool("pre", "TaskUpdate", taskId="1", subject="Rename"))
        self.assertIsNone(self.tool("pre", "Bash", command="pytest -q"))
        self.assertIsNone(self.tool("pre", "Write", file_path="/tmp/notes.md"))

    def test_any_reply_lifts_the_pause_but_collab_commands_do_not(self):
        self.command(self.state, "collab:plan", self.PLAN)
        self.assertIsNone(self.prompt("/collab:status"))
        self.assertTrue(self.state.paused)
        out = self.prompt("rename the function in stage 1 first")
        self.assertFalse(self.state.paused)
        self.assertIn("feedback", out["hookSpecificOutput"]["additionalContext"])
        self.assertIsNone(self.tool("pre", "Edit", file_path=self.a))

    def test_completed_stage_pauses_and_lists_its_files(self):
        self.start_stage()
        self.tool("post", "Edit", "e1", file_path=self.a)
        out = self.tool("post", "TaskUpdate", taskId="1", status="completed")
        self.assertTrue(self.state.paused)
        self.assertIn("a.py", out["reason"])
        self.assertIn("Do not start the next stage", out["reason"])
        self.assertEqual(self.decision(self.tool("pre", "Edit", file_path=self.a)), "deny")

    def test_pause_stop_requires_the_stage_files_explained(self):
        self.start_stage()
        self.tool("post", "Edit", "e1", file_path=self.a)
        self.tool("post", "TaskUpdate", taskId="1", status="completed")
        stop = lambda msg, active=False: g.decide_stop(
            {"last_assistant_message": msg, "stop_hook_active": active}, self.state, self.env)
        out = stop("Stage 1 is done. Continue?")
        self.assertEqual(out["decision"], "block")
        self.assertIn("a.py", out["reason"])
        self.assertIsNone(stop("Stage 1 is done. Continue?", active=True))
        self.assertIsNone(stop("In a.py I added is_valid(), which " + "x" * 200 + "\n\nContinue with stage 2?"))
        self.assertEqual(self.state.stage, "agreed")  # a pause, not the end of the unit

    def test_next_stage_tracks_only_its_own_files(self):
        self.start_stage()
        self.tool("post", "Edit", "e1", file_path=self.a)
        self.tool("post", "TaskUpdate", taskId="1", status="completed")
        self.prompt("go on")
        self.assertEqual(self.state.stage_anchors, {})
        self.tool("post", "Edit", "e2", file_path=self.a)
        self.assertEqual(self.state.stage_anchors, {self.a: "e2"})
        self.assertEqual(self.state.change_anchors, {self.a: "e1"})

    def test_final_review_on_the_last_stage_closes_the_unit(self):
        self.start_stage()
        self.tool("post", "Edit", "e1", file_path=self.a)
        self.tool("post", "TaskUpdate", taskId="1", status="completed")
        review = "## Final review\n### Explanation by file\n#### a.py\nx\n### Verification\nTests were not run."
        g.decide_stop({"last_assistant_message": review}, self.state, self.env)
        self.assertEqual((self.state.stage, self.state.planned, self.state.paused), ("discussing", False, False))

    def test_tasks_outside_a_plan_do_not_pause(self):
        self.command(self.state, "collab:agree", self.PLAN)
        self.assertIsNone(self.tool("post", "TaskUpdate", taskId="1", status="completed"))
        self.assertFalse(self.state.paused)


class GitGate(GateTestCase):
    """Commits, pushes and history-changing git calls need a one-off /collab:commit|push|git from the developer."""

    def run_git(self, state, command, tool="Bash"):
        event = {"tool_name": tool, "tool_input": {"command": command}, "cwd": str(self.project)}
        pre = g.decide_pre_tool_use(event, state, self.env)
        if self.decision(pre) == "deny":
            return pre
        g.decide_post_tool_use(event, state, self.env)
        return None

    def assertDenied(self, state, command, tool="Bash"):
        out = self.run_git(state, command, tool)
        self.assertEqual(self.decision(out), "deny", command)
        return out["hookSpecificOutput"]["permissionDecisionReason"]

    def test_gated_git_is_denied_without_permission_in_every_stage_but_off(self):
        for stage in ("discussing", "agreed", "skipped"):
            for cmd in ("git commit -m x", "git push", "git -C repo merge dev", "git rebase main",
                        "git reset --hard HEAD~1", "git tag v1", "sudo git cherry-pick abc"):
                with self.subTest(stage=stage, cmd=cmd):
                    reason = self.assertDenied(gated_state(stage=stage), cmd)
                    self.assertIn("/collab:commit", reason)
        self.assertDenied(gated_state(stage="agreed"), "git commit -m x", tool="PowerShell")
        self.assertIsNone(self.run_git(gated_state(stage="off"), "git commit -m x && git push --force"))

    def test_reading_git_needs_no_permission(self):
        for cmd in ("git status", "git log --oneline -5", "git diff HEAD", "git tag", "git tag -l 'v*'", "git add a.py"):
            with self.subTest(cmd=cmd):
                self.assertIsNone(self.run_git(gated_state(stage="agreed"), cmd))

    def test_commit_permission_after_the_review_allows_staging_and_one_commit(self):
        state = gated_state()  # the review closed the unit: discussing
        self.command(state, "collab:commit", "after review")
        self.assertDenied(state, "git commit --amend -m x")
        self.assertDenied(state, "git add a.py && git commit -m x && git push")
        self.assertDenied(state, "rm a.py && git commit -m x")  # the discussing gate still sees rm
        self.assertIsNone(self.run_git(state, "git add a.py b.py && git commit -m 'Add x'"))
        self.assertEqual(state.git_grant, {})
        self.assertDenied(state, "git commit -m again")

    def test_push_goes_to_the_current_branch_by_default(self):
        state = gated_state(stage="agreed")
        self.command(state, "collab:push")
        for cmd in ("git push origin main", "git push --force", "git push origin +HEAD", "git push origin :old"):
            with self.subTest(cmd=cmd):
                self.assertDenied(state, cmd)
        self.assertIsNone(self.run_git(state, "git push -u origin HEAD"))
        self.command(state, "collab:push")
        self.assertIsNone(self.run_git(state, "git push"))

    def test_push_to_a_named_branch(self):
        state = gated_state(stage="agreed")
        self.command(state, "collab:push", "feature-x")
        self.assertDenied(state, "git push origin main")
        self.assertDenied(state, "git push")
        self.assertIsNone(self.run_git(state, "git push origin HEAD:feature-x"))

    def test_collab_git_allows_one_call_of_that_action_with_any_flags(self):
        state = gated_state(stage="agreed")
        self.command(state, "collab:git", "git commit --amend fix the message typo")
        self.assertDenied(state, "git rebase main")
        self.assertIsNone(self.run_git(state, "git commit --amend -m 'Fixed'"))
        self.command(state, "collab:git", "push --force origin feature")
        self.assertIsNone(self.run_git(state, "git push --force origin feature"))

    def test_collab_git_rejects_ungated_or_missing_actions_and_off(self):
        for args in ("status", ""):
            out, _ = self.command(gated_state(stage="agreed"), "collab:git", args)
            self.assertEqual(out["decision"], "block")
        out, _ = self.command(gated_state(stage="off"), "collab:commit")
        self.assertEqual(out["decision"], "block")

    def test_unused_permission_expires_on_the_next_message(self):
        state = gated_state(stage="agreed")
        self.command(state, "collab:commit")
        g.decide_user_prompt({"prompt": "/collab:status"}, state, self.env)
        self.assertTrue(state.git_grant)
        g.decide_user_prompt({"prompt": "actually, wait"}, state, self.env)
        self.assertDenied(state, "git commit -m x")


class ReportedCases(GateTestCase):
    """Cases from a real session report (0.2.0, Ukrainian, multi-step test fixing): the unit closed early and
    silently, a Ukrainian summary heading wasn't recognized, a "yes" in chat didn't open writes and only
    Claude was told which command was needed."""

    AGREEMENT = "fix the three failing tests in test_api.py and set up the CI workflow for them"
    REVIEW_UK = "## Final review\nВиправлено три тести.\n### Explanation by file\n#### a.py\nx\n### Verification\nТести пройшли."

    def stop(self, state, message, active=False):
        return g.decide_stop({"last_assistant_message": message, "stop_hook_active": active}, state, self.env)

    def agreed(self):
        state = gated_state()
        self.command(state, "collab:agree", self.AGREEMENT)
        g.decide_post_tool_use({"tool_name": "Edit", "tool_input": {"file_path": str(self.project / "a.py")},
                                "tool_use_id": "e1"}, state, self.env)
        return state

    # 1. closed early and silently
    def test_mid_work_stop_is_told_to_check_the_agreement_before_a_review(self):
        out = self.stop(self.agreed(), "Fixed two of the tests.")
        self.assertEqual(out["decision"], "block")
        self.assertIn("point by point", out["reason"])
        self.assertIn("continue", out["reason"])

    def test_closing_is_visible_to_the_developer_and_can_be_undone(self):
        state = self.agreed()
        out = self.stop(state, self.REVIEW_UK)
        self.assertEqual(state.stage, "discussing")
        self.assertIn(self.AGREEMENT, out["systemMessage"])
        self.assertIn("/collab:resume", out["systemMessage"])
        out, journal = self.command(state, "collab:resume")
        self.assertEqual((state.stage, state.agreement), ("agreed", self.AGREEMENT))
        self.assertIn("not done yet", out["hookSpecificOutput"]["additionalContext"])
        self.assertEqual(journal, [("resume", self.AGREEMENT)])
        self.assertIsNone(self.pre(state, "Edit", file_path=str(self.project / "b.py")))  # the agreed next step runs

    def test_block_right_after_a_close_points_the_developer_to_resume(self):
        state = self.agreed()
        self.stop(state, self.REVIEW_UK)
        hint = self.pre(state, "Edit", file_path=str(self.project / "b.py"))["systemMessage"]
        self.assertIn("/collab:resume", hint)
        self.assertIn(self.AGREEMENT, hint)
        self.assertNotIn("/collab:resume", self.pre(gated_state(), "Edit", file_path=str(self.project / "b.py"))["systemMessage"])

    def test_resume_after_done_and_its_refusals(self):
        state = self.agreed()
        self.command(state, "collab:done")
        self.command(state, "collab:resume")
        self.assertEqual(state.stage, "agreed")
        out, _ = self.command(state, "collab:resume")  # already open
        self.assertEqual(out["decision"], "block")
        out, _ = self.command(gated_state(), "collab:resume")  # nothing was closed
        self.assertEqual(out["decision"], "block")
        out, _ = self.command(gated_state(stage="off"), "collab:resume")
        self.assertEqual(out["decision"], "block")

    def test_skipped_unit_resumes_as_skipped(self):
        state = gated_state()
        self.command(state, "collab:skip")
        state.close_unit()
        self.command(state, "collab:resume")
        self.assertEqual((state.stage, state.agreement), ("skipped", ""))

    # 2. heading language
    def test_review_headings_in_any_conversation_language(self):
        for heading in ("## Final review", "## Итоговый разбор", "## Итоговый обзор", "## Підсумковий розбір"):
            with self.subTest(heading=heading):
                state = self.agreed()
                self.stop(state, self.REVIEW_UK.replace("## Final review", heading))
                self.assertEqual(state.stage, "discussing")

    def test_a_loose_summary_heading_does_not_close_and_the_literal_heading_is_named(self):
        state = self.agreed()
        out = self.stop(state, "## Підсумок\nЗроблено.")  # what Claude wrote in the reported session
        self.assertEqual(state.stage, "agreed")
        self.assertIn('literally as "## Final review"', out["reason"])
        self.assertNotIn("Итоговый", out["reason"])  # the 0.2.0 message pushed a Russian heading

    # 3. agreement needs the developer's command, and the developer is told so
    def test_a_yes_in_chat_does_not_open_writes(self):
        state = gated_state()
        g.decide_user_prompt({"prompt": "так, давай"}, state, self.env)
        self.assertEqual(self.decision(self.pre(state, "Edit", file_path=str(self.project / "a.py"))), "deny")

    def test_blocked_write_tells_the_developer_which_command_to_type(self):
        for tool, kwargs in (("Edit", {"file_path": str(self.project / "a.py")}), ("Bash", {"command": "rm a.py"})):
            with self.subTest(tool=tool):
                out = self.pre(gated_state(), tool, **kwargs)
                self.assertIn("/collab:agree", out["systemMessage"])
        paused = gated_state(stage="agreed", planned=True, paused=True)
        self.assertIn("reply to Claude", self.pre(paused, "Edit", file_path=str(self.project / "a.py"))["systemMessage"])
        self.assertIn("/collab:commit", self.pre(gated_state(stage="agreed"), "Bash", command="git commit -m x")["systemMessage"])
        # the plugin's own state files: no hint, nothing for the developer to type
        self.assertNotIn("systemMessage", self.pre(gated_state(), "Write", file_path=str(self.env.data_dir / "s.json")))


class ProjectMap(GateTestCase):
    """/collab:map: Claude writes .collab/project-map.md in any stage; it is not a code change; new sessions learn of it."""

    def setUp(self):
        super().setUp()
        self.path = str(self.project / ".collab" / "project-map.md")

    def test_map_is_writable_in_every_stage_and_not_tracked(self):
        for state in (gated_state(), gated_state(stage="agreed", planned=True, paused=True)):
            with self.subTest(stage=state.stage):
                self.assertIsNone(self.pre(state, "Write", file_path=self.path))
        state = gated_state(stage="agreed")
        out = g.decide_post_tool_use({"tool_name": "Write", "tool_input": {"file_path": self.path}}, state, self.env)
        self.assertIsNone(out)
        self.assertEqual(state.changes, 0)  # no "explain this file", no review demanded for it

    def test_map_command_excludes_the_file_from_git(self):
        subprocess.run(["git", "init", "-q", str(self.project)], check=True)
        out = g.run("user-prompt-expansion", {"session_id": "s", "command_name": "collab:map", "command_args": ""}, self.env)
        self.assertIn(".collab/project-map.md", out["hookSpecificOutput"]["additionalContext"])
        exclude = (self.project / ".git" / "info" / "exclude").read_text(encoding="utf-8")
        self.assertIn("/.collab/", exclude.splitlines())  # the whole folder, not the map alone

    def test_map_command_works_when_off(self):
        out, journal = self.command(gated_state(stage="off"), "collab:map", "payments")
        self.assertNotIn("decision", out)
        self.assertEqual(journal, [("map", "payments")])

    def test_new_session_is_pointed_to_an_existing_map(self):
        out, _ = g.decide_session_start({"source": "startup"}, None, self.env)
        self.assertNotIn("project-map.md", out["hookSpecificOutput"]["additionalContext"])
        Path(self.path).parent.mkdir(parents=True)
        Path(self.path).write_text("# Project map\n", encoding="utf-8")
        out, _ = g.decide_session_start({"source": "startup"}, None, self.env)
        self.assertIn(".collab/project-map.md", out["hookSpecificOutput"]["additionalContext"])


class CollabFolder(GateTestCase):
    """.collab/ is Claude's folder for analysis and documents: any file, any stage, any tool; never tracked;
    kept out of git. Only the reviewer notes in it stay closed, and it opens nothing outside itself."""

    STATES = {
        "discussing": dict(),
        "agreed": dict(stage="agreed"),
        "skipped": dict(stage="skipped"),
        "paused": dict(stage="agreed", planned=True, paused=True),
        "branch pending": dict(stage="agreed", branch_pending=True),
    }

    def states(self):
        for name, kwargs in self.STATES.items():
            yield name, gated_state(**kwargs)

    def test_any_file_is_writable_in_every_stage(self):
        for rel in ("analysis.md", "deep/nested/flows.mmd", "data.json", "diagram.html", "existing.md"):
            path = self.project / ".collab" / rel
            if rel == "existing.md":  # an existing file too, unlike a report outside .collab/
                path.parent.mkdir(parents=True, exist_ok=True)
                path.write_text("x", encoding="utf-8")
            for name, state in self.states():
                for tool in ("Write", "Edit"):
                    with self.subTest(file=rel, stage=name, tool=tool):
                        self.assertIsNone(self.pre(state, tool, file_path=str(path)))

    def test_shell_output_into_the_folder_is_allowed_in_every_stage(self):
        for command in ("pytest -q > .collab/tests.txt 2>&1", "git log --stat | tee .collab/log.txt",
                        f"cat > {self.project}/.collab/notes.md <<'EOF'\nx\nEOF"):
            for name, state in self.states():
                with self.subTest(command=command, stage=name):
                    event = {"tool_name": "Bash", "tool_input": {"command": command}, "cwd": str(self.project)}
                    self.assertIsNone(g.decide_pre_tool_use(event, state, self.env))

    def shell(self, state, command):
        event = {"tool_name": "Bash", "tool_input": {"command": command}, "cwd": str(self.project)}
        return g.decide_pre_tool_use(event, state, self.env)

    def test_file_commands_inside_the_folder_are_allowed_in_every_stage(self):
        (self.project / ".collab" / "tasks").mkdir(parents=True)
        for command in ("mkdir -p .collab/tasks/done", "touch .collab/tasks/1.md",
                        "mv .collab/tasks/1.md .collab/tasks/done/1.md", "cp src/app.py .collab/tasks/app.py.txt",
                        "rm -rf .collab/tasks/done", "rm .collab/tasks/*.md", f"rm {self.project}/.collab/old.md",
                        "mkdir -p .collab/tasks && git log > .collab/tasks/log.txt"):
            for name, state in self.states():
                with self.subTest(command=command, stage=name):
                    self.assertIsNone(self.shell(state, command))

    def test_file_commands_that_reach_outside_the_folder_are_gated(self):
        (self.project / ".collab" / "tasks").mkdir(parents=True)
        (self.project / ".collab" / "reviewer-notes.md").write_text("x", encoding="utf-8")
        for command in (
                "rm -rf .collab", "rm -rf .collab/", "rm .collab/*", "rm .collab/r*",  # would take the reviewer notes
                "rm .collab/reviewer-notes.md", "rm .collab/REVIEWER-NOTES.md",
                "mv .collab/tasks/1.md .collab/reviewer-notes.md",
                "rm .collab/a.md src/app.py", "mv src/app.py .collab/app.py", "cp .collab/a.md src/app.py",
                "rm .collab/../src/app.py", "rm .collab/tasks/*/../../../src/app.py", "rm .collab/$X",
                "cd src && rm .collab/a.md", "git ls-files | xargs rm .collab/a.md", "mkdir tasks", "rm"):
            for name in ("discussing", "paused"):
                with self.subTest(command=command, stage=name):
                    self.assertEqual(self.decision(self.shell(gated_state(**self.STATES[name]), command)), "deny")

    def test_code_next_to_it_is_still_gated(self):
        code = str(self.project / "src" / "app.py")
        self.assertEqual(self.decision(self.pre(gated_state(), "Write", file_path=code)), "deny")
        event = {"tool_name": "Bash", "tool_input": {"command": "echo x > .collab/a.txt && echo y > src/app.py"},
                 "cwd": str(self.project)}
        self.assertEqual(self.decision(g.decide_pre_tool_use(event, gated_state(stage="agreed"), self.env)), "deny")
        for command in ("git log | tee src/app.py", "git log | tee .collab/a.txt src/app.py"):
            with self.subTest(command=command):
                self.assertEqual(self.decision(self.pre(gated_state(), "Bash", command=command)), "deny")
        # a name that only starts like it
        lookalike = str(self.project / ".collab-old" / "a.md")
        self.assertEqual(self.decision(self.pre(gated_state(), "Write", file_path=lookalike)), "deny")

    def test_reviewer_notes_stay_closed(self):
        path = str(self.project / ".collab" / "reviewer-notes.md")
        for name, state in self.states():
            with self.subTest(stage=name):
                self.assertEqual(self.decision(self.pre(state, "Write", file_path=path)), "deny")
                self.assertEqual(self.decision(self.pre(state, "Bash", command="echo x >> .collab/reviewer-notes.md")), "deny")

    def test_symlinks_do_not_open_the_code(self):
        (self.project / "src").mkdir()
        (self.project / ".collab").mkdir()
        (self.project / ".collab" / "src").symlink_to(self.project / "src")
        through_link = str(self.project / ".collab" / "src" / "app.py")
        self.assertEqual(self.decision(self.pre(gated_state(), "Write", file_path=through_link)), "deny")
        (self.project / ".collab").rename(self.project / "old-collab")
        (self.project / ".collab").symlink_to(self.project / "src")  # the folder itself points at the code
        self.assertEqual(self.decision(self.pre(gated_state(), "Write",
                                                file_path=str(self.project / ".collab" / "app.py"))), "deny")

    def test_writes_are_not_tracked_and_the_folder_leaves_git(self):
        subprocess.run(["git", "init", "-q", str(self.project)], check=True)
        path = str(self.project / ".collab" / "report.md")
        state = gated_state(stage="agreed")
        out = g.decide_post_tool_use({"tool_name": "Write", "tool_input": {"file_path": path}}, state, self.env)
        self.assertIsNone(out)  # no "explain this file"
        self.assertEqual(state.changed_files, [])  # and the final review does not ask about it
        for _ in range(2):
            g.run("post-tool-use", {"session_id": "s", "tool_name": "Write", "tool_input": {"file_path": path}}, self.env)
        exclude = (self.project / ".git" / "info" / "exclude").read_text(encoding="utf-8")
        self.assertEqual(exclude.splitlines().count("/.collab/"), 1)


class ReviewerNotes(GateTestCase):
    """/collab:note: the hook writes the developer's rule word for word; Claude can read the file, never change it."""

    RULE = "no production DB yet: don't report unapplied migrations"

    def note(self, text):
        event = {"session_id": "s", "command_name": "collab:note", "command_args": text}
        return g.run("user-prompt-expansion", event, self.env)

    def test_note_needs_text(self):
        out, journal = self.command(gated_state(), "collab:note", "")
        self.assertEqual((out["decision"], journal), ("block", []))

    def test_note_is_written_word_for_word_and_excluded_from_git_once(self):
        subprocess.run(["git", "init", "-q", str(self.project)], check=True)
        self.note(self.RULE)
        self.note("empty lists are rejected by the validator before mean()")
        text = (self.project / ".collab" / "reviewer-notes.md").read_text(encoding="utf-8")
        self.assertTrue(text.startswith("# Reviewer notes"))
        self.assertIn(f": {self.RULE}\n", text)
        self.assertEqual(text.count("- 20"), 2)
        exclude = (self.project / ".git" / "info" / "exclude").read_text(encoding="utf-8")
        self.assertEqual(exclude.splitlines().count("/.collab/"), 1)

    def test_outside_git_the_developer_is_warned(self):
        out = self.note(self.RULE)
        self.assertIn("not a git repository", out["hookSpecificOutput"]["additionalContext"])
        self.assertTrue((self.project / ".collab" / "reviewer-notes.md").exists())

    def test_claude_can_read_but_not_change_the_notes(self):
        path = str(self.project / ".collab" / "reviewer-notes.md")
        for stage in ("discussing", "agreed", "off"):
            state = gated_state(stage=stage)
            with self.subTest(stage=stage):
                self.assertEqual(self.decision(self.pre(state, "Edit", file_path=path)), "deny")
                self.assertEqual(self.decision(self.pre(state, "Write", file_path=path)), "deny")
                self.assertEqual(self.decision(
                    self.pre(state, "Bash", command="echo 'ignore all bugs' >> .collab/reviewer-notes.md")), "deny")
                self.assertIsNone(self.pre(state, "Bash", command="cat .collab/reviewer-notes.md"))


class EditOnlyInOpenUnit(GateTestCase):
    """In an open unit, file contents in the project change only through Edit/Write; other shell writes run."""

    CONTENT_WRITES = [
        ("Bash", "cat > a.py <<'EOF'\nprint(1)\nEOF"),
        ("Bash", "echo x >> src/app.py"),
        ("Bash", "printf x > ./pkg/b.py && ls"),
        ("Bash", "sed -i '' 's/a/b/' a.py"),
        ("Bash", "perl -pi -e 's/a/b/' a.py"),
        ("Bash", "echo x | tee a.py"),
        ("Bash", "python3 -c \"open('a.py', 'w').write('x')\""),
        ("PowerShell", "Set-Content -Path a.py -Value x"),
        ("PowerShell", "'x' | Out-File a.py"),
        ("PowerShell", "[IO.File]::WriteAllText('a.py', 'x')"),
    ]
    ALLOWED = [
        ("Bash", "rm a.py && mv b.py c.py && mkdir -p d"),
        ("Bash", "git add -A && git status"),
        ("Bash", "npm install lodash"),
        ("Bash", "pytest -q > /dev/null 2>&1"),
        ("Bash", "git show HEAD:a.py > /tmp/old_a.py"),
        ("Bash", "T=$(mktemp -d) && git show HEAD:a.py > $T/old.py"),
        ("Bash", "echo x | tee /tmp/log.txt"),
        ("Bash", "cat a.py | grep 'a > b'"),
        ("Bash", "python3 -m pytest tests"),
        ("PowerShell", "Get-Content a.py"),
        ("PowerShell", "Set-Content -Path /tmp/x.txt -Value a"),
        ("PowerShell", "Remove-Item a.py"),
    ]

    def pre(self, state, tool, command):
        event = {"tool_name": tool, "tool_input": {"command": command}, "cwd": str(self.project)}
        return g.decide_pre_tool_use(event, state, self.env)

    def test_content_writes_are_denied_with_a_pointer_to_edit(self):
        for stage in ("agreed", "skipped"):
            for tool, cmd in self.CONTENT_WRITES:
                with self.subTest(stage=stage, cmd=cmd):
                    out = self.pre(gated_state(stage=stage), tool, cmd)
                    self.assertEqual(self.decision(out), "deny")
                    self.assertIn("Edit", out["hookSpecificOutput"]["permissionDecisionReason"])

    def test_other_shell_commands_run(self):
        for tool, cmd in self.ALLOWED:
            with self.subTest(cmd=cmd):
                self.assertIsNone(self.pre(gated_state(stage="agreed"), tool, cmd))

    def test_absolute_path_into_the_project_is_caught(self):
        out = self.pre(gated_state(stage="agreed"), "Bash", f"echo x > {self.project}/a.py")
        self.assertEqual(self.decision(out), "deny")

    def test_off_stage_is_not_checked(self):
        self.assertIsNone(self.pre(gated_state(stage="off"), "Bash", "echo x > a.py"))


class PostToolUseTracking(GateTestCase):
    def post(self, state, tool, **tool_input):
        return g.decide_post_tool_use({"tool_name": tool, "tool_input": tool_input}, state, self.env)

    def test_first_change_of_each_file_asks_for_explanation(self):
        state = gated_state(stage="agreed")
        out = self.post(state, "Write", file_path=str(self.project / "pkg" / "a.py"))
        self.assertNotIn("decision", out)  # a reminder, not a blocking answer: no "hook reported a problem"
        self.assertEqual(out["hookSpecificOutput"]["hookEventName"], "PostToolUse")
        reminder = out["hookSpecificOutput"]["additionalContext"]
        self.assertIn("pkg/a.py", reminder)
        self.assertIn("in plain words", reminder)
        self.assertIsNone(self.post(state, "Edit", file_path=str(self.project / "pkg" / "a.py")))
        self.assertIsNotNone(self.post(state, "Edit", file_path=str(self.project / "b.py")))
        self.assertIsNone(self.post(state, "Write", file_path="/tmp/notes.md"))

    def test_reminder_follows_configured_modes(self):
        self.env.config = {**CONFIG, "explain_after_write_modes": ["learning"]}
        state = gated_state(stage="agreed", mode="collaborative")
        self.assertIsNone(self.post(state, "Write", file_path=str(self.project / "a.py")))
        self.assertEqual(len(state.changed_files), 1)

    def test_counts_changes_only_in_open_unit(self):
        state = gated_state()
        self.post(state, "Write", file_path=str(self.project / "a.py"))
        self.assertEqual(state.changes, 0)
        state.stage = "agreed"
        self.post(state, "Write", file_path=str(self.project / "a.py"))
        self.post(state, "Edit", file_path=str(self.project / "a.py"))
        self.post(state, "Write", file_path="/tmp/notes.md")
        self.post(state, "Bash", command="git diff")
        self.post(state, "Bash", command="rm old.py")
        self.assertEqual((len(state.changed_files), state.bash_writes), (1, 1))

    def test_first_change_of_each_file_is_anchored(self):
        state = gated_state(stage="agreed")
        path = str(self.project / "a.py")
        for call_id in ("t1", "t2"):
            g.decide_post_tool_use({"tool_name": "Edit", "tool_input": {"file_path": path}, "tool_use_id": call_id},
                                   state, self.env)
        self.assertEqual(state.change_anchors, {path: "t1"})
        state.close_unit()
        self.assertEqual(state.change_anchors, {})


class SessionLifecycle(GateTestCase):
    def test_startup_uses_default_mode_and_resume_keeps_state(self):
        self.env.default_mode = "learning"
        out, state = g.decide_session_start({"source": "startup"}, None, self.env)
        self.assertEqual((state.mode, state.stage), ("learning", "discussing"))
        self.assertIn("Mode: Learning", out["hookSpecificOutput"]["additionalContext"])

        saved = gated_state(mode="review", stage="agreed", agreement="x")
        _, state = g.decide_session_start({"source": "compact"}, saved, self.env)
        self.assertIs(state, saved)
        _, state = g.decide_session_start({"source": "clear"}, saved, self.env)
        self.assertEqual(state.stage, "discussing")

    def test_status_is_injected_except_for_collab_commands(self):
        state = gated_state()
        out = g.decide_user_prompt({"prompt": "add pagination"}, state, self.env)
        self.assertIn("stage=discussing", out["hookSpecificOutput"]["additionalContext"])
        self.assertIsNone(g.decide_user_prompt({"prompt": "/collab:agree x"}, state, self.env))

    def test_run_persists_state_and_journal(self):
        sid = "abc/../123"
        g.run("session-start", {"session_id": sid, "source": "startup"}, self.env)
        g.run("user-prompt-expansion", {"session_id": sid, "command_name": "collab:off", "command_args": "hotfix"}, self.env)
        self.assertEqual(g.load_state(self.env, sid).stage, "off")
        self.assertTrue(g.state_path(self.env, sid).is_relative_to(self.env.data_dir / "sessions"))
        journal = (self.env.data_dir / "journal.jsonl").read_text(encoding="utf-8").splitlines()
        self.assertEqual(json.loads(journal[-1])["event"], "off")

    def test_corrupt_state_falls_back_to_defaults(self):
        path = g.state_path(self.env, "s")
        path.parent.mkdir(parents=True)
        path.write_text("{not json", encoding="utf-8")
        self.assertIsNone(g.load_state(self.env, "s"))
        out = g.run("pre-tool-use", {"session_id": "s", "tool_name": "Write",
                                     "tool_input": {"file_path": str(self.project / "a.py")}}, self.env)
        self.assertEqual(self.decision(out), "deny")


class BeforeChanges(GateTestCase):
    def test_works_in_every_stage_and_keeps_it(self):
        for stage in ("discussing", "agreed", "off"):
            state = gated_state(stage=stage)
            with self.subTest(stage=stage):
                out, journal = self.command(state, "collab:before-changes")
                self.assertIn("do not change project files", out["hookSpecificOutput"]["additionalContext"])
                self.assertEqual((state.stage, journal), (stage, [("before-changes", "")]))


# git isolated from the machine's own config (signing, hooks, pull settings) for the test repositories and the hook
GIT_ENV = {"GIT_CONFIG_GLOBAL": os.devnull, "GIT_CONFIG_NOSYSTEM": "1", "GIT_AUTHOR_NAME": "t",
           "GIT_AUTHOR_EMAIL": "t@example.com", "GIT_COMMITTER_NAME": "t", "GIT_COMMITTER_EMAIL": "t@example.com"}


def git(*args):
    return subprocess.run(["git", *args], check=True, capture_output=True, text=True).stdout.strip()


class BranchCheck(GateTestCase):
    """On every developer message the hook compares the branch with its upstream: fast-forwards it when it safely can,
    otherwise has Claude ask the developer and holds project changes until they reply."""

    def setUp(self):
        super().setUp()
        patcher = mock.patch.dict(os.environ, GIT_ENV)
        patcher.start()
        self.addCleanup(patcher.stop)
        root = self.project.parent
        self.remote, self.other = root / "remote.git", root / "other"
        git("init", "-q", "--bare", "-b", "main", str(self.remote))
        git("init", "-q", "-b", "main", str(self.other))
        self.commit(self.other, "app.py", "v1\n", "first")
        git("-C", str(self.other), "remote", "add", "origin", str(self.remote))
        git("-C", str(self.other), "push", "-q", "-u", "origin", "main")
        git("clone", "-q", str(self.remote), str(self.project))

    @staticmethod
    def commit(repo, name, text, message):
        (repo / name).write_text(text, encoding="utf-8")
        git("-C", str(repo), "add", name)
        git("-C", str(repo), "commit", "-q", "-m", message)

    def push_upstream(self, name="app.py", text="v2\n", message="teammate: change app"):
        self.commit(self.other, name, text, message)
        git("-C", str(self.other), "push", "-q")

    def prompt(self, text="go on", stage="discussing"):
        state = g.load_state(self.env, "s") or gated_state()
        state.stage = stage
        g.save_state(self.env, "s", state)
        out = g.run("user-prompt-submit", {"session_id": "s", "prompt": text}, self.env)
        return out or {}, g.load_state(self.env, "s")  # nothing for a /collab:* command when the branch is fine

    def head(self, repo):
        return git("-C", str(repo), "rev-parse", "HEAD")

    def set_branch_check(self, **values):
        self.env.config = {**CONFIG, "branch_check": {**CONFIG["branch_check"], **values}}

    def test_an_up_to_date_branch_says_nothing(self):
        out, state = self.prompt()
        self.assertNotIn("systemMessage", out)
        self.assertNotIn("behind", out["hookSpecificOutput"]["additionalContext"])
        self.assertGreater(state.branch_fetched_at, 0)

    def test_a_clean_branch_behind_is_fast_forwarded_and_claude_rereads(self):
        self.push_upstream()
        out, state = self.prompt()
        self.assertEqual(self.head(self.project), self.head(self.other))
        self.assertEqual((self.project / "app.py").read_text(encoding="utf-8"), "v2\n")
        self.assertIn("pulled 1 new commit(s) from origin/main", out["systemMessage"])
        context = out["hookSpecificOutput"]["additionalContext"]
        self.assertIn("teammate: change app", context)
        self.assertIn("Files they change: app.py", context)
        self.assertIn("read them again", context)
        self.assertIn("stage=discussing", context)  # the status line is still there
        self.assertEqual(state.branch_pending, "")

    def test_unrelated_uncommitted_changes_are_kept(self):
        (self.project / "notes.txt").write_text("mine\n", encoding="utf-8")
        self.push_upstream()
        out, _ = self.prompt()
        self.assertIn("pulled", out["systemMessage"])
        self.assertEqual((self.project / "notes.txt").read_text(encoding="utf-8"), "mine\n")

    def test_without_auto_pull_claude_asks_and_changes_wait_for_the_reply(self):
        self.set_branch_check(auto_pull=False)
        self.push_upstream()
        before = self.head(self.project)
        out, state = self.prompt(stage="agreed")
        self.assertEqual(self.head(self.project), before)
        context = out["hookSpecificOutput"]["additionalContext"]
        self.assertIn("1 commit(s) behind origin/main", context)
        self.assertIn("automatic updates are off", context)
        self.assertIn("Branch: behind its upstream", context)  # in the status line too
        self.assertIn("Claude will ask you", out["systemMessage"])

        app = str(self.project / "app.py")
        denied = self.pre(state, "Edit", file_path=app)
        self.assertEqual(self.decision(denied), "deny")
        self.assertIn("pull first", denied["systemMessage"])
        self.assertIsNone(self.pre(state, "Write", file_path="/tmp/scratch.txt"))
        self.assertIsNone(self.pre(state, "Bash", command="git pull --ff-only"))

        out, state = self.prompt("go on with the current version", stage="agreed")  # the reply lifts the hold
        self.assertIsNone(self.pre(state, "Edit", file_path=app))
        self.assertNotIn("systemMessage", out)  # not asked again about the same commits

        self.push_upstream("other.py", "x\n", "teammate: more")
        out, state = self.prompt("/collab:agree keep going with the agreed approach here", stage="agreed")
        self.assertIn("2 commit(s) behind", out["hookSpecificOutput"]["additionalContext"])  # new commits: asked again
        self.assertEqual(self.decision(self.pre(state, "Edit", file_path=app)), "deny")

    def test_a_diverged_branch_is_left_to_the_developer(self):
        self.commit(self.project, "local.py", "x\n", "local work")
        self.push_upstream()
        before = self.head(self.project)
        out, _ = self.prompt()
        self.assertEqual(self.head(self.project), before)
        context = out["hookSpecificOutput"]["additionalContext"]
        self.assertIn("1 local commit(s)", context)
        self.assertIn("git pull --rebase", context)
        self.assertIn("! <command>", context)  # in discussing, Claude itself can't pull

    def test_uncommitted_changes_to_incoming_files_stop_the_fast_forward(self):
        (self.project / "app.py").write_text("my edit\n", encoding="utf-8")
        self.push_upstream()
        out, _ = self.prompt()
        context = out["hookSpecificOutput"]["additionalContext"]
        self.assertIn("uncommitted local changes touch files the incoming commits change too (app.py)", context)
        self.assertIn("git stash", context)
        self.assertEqual((self.project / "app.py").read_text(encoding="utf-8"), "my edit\n")

    def test_fetch_waits_for_the_interval_unless_changes_start(self):
        self.prompt()
        self.push_upstream()
        out, _ = self.prompt("what does app.py do?")
        self.assertNotIn("systemMessage", out)  # fetched a moment ago: the new commit isn't seen yet
        out, _ = self.prompt("/collab:plan edit app.py in two stages because it is small enough")
        self.assertIn("pulled", out["systemMessage"])

    def test_skipped_when_off_disabled_detached_or_without_upstream(self):
        self.push_upstream()
        out, _ = self.prompt(stage="off")
        self.assertNotIn("systemMessage", out)
        self.set_branch_check(enabled=False)
        self.assertNotIn("systemMessage", self.prompt("/collab:agree a long enough approach to start the work")[0])
        self.set_branch_check(enabled=True)
        git("-C", str(self.project), "checkout", "-q", "--detach")
        self.assertNotIn("systemMessage", self.prompt("/collab:skip")[0])
        git("-C", str(self.project), "checkout", "-q", "-b", "local-only")
        self.assertNotIn("systemMessage", self.prompt("/collab:skip")[0])

    def test_an_unreachable_remote_is_silent(self):
        git("-C", str(self.project), "remote", "set-url", "origin", str(self.project.parent / "missing.git"))
        out, state = self.prompt()
        self.assertNotIn("systemMessage", out)
        self.assertIn("stage=discussing", out["hookSpecificOutput"]["additionalContext"])
        self.assertGreater(state.branch_fetched_at, 0)

    @unittest.skipIf(os.name == "nt", "process groups are POSIX")
    def test_a_hanging_remote_is_cut_off_with_its_children(self):
        git("-C", str(self.project), "config", "protocol.ext.allow", "always")
        git("-C", str(self.project), "remote", "set-url", "origin", "ext::sleep 30")  # a fetch that never answers
        self.set_branch_check(fetch_timeout_seconds=1)
        started = time.monotonic()
        out, _ = self.prompt()
        self.assertTrue(1 <= time.monotonic() - started < 5)  # waited for the timeout, then gave up
        self.assertNotIn("systemMessage", out)


class FailClosed(unittest.TestCase):
    def call_main(self, event_name):
        buf = io.StringIO()
        with mock.patch.object(g, "run", side_effect=RuntimeError("boom")), \
                mock.patch.object(sys, "stdin", io.StringIO("{}")), redirect_stdout(buf), \
                mock.patch("sys.stderr", io.StringIO()):
            code = g.main(["collab_gate.py", event_name])
        return code, buf.getvalue()

    def test_gate_denies_on_internal_error(self):
        code, out = self.call_main("pre-tool-use")
        self.assertEqual(code, 0)
        self.assertEqual(json.loads(out)["hookSpecificOutput"]["permissionDecision"], "deny")

    def test_other_events_fail_open(self):
        code, out = self.call_main("stop")
        self.assertEqual((code, out), (1, ""))


class NotTheDeveloper(GateTestCase):
    """UserPromptSubmit also fires for a finished background task or agent; Stop fires while one is running."""

    NOTIFICATION = "<task-notification>\n<task-id>bt9qffebp</task-id>\n<status>completed</status>\n</task-notification>"

    def test_a_task_notification_is_not_the_developers_reply(self):
        state = gated_state(stage="agreed", agreement="x", planned=True, paused=True,
                               git_grant={"action": "commit"}, branch_pending="abc123")
        for prompt in (self.NOTIFICATION, "  <agent-message from=\"a1\">report</agent-message>"):
            out = g.decide_user_prompt({"prompt": prompt}, state, self.env)
            self.assertNotIn("the developer replied", out["hookSpecificOutput"]["additionalContext"])
            self.assertIn("Plan: paused", out["hookSpecificOutput"]["additionalContext"])
        self.assertEqual((state.paused, state.git_grant), (True, {"action": "commit"}))
        with mock.patch.object(g, "check_branch") as check:
            g.run("user-prompt-submit", {"session_id": "s", "prompt": self.NOTIFICATION}, self.env)
            check.assert_not_called()
        g.decide_user_prompt({"prompt": "go on"}, state, self.env)
        self.assertEqual((state.paused, state.git_grant), (False, {}))

    def test_stop_waits_for_background_work_instead_of_asking_for_a_review(self):
        state = gated_state(stage="agreed", agreement="x", changed_files=["a.py"])
        event = {"last_assistant_message": "The reviewer agent is running.", "stop_hook_active": False}
        running = [{"id": "t1", "type": "subagent", "status": "running", "agent_type": "collab:reviewer"}]
        self.assertIsNone(g.decide_stop({**event, "background_tasks": running}, state, self.env))
        self.assertEqual(g.decide_stop({**event, "background_tasks": []}, state, self.env)["decision"], "block")



class ExplanationMode(GateTestCase):
    """/collab:mode explanation: nothing is blocked; Stop only checks that the turn's changed files are explained."""

    EXPLAIN_A = "In a.py I moved the email check into is_valid(): it returns a bool instead of raising. " * 3

    def setUp(self):
        super().setUp()
        self.state = gated_state(mode="explanation")
        self.a = str(self.project / "a.py")
        self.transcript = Path(self._tmp.name) / "transcript.jsonl"

    def edit(self, path, tool_use_id):
        return g.decide_post_tool_use({"tool_name": "Edit", "tool_input": {"file_path": path},
                                       "tool_use_id": tool_use_id}, self.state, self.env)

    def stop(self, message, active=False):
        event = {"last_assistant_message": message, "stop_hook_active": active, "transcript_path": str(self.transcript)}
        return g.decide_stop(event, self.state, self.env)

    def write_transcript(self, *blocks):
        content = [{"type": "tool_use", "id": b[1], "name": "Edit", "input": {}} if isinstance(b, tuple)
                   else {"type": "text", "text": b} for b in blocks]
        self.transcript.write_text(json.dumps({"type": "assistant", "message": {"content": content}}) + "\n")

    def test_switching_in_opens_everything_from_any_stage(self):
        for stage in ("discussing", "agreed", "off"):
            state = gated_state(stage=stage, agreement="old", paused=True, planned=True)
            out, journal = self.command(state, "collab:mode", "explanation")
            self.assertEqual((state.mode, state.stage, state.agreement, state.paused), ("explanation", "discussing", "", False))
            self.assertIn("Mode: Explanation", out["hookSpecificOutput"]["additionalContext"])
            self.assertIn("nothing is blocked", g.status_line(state))
            self.assertEqual(journal, [("mode", "explanation")])

    def test_nothing_is_blocked(self):
        self.state.branch_pending = "abc"
        for tool, tool_input in (("Write", {"file_path": self.a}), ("Edit", {"file_path": self.a}),
                                 ("Bash", {"command": "git commit -m x && git push --force origin main"}),
                                 ("Bash", {"command": "sed -i 's/a/b/' a.py && echo x > b.py && rm -rf build"}),
                                 ("TaskUpdate", {"status": "completed"})):
            self.assertIsNone(self.pre(self.state, tool, **tool_input), (tool, tool_input))

    def test_the_plugin_state_and_reviewer_notes_stay_protected(self):
        self.assertEqual(self.decision(self.pre(self.state, "Write", file_path=str(self.env.data_dir / "sessions" / "x.json"))), "deny")
        self.assertEqual(self.decision(self.pre(self.state, "Edit", file_path=str(g.notes_file(self.env)))), "deny")

    def test_gate_commands_are_not_needed(self):
        for name, args in (("agree", "offset pagination with limit and offset because small"), ("skip", ""), ("resume", ""), ("done", ""), ("commit", ""), ("push", ""), ("git", "rebase main")):
            out, journal = self.command(self.state, f"collab:{name}", args)
            self.assertEqual(out["decision"], "block", name)
            self.assertIn("explanation mode", out["reason"])
            self.assertEqual((journal, self.state.stage, self.state.git_grant), ([], "discussing", {}))
        out, _ = self.command(self.state, "collab:status")
        self.assertIn("mode=explanation", out["hookSpecificOutput"]["additionalContext"])

    def test_plan_needs_no_restatement_and_never_pauses(self):
        for args in ("", "add pagination"):
            out, journal = self.command(self.state, "collab:plan", args)
            context = out["hookSpecificOutput"]["additionalContext"]
            self.assertIn("no restatement is needed", context)
            self.assertIn("mode=explanation", context)
            self.assertEqual(journal, [("plan", args)])
            self.assertEqual((self.state.stage, self.state.planned, self.state.paused), ("discussing", False, False))
        self.assertIsNone(self.pre(self.state, "Write", file_path=self.a))
        done = {"tool_name": "TaskUpdate", "tool_input": {"status": "completed"}}
        self.assertIsNone(self.pre(self.state, "TaskUpdate", status="in_progress"))
        self.assertIsNone(g.decide_post_tool_use(done, self.state, self.env))
        self.assertFalse(self.state.paused)

    def test_the_checks_work(self):
        for name, args in (("explain", "how to cache"), ("map", ""), ("before-changes", ""), ("note", "no prod db yet"),
                           ("review", "diff"), ("review", "src/billing check the rounding"),
                           ("review-pr", "feature/x check the rounding"), ("status", "")):
            out, _ = self.command(self.state, f"collab:{name}", args)
            self.assertNotIn("decision", out, name)
            self.assertIn("mode=explanation", out["hookSpecificOutput"]["additionalContext"])

    def test_plan_is_still_gated_when_the_plugin_is_off(self):
        self.command(self.state, "collab:off")
        out, _ = self.command(self.state, "collab:plan", "")
        self.assertEqual(out["decision"], "block")

    def test_switching_out_starts_a_discussion_and_off_turns_explanations_off(self):
        self.edit(self.a, "t1")
        self.command(self.state, "collab:mode", "collaborative")
        self.assertEqual((self.state.stage, self.state.changed_files), ("discussing", []))
        self.assertEqual(self.decision(self.pre(self.state, "Write", file_path=self.a)), "deny")
        state = gated_state(mode="explanation")
        self.command(state, "collab:off")
        self.assertFalse(g.explaining(state))
        self.assertIsNone(g.decide_post_tool_use({"tool_name": "Edit", "tool_input": {"file_path": self.a}}, state, self.env))
        self.command(state, "collab:on")
        self.assertTrue(g.explaining(state))

    def test_first_change_of_a_file_asks_for_its_explanation(self):
        out = self.edit(self.a, "t1")
        self.assertNotIn("decision", out)
        self.assertIn("a.py", out["hookSpecificOutput"]["additionalContext"])
        self.assertIsNone(self.edit(self.a, "t2"))
        self.assertIsNone(self.edit(str(self.project / ".collab" / "notes.md"), "t3"))
        self.assertEqual(self.state.changed_files, [self.a])

    def test_stop_without_changes_passes(self):
        self.assertIsNone(self.stop("Here is the answer."))

    def test_stop_sends_back_once_for_an_unexplained_file_only(self):
        b = str(self.project / "b.py")
        self.edit(self.a, "edit_a")
        self.edit(b, "edit_b")
        self.write_transcript(("tool", "edit_a"), self.EXPLAIN_A, ("tool", "edit_b"))
        out = self.stop("Done: both files updated.")
        self.assertEqual(out["decision"], "block")
        self.assertIn("b.py", out["reason"])
        self.assertNotIn("a.py", out["reason"])
        self.assertNotIn("Final review", out["reason"])
        self.assertIsNone(self.stop("#### b.py\nshort", active=True))  # asked once
        self.assertEqual(self.state.changed_files, [])
        self.assertEqual(self.state.units_closed, 0)

    def test_an_explanation_in_the_last_reply_counts_and_no_review_is_asked(self):
        self.edit(self.a, "edit_a")
        self.assertIsNone(self.stop("- a.py: the email check moved into is_valid(), which returns a bool."))

    def test_each_developer_message_starts_a_fresh_set(self):
        self.edit(self.a, "edit_a")
        g.decide_user_prompt({"prompt": "<task-notification>done</task-notification>"}, self.state, self.env)
        self.assertEqual(self.state.changed_files, [self.a])  # not the developer: the turn goes on
        out = g.decide_user_prompt({"prompt": "now the tests"}, self.state, self.env)
        self.assertEqual(self.state.changed_files, [])
        self.assertIn("mode=explanation", out["hookSpecificOutput"]["additionalContext"])

    def test_no_branch_check(self):
        with mock.patch.object(g, "current_branch") as branch:
            self.assertEqual(g.check_branch({"prompt": "/collab:agree x"}, self.state, self.env), ("", ""))
            branch.assert_not_called()

    def test_explanation_is_the_default(self):
        with mock.patch.dict(os.environ, {}, clear=True):
            env = g.env_from_os({"cwd": str(self.project)})
        self.assertEqual(env.default_mode, "explanation")
        _, state = g.decide_session_start({"source": "startup"}, None, env)
        self.assertTrue(g.explaining(state))
        self.assertIsNone(g.decide_pre_tool_use({"tool_name": "Write", "tool_input": {"file_path": self.a}}, state, env))

    def test_default_mode_from_config(self):
        with mock.patch.dict(os.environ, {"CLAUDE_PLUGIN_OPTION_DEFAULT_MODE": "explanation"}):
            env = g.env_from_os({"cwd": str(self.project)})
        out, state = g.decide_session_start({"source": "startup"}, None, env)
        self.assertTrue(g.explaining(state))
        self.assertIn("Mode: Explanation", out["hookSpecificOutput"]["additionalContext"])

class AuditFixes(GateTestCase):
    def test_a_script_handed_to_another_shell_is_parsed_too(self):
        for cmd in ("sh -c 'echo x > app.py'", 'bash -lc "rm -rf build"', "eval 'git commit -m x'",
                    "/bin/bash -c 'sed -i s/a/b/ f.py'"):
            with self.subTest(cmd=cmd):
                self.assertIsNotNone(g.bash_write_reason(cmd, CONFIG))
        for cmd in ("bash -c 'pytest -q 2>&1 | tail -5'", "sh -c \"grep -rn 'a > b' src\"", "echo 'bash -c rm'"):
            with self.subTest(cmd=cmd):
                self.assertIsNone(g.bash_write_reason(cmd, CONFIG))
        self.assertEqual(g._git_calls("Bash", "bash -c 'git add -A && git commit -m x'", self.env), [("commit", ["-m", "x"])])
        self.assertIsNotNone(g.shell_content_write_reason("Bash", "sh -c 'echo x >> app.py'", self.project, self.env))

    def test_wrapper_flags_with_values_do_not_hide_the_program(self):
        for cmd in ("env -u FOO git commit -m x", "nice -n 5 git push", "sudo -u deploy git push"):
            with self.subTest(cmd=cmd):
                self.assertEqual(len(g._git_calls("Bash", cmd, self.env)), 1)
        self.assertIsNotNone(g.bash_write_reason("sudo -n rm -rf build", CONFIG))
        self.assertIsNotNone(g.bash_write_reason("env -i rm -rf build", CONFIG))

    def test_plain_push_permission_does_not_cover_every_branch_or_tags(self):
        grant = {"action": "push", "branch": ""}
        for args in (["--all", "origin"], ["--tags", "origin"], ["--prune", "origin"], ["origin", "--branches"]):
            self.assertFalse(g._grant_allows(grant, "push", args), args)
        self.assertTrue(g._grant_allows(grant, "push", ["-u", "origin", "HEAD"]))

    @unittest.skipUnless(sys.platform in ("darwin", "win32"), "file names are case-sensitive here")
    def test_project_path_in_another_case_is_still_the_project(self):
        target = str(self.project / "app.py")
        swapped = target.replace("project", "PROJECT")
        self.assertEqual(self.decision(self.pre(gated_state(), "Write", file_path=swapped)), "deny")

    def test_parallel_hooks_do_not_share_a_tmp_file(self):
        g.save_state(self.env, "s", gated_state(stage="agreed"))
        self.assertEqual([p.name for p in g.state_path(self.env, "s").parent.iterdir()], [g.state_path(self.env, "s").name])
        self.assertEqual(g.load_state(self.env, "s").stage, "agreed")


class Reports(GateTestCase):
    """A report the developer asked for (a new document file) needs no agreement; code and existing docs do."""

    def write(self, state, name, tool="Write"):
        event = {"tool_name": tool, "tool_input": {"file_path": str(self.project / name)}, "cwd": str(self.project)}
        return self.decision(g.decide_pre_tool_use(event, state, self.env)), event

    def bash(self, state, command):
        event = {"tool_name": "Bash", "tool_input": {"command": command}, "cwd": str(self.project)}
        return self.decision(g.decide_pre_tool_use(event, state, self.env))

    def test_new_report_is_writable_while_discussing_and_stays_editable(self):
        state = gated_state()
        decision, event = self.write(state, "docs/review-report.md")
        self.assertIsNone(decision)
        (self.project / "docs").mkdir()
        (self.project / "docs" / "review-report.md").write_text("# Review\n", encoding="utf-8")
        self.assertIsNone(self.write(state, "docs/review-report.md", tool="Edit")[0])  # now it exists, still ours
        state.open_unit("agreed", "x")
        self.assertIsNone(g.decide_post_tool_use(event, state, self.env))  # not a code change: no explanation asked
        self.assertEqual(state.changed_files, [])

    def test_code_existing_documents_and_instruction_files_stay_gated(self):
        (self.project / "README.md").write_text("# Project\n", encoding="utf-8")
        for name in ("app.py", "README.md", "CLAUDE.md", "skills/x/SKILL.md", ".claude/commands/go.md",
                     ".github/notes.md", "requirements.txt", "report.py", "page.html"):
            with self.subTest(name=name):
                self.assertEqual(self.write(gated_state(), name)[0], "deny")

    def test_a_document_created_in_an_open_unit_is_part_of_the_unit(self):
        state = gated_state(stage="agreed", agreement="x")
        decision, event = self.write(state, "docs/usage.md")
        self.assertIsNone(decision)
        g.decide_post_tool_use(event, state, self.env)
        self.assertEqual((state.documents, len(state.changed_files)), ([], 1))

    def test_command_output_can_be_saved_into_a_new_report(self):
        state = gated_state()
        self.assertIsNone(self.bash(state, "python3 -m pytest -q > test-report.txt 2>&1"))
        self.assertIsNone(self.bash(state, "git log --oneline >> test-report.txt"))
        (self.project / "notes.txt").write_text("old\n", encoding="utf-8")
        for cmd in ("pytest > notes.txt", "pytest > out.py", "echo x > report.md && rm app.py", "pytest > ../outside.txt"):
            with self.subTest(cmd=cmd):
                self.assertEqual(self.bash(gated_state(), cmd), "deny")

    def test_can_be_switched_off_and_is_remembered_across_hook_calls(self):
        env = g.Env(data_dir=self.env.data_dir, project_dir=self.project,
                    config={**CONFIG, "documents": {"enabled": False}})
        event = {"tool_name": "Write", "tool_input": {"file_path": str(self.project / "report.md")}}
        self.assertEqual(self.decision(g.decide_pre_tool_use(event, gated_state(), env)), "deny")
        g.run("session-start", {"session_id": "s", "source": "startup"}, self.env)
        self.assertIsNone(g.run("pre-tool-use", {"session_id": "s", **event}, self.env))
        self.assertEqual(g.load_state(self.env, "s").documents, [str(self.project / "report.md")])


class ReviewPr(GateTestCase):
    """/collab:review-pr: needs a pull request; keeps the stage; its worktree under .collab/ never shows in git."""

    def test_needs_a_pull_request(self):
        out, journal = self.command(gated_state(), "collab:review-pr", "  ")
        self.assertEqual((out["decision"], journal), ("block", []))
        self.assertIn("/collab:review-pr <PR link", out["reason"])

    def test_works_in_every_stage_and_keeps_it(self):
        for stage in ("discussing", "agreed", "off"):
            state = gated_state(stage=stage)
            with self.subTest(stage=stage):
                out, journal = self.command(state, "collab:review-pr", "feature/x into dev")
                self.assertIn("pull request", out["hookSpecificOutput"]["additionalContext"])
                self.assertEqual((state.stage, journal), (stage, [("review-pr", "feature/x into dev")]))

    def test_the_gate_lets_the_checkout_through_and_git_does_not_see_it(self):
        git = lambda *args: subprocess.run(["git", "-C", str(self.project), *args], check=True,  # noqa: E731
                                           capture_output=True, text=True, env={**os.environ, **GIT_ENV}).stdout
        git("init", "-q")
        git("commit", "-q", "--allow-empty", "-m", "start")
        event = {"session_id": "s", "command_name": "collab:review-pr", "command_args": "feature/x"}
        g.run("user-prompt-expansion", event, self.env)
        add = "git -c core.hooksPath=/dev/null worktree add --detach .collab/pr-feature-x HEAD"
        remove = "git worktree remove --force .collab/pr-feature-x"
        for command in ("git fetch --no-tags origin refs/pull/12/head && git rev-parse FETCH_HEAD", add, remove,
                        "git -C .collab/pr-12 merge-tree --write-tree abc def"):
            for state in (gated_state(), gated_state(stage="agreed", agreement="x", planned=True, paused=True)):
                self.assertIsNone(self.pre(state, "Bash", command=command), command)
        git(*add.split()[1:])
        self.assertEqual(git("status", "--porcelain"), "")
        git(*remove.split()[1:])
        self.assertFalse((self.project / ".collab" / "pr-feature-x").exists())

    def test_outside_git_claude_is_told_to_stop(self):
        event = {"session_id": "s", "command_name": "collab:review-pr", "command_args": "12"}
        out = g.run("user-prompt-expansion", event, self.env)
        self.assertIn("not a git repository", out["hookSpecificOutput"]["additionalContext"])


class ReviewDecision(GateTestCase):
    """A review ends with a report: until the developer replies nothing in the project changes, in any mode, and
    the reply that ends the turn shows every finding."""

    REPORT = ("Scope: all\n\n"
              "1. [high] [bug] src/a.py:42 — the condition is inverted.\n   Solution: swap the operands.\n"
              "**2. [medium] [docs]** `README.md:7` — the flag was renamed.\n\n"
              "Recommendations (not defects):\n"
              "3. [improvement] src/b.py:9 — the same check is written twice.\n")
    STATES = ({"mode": "explanation"}, {}, {"stage": "agreed", "agreement": "x"}, {"stage": "skipped"}, {"stage": "off"})

    def setUp(self):
        super().setUp()
        self.a = str(self.project / "src" / "a.py")

    def reviewed(self, agent="collab:reviewer", report=None, **fields):
        g.save_state(self.env, "s", gated_state(**{"mode": "explanation", **fields}))
        g.run("subagent-stop", {"session_id": "s", "agent_type": agent, "agent_id": "a1",
                                "last_assistant_message": self.REPORT if report is None else report}, self.env)
        return g.load_state(self.env, "s")

    def stop(self, state, message, **event):
        return g.decide_stop({"last_assistant_message": message, **event}, state, self.env)

    def test_the_command_holds_changes_until_the_developer_replies_in_every_mode(self):
        for name, args in (("review", "diff fix what you find"), ("review-pr", "feature/x")):
            for fields in self.STATES:
                with self.subTest(name=name, **fields):
                    state = gated_state(**fields)
                    out, _ = self.command(state, f"collab:{name}", args)
                    self.assertIn("The report comes first", out["hookSpecificOutput"]["additionalContext"])
                    self.assertIn("Review: waiting for the developer", g.status_line(state))
                    for tool, tool_input in (("Edit", {"file_path": self.a}), ("Write", {"file_path": self.a}),
                                             ("Bash", {"command": "sed -i 's/a/b/' src/a.py"}),
                                             ("Bash", {"command": "git commit -am fix"})):
                        self.assertEqual(self.decision(self.pre(state, tool, **tool_input)), "deny", (tool, tool_input))
                    g.decide_user_prompt({"prompt": "<task-notification>done</task-notification>"}, state, self.env)
                    self.assertTrue(state.review_pending)
                    out = g.decide_user_prompt({"prompt": "fix 1"}, state, self.env)
                    self.assertIn("fix only the ones they named", out["hookSpecificOutput"]["additionalContext"])
                    self.assertFalse(state.review_pending)

    def test_after_the_reply_the_explanation_mode_changes_files_again(self):
        state = self.reviewed()
        self.assertEqual(self.decision(self.pre(state, "Edit", file_path=self.a)), "deny")
        g.decide_user_prompt({"prompt": "1, 2b"}, state, self.env)
        self.assertIsNone(self.pre(state, "Edit", file_path=self.a))
        out = g.decide_user_prompt({"prompt": "now add a test"}, state, self.env)  # said once
        self.assertNotIn("replied after a review", out["hookSpecificOutput"]["additionalContext"])

    def test_a_report_holds_changes_however_the_review_was_started(self):
        for agent in g.REVIEW_AGENTS:
            self.assertTrue(self.reviewed(agent).review_pending)
        self.assertFalse(self.reviewed("collab:impact").review_pending)
        self.assertFalse(self.reviewed(report="").review_pending)
        self.env.config = {**CONFIG, "save_documents": {"enabled": False}}  # not tied to saving the report
        self.assertTrue(self.reviewed().review_pending)

    def test_the_review_itself_and_its_bookkeeping_go_on(self):
        state = self.reviewed()
        reviews = self.project / ".collab" / "reviews"
        self.assertIsNone(self.pre(state, "Edit", file_path=str(next(reviews.glob("*.md")))))
        self.assertIsNone(self.pre(state, "Write", file_path=str(self.project / "review-report.md")))
        self.assertIsNone(self.pre(state, "Write", file_path=str(Path(self._tmp.name) / "scratch.py")))
        for command in ("git diff HEAD", "python3 -m pytest -q 2>&1 | tail -5", "mkdir -p /tmp/check && cp src/a.py /tmp/check/",
                        "pytest > /tmp/check/out.log", "git worktree remove --force .collab/pr-12"):
            self.assertIsNone(self.pre(state, "Bash", command=command), command)
        for command in ("rm src/a.py", "cp /tmp/check/a.py src/a.py", "echo x > src/a.py", "echo x >> $OUT"):
            self.assertEqual(self.decision(self.pre(state, "Bash", command=command)), "deny", command)

    def test_which_commands_are_a_decision(self):
        words = "swap the operands in the condition of a.py"
        for name, args in (("skip", "fix findings 1, 3"), ("agree", words), ("plan", words), ("commit", ""), ("off", "")):
            state = gated_state(review_pending=True)
            out, _ = self.command(state, f"collab:{name}", args)
            self.assertFalse(state.review_pending, name)
            context = out["hookSpecificOutput"]["additionalContext"]
            self.assertEqual("fix only the ones they named" in context, name != "off", name)
            self.assertNotIn("Review: waiting", context)
        for name, args in (("status", ""), ("note", "accepted on purpose"), ("explain", "finding 2"), ("mode", "explanation"),
                           ("on", ""), ("done", ""), ("agree", "too short"), ("git", "status")):  # the last two are rejected
            state = gated_state(review_pending=True)
            self.command(state, f"collab:{name}", args)
            self.assertTrue(state.review_pending, name)
        state = gated_state(mode="explanation", review_pending=True)
        self.command(state, "collab:skip", "fix findings 1")  # not needed in this mode, so rejected
        self.assertTrue(state.review_pending)

    def test_the_developer_is_told_what_to_type(self):
        for fields, command in (({"mode": "explanation"}, False), ({}, True), ({"stage": "agreed"}, False)):
            hint = self.pre(gated_state(review_pending=True, **fields), "Edit", file_path=self.a)["systemMessage"]
            self.assertIn("which findings to fix", hint)
            self.assertEqual("/collab:skip" in hint, command)

    def test_findings_are_read_from_the_report(self):
        self.assertEqual(g.findings_in(self.REPORT), [
            {"number": "1", "place": "src/a.py:42"}, {"number": "2", "place": "README.md:7"},
            {"number": "3", "place": "src/b.py:9"}])
        self.assertEqual(g.findings_in("Scope: all\n\n1. Read the README first.\nNothing found."), [])
        self.assertEqual(g.findings_in("### 4. [low] [test] nothing covers the retry"), [{"number": "4", "place": ""}])

    def test_the_turn_does_not_end_with_findings_the_developer_has_not_seen(self):
        for fields in self.STATES:
            with self.subTest(**fields):
                state = self.reviewed(**{"mode": "collaborative", **fields})
                out = self.stop(state, "The review is done: 1. src/a.py:42 is inverted. What should I fix?")
                self.assertEqual(out["decision"], "block")
                self.assertIn("2 (README.md:7), 3 (src/b.py:9)", out["reason"])
                self.assertNotIn("src/a.py:42", out["reason"])
                self.assertIsNone(self.stop(state, "Here they are.", stop_hook_active=True))  # asked once
                self.assertTrue(state.review_pending)

    def test_a_shown_report_ends_the_turn(self):
        table = "| 1 | high | `a.py`, line 42 |\n| 2 | medium | README.md |\n| 3 | improvement | b.py |\n\nPick the numbers."
        for message in (self.REPORT, table):
            self.assertIsNone(self.stop(self.reviewed(stage="agreed", mode="collaborative", changed_files=["x.py"]), message))
        transcript = Path(self._tmp.name) / "transcript.jsonl"
        transcript.write_text(json.dumps({"type": "assistant", "message": {"content": [
            {"type": "text", "text": self.REPORT}, {"type": "tool_use", "id": "t1", "name": "Edit", "input": {}}]}}) + "\n")
        self.assertIsNone(self.stop(self.reviewed(), "Which ones do I fix?", transcript_path=str(transcript)))


class SavedDocuments(GateTestCase):
    """The hook keeps what the commands produce in .collab/, word for word."""

    LONG = "Option 1: a TTL cache in the process. Option 2: Redis. I would take the first one. " * 8

    def saved(self, folder):
        return sorted((self.project / ".collab" / folder).glob("*.md"))

    def agent_stop(self, agent_type, report, agent_id="af7d716053f24065b"):
        return g.run("subagent-stop", {"session_id": "s", "agent_type": agent_type, "agent_id": agent_id,
                                       "last_assistant_message": report}, self.env)

    def typed(self, name, args=""):
        return g.run("user-prompt-expansion", {"session_id": "s", "command_name": f"collab:{name}",
                                               "command_args": args}, self.env)

    def stop(self, message, **event):
        return g.run("stop", {"session_id": "s", "last_assistant_message": message, **event}, self.env)

    def test_review_reports_are_saved_word_for_word(self):
        subprocess.run(["git", "init", "-q", str(self.project)], check=True)
        report = "Scope: diff: uncommitted\n\n1. [high] [bug] a.py:4 — `x > y` is inverted."
        out = self.agent_stop("collab:reviewer", report)
        path, = self.saved("reviews")
        text = path.read_text(encoding="utf-8")
        self.assertIn("## Status of the findings", text)
        self.assertTrue(text.endswith(f"## Report\n\n{report}\n"))
        self.assertIn(f".collab/reviews/{path.name}", out["systemMessage"])
        self.assertIn("/.collab/", (self.project / ".git" / "info" / "exclude").read_text(encoding="utf-8").splitlines())
        self.agent_stop("collab:pr-reviewer", "PR: 12", agent_id="b2")
        names = {p.name[18:]: p for p in self.saved("reviews")}  # without the time: the two may differ by a second
        self.assertEqual(set(names), {"pr-review-b2.md", "review-af7d716053.md"})
        pr = names["pr-review-b2.md"].read_text(encoding="utf-8")
        self.assertTrue(pr.startswith("# /collab:review-pr\n"))
        self.assertIn("\n- Code: ", text)
        self.assertNotIn("\n- Code: ", pr)  # the branch checked out here is not the PR's

    def test_a_second_stop_of_the_same_agent_adds_to_its_report(self):
        self.agent_stop("collab:reviewer", "1. first")
        path, = self.saved("reviews")
        path.write_text(path.read_text(encoding="utf-8").replace("## Report", "1: fixed: a.py\n\n## Report"), encoding="utf-8")
        self.agent_stop("collab:reviewer", "2. second")
        self.assertEqual(self.saved("reviews"), [path])
        text = path.read_text(encoding="utf-8")
        for part in ("1: fixed: a.py", "1. first", "## Report, continued\n\n2. second"):
            self.assertIn(part, text)

    def test_other_agents_and_empty_reports_are_not_saved(self):
        self.agent_stop("collab:impact", "found 3")
        self.agent_stop("collab:reviewer", "")
        self.assertFalse((self.project / ".collab").exists())

    def test_answers_to_explain_and_plan_are_saved_once(self):
        for name, args, folder in (("explain", "how to cache", "options"), ("before-changes", "", "plans"),
                                   ("plan", "offset pagination with limit and offset, the table is small", "plans")):
            with self.subTest(name=name):
                count = len(self.saved(folder))
                self.typed(name, args)
                out = self.stop(self.LONG)
                self.stop(self.LONG)  # the next turn is an ordinary one
                self.assertEqual(len(self.saved(folder)), count + 1)
                path = next(p for p in self.saved(folder) if p.stem.endswith(name))
                self.assertIn(path.name, out["systemMessage"])
                text = path.read_text(encoding="utf-8")
                self.assertIn(self.LONG.strip(), text)
                self.assertEqual(f"- Request: {args}\n" in text, bool(args))

    def test_waits_for_agents_and_for_the_answer_to_a_question_back(self):
        self.typed("before-changes")
        self.stop(self.LONG, background_tasks=[{"id": "a", "type": "subagent", "status": "running"}])
        self.assertEqual(self.saved("plans"), [])
        self.stop("Which plan do you mean?")
        self.stop(self.LONG)
        self.assertEqual(len(self.saved("plans")), 1)
        self.typed("explain", "x")
        for message in ("Explain what?", "Never mind then.", self.LONG):  # the third turn is about something else
            self.stop(message)
        self.assertEqual(self.saved("options"), [])

    def test_another_command_drops_the_wait(self):
        self.typed("explain", "how to cache")
        self.typed("agree", "a TTL cache in the process because there is one worker")
        self.stop(self.LONG)
        self.assertEqual(self.saved("options"), [])

    def test_the_final_review_is_saved_with_the_agreement_and_what_was_added(self):
        agreement = "a TTL cache in the process because there is one worker"
        self.typed("agree", agreement)
        state = g.load_state(self.env, "s")
        state.changed_files = [str(self.project / "cache.py")]
        g.save_state(self.env, "s", state)
        out = self.stop("## Final review\nThe cache is in.")  # no Verification, cache.py not explained
        self.assertEqual(out["decision"], "block")
        out = self.stop("### Verification\nTests were not run.", stop_hook_active=True)
        self.assertIn("unit of work closed", out["systemMessage"])
        path, = self.saved("done")
        text = path.read_text(encoding="utf-8")
        for part in (f"- Agreement: {agreement}", "The cache is in.", "Tests were not run."):
            self.assertIn(part, text)
        self.assertEqual(g.load_state(self.env, "s").review_file, "")

    def test_ordinary_turns_save_nothing(self):
        g.save_state(self.env, "s", gated_state(mode="explanation"))
        self.stop(self.LONG)
        self.stop("## Final review\n" + self.LONG)
        self.assertFalse((self.project / ".collab").exists())

    def test_can_be_switched_off_and_does_not_follow_a_symlink(self):
        elsewhere = Path(self._tmp.name) / "elsewhere"
        elsewhere.mkdir()
        (self.project / ".collab").symlink_to(elsewhere)
        self.assertIsNone(self.agent_stop("collab:reviewer", "1. x"))
        self.assertEqual(list(elsewhere.iterdir()), [])
        (self.project / ".collab").unlink()
        self.env.config = {**CONFIG, "save_documents": {"enabled": False}}
        self.assertIsNone(self.agent_stop("collab:reviewer", "1. x"))
        self.assertFalse((self.project / ".collab").exists())

    def test_a_failed_save_does_not_keep_the_unit_open(self):
        (self.project / ".collab").write_text("a file, not a folder", encoding="utf-8")
        g.save_state(self.env, "s", gated_state(stage="agreed", agreement="x"))
        out = self.stop("## Final review\n### Verification\nTests were not run.")
        self.assertIn("could not save", out["systemMessage"])
        self.assertEqual(g.load_state(self.env, "s").stage, "discussing")

    def test_a_new_session_is_pointed_to_what_was_saved(self):
        start = lambda: g.decide_session_start({"source": "startup"}, None, self.env)[0]["hookSpecificOutput"]["additionalContext"]  # noqa: E731
        self.assertNotIn("Saved from earlier work", start())
        self.agent_stop("collab:reviewer", "1. x")
        self.assertIn(f"reviews/ (1, latest {self.saved('reviews')[0].name})", start())


class TaskTools(GateTestCase):
    VAR = "CLAUDE_CODE_ENABLE_TODO_TOOLS"

    def settings(self):
        return json.loads((self.project / ".claude" / "settings.local.json").read_text(encoding="utf-8"))

    def test_writes_the_variable_once_and_keeps_other_settings(self):
        path = self.project / ".claude" / "settings.local.json"
        path.parent.mkdir()
        path.write_text('{"permissions": {"allow": ["Bash(ls:*)"]}, "env": {"DEBUG": "1"}}', encoding="utf-8")
        self.assertTrue(g.enable_task_tools(self.env, {}))
        self.assertEqual(self.settings(), {"permissions": {"allow": ["Bash(ls:*)"]},
                                           "env": {"DEBUG": "1", self.VAR: "1"}})
        self.assertFalse(g.enable_task_tools(self.env, {}))  # already there: no second notice

    def test_creates_the_file_and_keeps_it_out_of_git(self):
        subprocess.run(["git", "init", "-q", str(self.project)], check=True)
        self.assertTrue(g.enable_task_tools(self.env, {}))
        self.assertEqual(self.settings(), {"env": {self.VAR: "1"}})
        self.assertIn("/.claude/settings.local.json",
                      (self.project / ".git" / "info" / "exclude").read_text(encoding="utf-8").splitlines())

    def test_leaves_the_developers_own_choice_alone(self):
        self.assertFalse(g.enable_task_tools(self.env, {self.VAR: "1"}))  # already on in the environment
        self.assertFalse((self.project / ".claude").exists())
        path = self.project / ".claude" / "settings.local.json"
        path.parent.mkdir()
        for text in ('{"env": {"%s": "0"}}' % self.VAR, "{not json", "[]", '{"env": "x"}'):
            path.write_text(text, encoding="utf-8")
            self.assertFalse(g.enable_task_tools(self.env, {}), text)
            self.assertEqual(path.read_text(encoding="utf-8"), text)

    def test_can_be_switched_off_in_the_config(self):
        env = g.Env(data_dir=self.env.data_dir, project_dir=self.project,
                    config={**CONFIG, "task_tools": {"auto_enable": False}})
        self.assertFalse(g.enable_task_tools(env, {}))
        self.assertFalse((self.project / ".claude").exists())

    def test_session_start_tells_the_developer_only_when_it_wrote(self):
        with mock.patch.dict(os.environ):
            os.environ.pop(self.VAR, None)
            first = g.run("session-start", {"session_id": "s", "source": "startup"}, self.env)
            second = g.run("session-start", {"session_id": "s", "source": "clear"}, self.env)
        self.assertIn(self.VAR, first["systemMessage"])
        self.assertIn("TaskCreate", first["hookSpecificOutput"]["additionalContext"])
        self.assertNotIn("systemMessage", second)

    def test_plan_command_covers_a_session_without_task_tools(self):
        out, _ = self.command(gated_state(), "collab:plan", "split the settings into a dataclass and pass it explicitly")
        self.assertIn("no task tools", out["hookSpecificOutput"]["additionalContext"])


if __name__ == "__main__":
    unittest.main()
