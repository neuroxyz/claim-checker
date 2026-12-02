# Claim Checker

Claim Checker stops Claude Code from finishing with claims it never checked.

When Claude ends a turn with something like *"Fixed the login bug, all tests pass ✅"*, a Stop hook reads the session transcript and compares each claim with what actually ran during that turn. If the evidence is missing, out of date or shows a failure, Claude is sent back to run the command or correct its summary.

## What it checks

| Claim in Claude's final message | Evidence it looks for |
|---|---|
| "all tests pass", "12 tests passed" | A test command (pytest, jest, vitest, go test, cargo test, …) that ran **after the last file edit** and shows no failures |
| "the build succeeds", "compiles cleanly" | A build command (npm run build, tsc, cargo build, make, …) that passed after the last edit |
| "lint is clean", "no type errors" | A lint or type-check command (eslint, ruff, mypy, tsc --noEmit, clippy, …) that passed after the last edit |
| "I updated `src/auth.py`" | An Edit/Write on that file (or a shell command touching it) in this turn |

Each claim gets one of four verdicts:

- **verified**: evidence found, after the last edit
- **stale**: the command passed, but code was edited afterwards
- **unverified**: no matching command or edit in this turn
- **contradicted**: the last run shows failures

Sentences with negations or hedges ("I couldn't run the tests", "the build should succeed") are not treated as claims. Code blocks are ignored.

## How it behaves

- Any non-verified claim **blocks the stop** and tells Claude exactly what's missing. Claude then runs the tests or corrects its message.
- It blocks **at most once per stop**: if Claude stops again after being sent back, you get a warning instead, so it can't loop.
- Each check is appended to `.claude/claim-checker.log.jsonl` in your project. Run `/claim-checker:claims` to see recent results and a trust score.
- It never breaks your session: on any internal error it exits quietly.

## Install

```
/plugin marketplace add neuroxyz/claim-checker
/plugin install claim-checker@claim-checker-marketplace
```

Requires `python3` (3.8+) on your PATH. Standard library only.

## Configure (optional)

Create `.claude/claim-checker.json` in your project:

```json
{
  "mode": "block",
  "checks": ["tests", "build", "lint", "files"],
  "log": true,
  "extra_commands": {
    "tests": ["scripts/run-tests\\.sh"],
    "build": [],
    "lint": []
  }
}
```

- `mode`: `"block"` (default) sends Claude back; `"warn"` only shows you a message; `"off"` disables it for this project.
- `extra_commands`: regular expressions for your own test, build or lint commands.
- Add `.claude/claim-checker.log.jsonl` to `.gitignore` if you don't want to commit the log.

## Data and privacy

Everything stays on your machine. Claim Checker reads the local session transcript that Claude Code gives the hook, and sends nothing over the network. The only thing it writes is `.claude/claim-checker.log.jsonl` in your project, which holds the claim text from Claude's final messages, the verdict and the matching command. It contains no file contents, but command lines may include whatever you typed in them, so keep the log out of git.

## Known limits

- Vague claims ("it should work now") aren't checked.
- Pass/fail is judged from the command's exit status and common failure markers; unusual test runners may need `extra_commands`.
- Only the current turn counts as evidence, so tests run in an earlier turn don't verify a new claim.

## License

MIT
