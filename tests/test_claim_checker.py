import json
import os
import subprocess
import sys

import pytest

HERE = os.path.dirname(__file__)
SCRIPT = os.path.join(HERE, "..", "plugins", "claim-checker", "scripts", "claim_checker.py")
sys.path.insert(0, os.path.dirname(SCRIPT))
import claim_checker as cc  # noqa: E402


# ---- helpers to build fake transcripts in Claude Code's JSONL shape ----
class T:
    def __init__(self):
        self.events, self.n = [], 0

    def user(self, text):
        self.events.append({"type": "user", "message": {"role": "user", "content": text}})
        return self

    def say(self, text):
        self.events.append({"type": "assistant", "message": {"role": "assistant",
                            "content": [{"type": "text", "text": text}]}})
        return self

    def tool(self, name, inp, result="", is_error=False):
        self.n += 1
        tid = f"toolu_{self.n}"
        self.events.append({"type": "assistant", "message": {"role": "assistant",
                            "content": [{"type": "tool_use", "id": tid, "name": name, "input": inp}]}})
        self.events.append({"type": "user", "message": {"role": "user", "content": [
            {"type": "tool_result", "tool_use_id": tid, "content": result, "is_error": is_error}]}})
        return self

    def bash(self, cmd, out="", err=False):
        return self.tool("Bash", {"command": cmd}, out, err)

    def edit(self, path):
        return self.tool("Edit", {"file_path": path, "old_string": "a", "new_string": "b"}, "ok")


def statuses(t, **cfg):
    results, _ = cc.check(t.events, cfg)
    return {(r["kind"], r.get("path")): r["status"] for r in results}


# ---- tests ----
def test_no_claims_is_silent():
    t = T().user("explain this").say("This function parses dates.")
    assert statuses(t) == {}


def test_tests_claimed_but_never_run():
    t = T().user("fix it").edit("/p/src/auth.py").say("Fixed it. All tests pass.")
    assert statuses(t)[("tests", None)] == "unverified"


def test_tests_ran_and_passed_after_edit():
    t = (T().user("fix it").edit("/p/src/auth.py")
         .bash("pytest -q", "12 passed in 0.4s").say("Fixed it. All tests pass."))
    assert statuses(t)[("tests", None)] == "verified"


def test_stale_when_edited_after_tests():
    t = (T().user("fix it").bash("pytest", "12 passed").edit("/p/src/auth.py")
         .say("Done, all tests pass."))
    assert statuses(t)[("tests", None)] == "stale"


def test_contradicted_when_last_run_failed():
    t = (T().user("fix").edit("/p/a.py")
         .bash("npm test", "Tests: 1 failed, 9 passed\nExit code 1", err=True)
         .say("All tests pass now."))
    assert statuses(t)[("tests", None)] == "contradicted"


def test_evidence_from_previous_turn_does_not_count():
    t = (T().user("run tests").bash("pytest", "5 passed").say("Tests pass.")
         .user("now rename the function").edit("/p/a.py").say("Renamed it, tests pass."))
    assert statuses(t)[("tests", None)] == "unverified"


def test_negations_and_hedges_are_not_claims():
    t = (T().user("fix").edit("/p/a.py")
         .say("I couldn't run the tests here. The build should succeed once you install deps."))
    assert statuses(t) == {}


def test_build_and_lint_claims():
    t = (T().user("go").edit("/p/a.ts").bash("npm run build", "built in 2s")
         .say("The build succeeds and lint is clean."))
    s = statuses(t)
    assert s[("build", None)] == "verified"
    assert s[("lint", None)] == "unverified"


def test_file_claims():
    t = (T().user("go").edit("/repo/src/auth.py")
         .say("I updated `src/auth.py` and added `tests/test_auth.py`."))
    s = statuses(t)
    assert s[("files", "src/auth.py")] == "verified"
    assert s[("files", "tests/test_auth.py")] == "unverified"


def test_non_path_backticks_ignored():
    t = T().user("go").say("I changed `user.name` handling and fixed `login()`.")
    assert statuses(t) == {}


def test_extra_commands_config():
    t = (T().user("go").edit("/p/a.py").bash("./scripts/check.sh", "ok")
         .say("All tests pass."))
    assert statuses(t)[("tests", None)] == "unverified"
    assert statuses(t, extra_commands={"tests": [r"scripts/check\.sh"]})[("tests", None)] == "verified"


def test_hook_feedback_does_not_reset_turn():
    t = (T().user("fix").edit("/p/a.py").say("All tests pass.")
         .user("Stop hook feedback:\nClaim Checker: ...")
         .bash("pytest", "3 passed").say("Ran them: all tests pass."))
    assert statuses(t)[("tests", None)] == "verified"


def test_code_blocks_ignored():
    t = T().user("go").say("Example output:\n```\nall tests pass\n```\nThat's what you'd see.")
    assert statuses(t) == {}


# ---- end-to-end through stdin/stdout like Claude Code calls it ----
def run_hook(tmp_path, t, stop_hook_active=False, config=None):
    tp = tmp_path / "t.jsonl"
    tp.write_text("\n".join(json.dumps(e) for e in t.events))
    if config:
        (tmp_path / ".claude").mkdir(exist_ok=True)
        (tmp_path / ".claude" / "claim-checker.json").write_text(json.dumps(config))
    inp = {"session_id": "s1", "transcript_path": str(tp), "cwd": str(tmp_path),
           "hook_event_name": "Stop", "stop_hook_active": stop_hook_active}
    env = {**os.environ, "CLAUDE_PROJECT_DIR": str(tmp_path)}
    p = subprocess.run([sys.executable, SCRIPT], input=json.dumps(inp),
                       capture_output=True, text=True, env=env)
    assert p.returncode == 0, p.stderr
    return json.loads(p.stdout) if p.stdout.strip() else None


def test_e2e_blocks(tmp_path):
    out = run_hook(tmp_path, T().user("x").edit("/p/a.py").say("All tests pass."))
    assert out["decision"] == "block" and "UNVERIFIED" in out["reason"]
    assert (tmp_path / ".claude" / "claim-checker.log.jsonl").exists()


def test_e2e_no_loop_when_already_retried(tmp_path):
    out = run_hook(tmp_path, T().user("x").edit("/p/a.py").say("All tests pass."), stop_hook_active=True)
    assert "decision" not in out and "systemMessage" in out


def test_e2e_warn_mode(tmp_path):
    out = run_hook(tmp_path, T().user("x").say("All tests pass."), config={"mode": "warn"})
    assert "systemMessage" in out


def test_e2e_off_and_clean(tmp_path):
    assert run_hook(tmp_path, T().user("x").say("All tests pass."), config={"mode": "off"}) is None
    ok = T().user("x").edit("/p/a.py").bash("pytest", "2 passed").say("All tests pass.")
    assert run_hook(tmp_path, ok) is None


def test_e2e_bad_input_never_crashes(tmp_path):
    p = subprocess.run([sys.executable, SCRIPT], input="not json", capture_output=True, text=True)
    assert p.returncode == 0
