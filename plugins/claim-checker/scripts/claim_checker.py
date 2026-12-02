#!/usr/bin/env python3
"""Claim Checker: a Claude Code Stop hook that verifies the agent's final claims.

When Claude finishes a turn, this script reads the session transcript, pulls
claims out of Claude's final message ("all tests pass", "build succeeds",
"lint is clean", "I updated `src/auth.py`"), and looks for evidence in the
tool calls of the same turn. Unverified, stale or contradicted claims block
the stop so Claude goes back and checks (or corrects its summary).

Standard library only. Python 3.8+.
"""
from __future__ import annotations

import json
import os
import re
import sys
from datetime import datetime, timezone

# --------------------------------------------------------------------------
# Default configuration (override in <project>/.claude/claim-checker.json)
# --------------------------------------------------------------------------
DEFAULT_CONFIG = {
    "mode": "block",          # "block" | "warn" | "off"
    "checks": ["tests", "build", "lint", "files"],
    "log": True,              # append results to .claude/claim-checker.log.jsonl
    "extra_commands": {"tests": [], "build": [], "lint": []},
}

COMMAND_PATTERNS = {
    "tests": [
        r"\bpytest\b", r"python3? -m (pytest|unittest)", r"\bunittest\b",
        r"\b(jest|vitest|mocha|ava|jasmine|karma|playwright test|cypress run)\b",
        r"\b(npm|pnpm|yarn|bun)( run)? test\b", r"\bgo test\b", r"\bcargo (test|nextest)\b",
        r"\bmvn( \S+)* (test|verify)\b", r"\bgradlew? (test|check)\b", r"\b(rspec|phpunit|pest)\b",
        r"\bdotnet test\b", r"\bmake (test|check)\b", r"\b(tox|nox)\b", r"\bdeno test\b",
        r"\bmix test\b", r"\bswift test\b", r"\bctest\b", r"\brails test\b",
    ],
    "build": [
        r"\b(npm|pnpm|yarn|bun) run build\b", r"\b(pnpm|yarn|bun) build\b", r"\btsc\b",
        r"\bcargo build\b", r"\bgo build\b", r"\bmake\b", r"\bmvn( \S+)* (compile|package|install)\b",
        r"\bgradlew? (build|assemble)\b", r"\b(vite|next|nuxt|astro) build\b", r"\bwebpack\b",
        r"\bdotnet build\b", r"\bswift build\b", r"python3? -m build\b", r"\bcmake --build\b",
    ],
    "lint": [
        r"\b(eslint|ruff|flake8|pylint|mypy|pyright|black --check|prettier --check|biome)\b",
        r"\btsc\b.*--noEmit", r"\b(npm|pnpm|yarn|bun)( run)? (lint|typecheck|type-check)\b",
        r"\bgolangci-lint\b", r"\bgo vet\b", r"\bcargo clippy\b", r"\brubocop\b", r"\bshellcheck\b",
    ],
}

CLAIM_PATTERNS = {
    "tests": [
        r"\b(all |the )?(unit |integration |e2e |new )?tests?( suite)?\b[^.\n]{0,40}?\b(pass(es|ed|ing)?|green|succeed(s|ed)?)\b",
        r"\b\d+ (tests? )?passed\b",
        r"\btest suite is green\b",
    ],
    "build": [
        r"\bbuilds?\b[^.\n]{0,30}?\b(succeed(s|ed)?|pass(es|ed)?|successful(ly)?|clean(ly)?|green|complete[sd]?)\b",
        r"\bcompiles?\b[^.\n]{0,20}?\b(clean(ly)?|successfully|fine|without (any )?errors)\b",
    ],
    "lint": [
        r"\b(lint(er|ing)?|type ?-?check(s|ing|er)?|mypy|eslint|ruff|clippy|pyright)\b[^.\n]{0,40}?\b(pass(es|ed)?|clean|succeed(s|ed)?|green|happy)\b",
        r"\bno (lint|linting|type|typing|eslint|mypy|ruff|clippy) (errors|issues|warnings|problems)\b",
    ],
}

# Sentences containing these are hedges or negations, not claims.
NOT_A_CLAIM = re.compile(
    r"\b(not|never|no longer|couldn'?t|can'?t|cannot|unable|didn'?t|haven'?t|hasn'?t|won'?t|"
    r"wasn'?t|isn'?t|aren'?t|don'?t|doesn'?t|should|might|may|probably|likely|expect(ed)?|"
    r"hopefully|once|if|when you|please|you can|try|verify that|to confirm)\b",
    re.I,
)

FILE_HEDGE = re.compile(
    r"\b(should|could|would|might|may|you can|please|consider|didn'?t|haven'?t|hasn'?t|"
    r"not (yet )?(been )?(updated|modified|edited|changed|created|added|touched))\b",
    re.I,
)
FILE_VERBS = re.compile(
    r"\b(updated|modified|edited|changed|created|added|wrote|rewrote|refactored|fixed|renamed|moved)\b",
    re.I,
)
CODE_EXTS = (
    "py js ts tsx jsx mjs cjs json yml yaml toml md mdx txt go rs java kt kts rb php cs cpp cc c h hpp "
    "swift sh bash zsh sql html css scss sass less vue svelte env cfg ini xml gradle lock dart ex exs "
    "scala lua r ipynb proto tf hcl dockerfile"
).split()
PATH_TOKEN = re.compile(r"`([^`\s()]+)`")

EDIT_TOOLS = {"Edit", "Write", "MultiEdit", "NotebookEdit"}

FAILURE_MARKERS = re.compile(
    r"\b[1-9]\d*\s+(failed|failing|failures?|errors?)\b|\bFAILED\b|^FAIL\b|"
    r"Traceback \(most recent call last\)|\bExit code [1-9]\d*|npm ERR!|error\[E\d+\]|"
    r"\berror TS\d+|BUILD FAILED|\bTests? failed\b|✖ \d+ problems?",
    re.M,
)

HOOK_FEEDBACK = re.compile(r"Stop hook feedback|Claim Checker:", re.I)


# --------------------------------------------------------------------------
# Transcript parsing
# --------------------------------------------------------------------------
def _content_blocks(event):
    msg = event.get("message") or {}
    content = msg.get("content")
    if isinstance(content, str):
        return [{"type": "text", "text": content}]
    if isinstance(content, list):
        return [b for b in content if isinstance(b, dict)]
    return []


def _block_text(block):
    c = block.get("content", block.get("text", ""))
    if isinstance(c, str):
        return c
    if isinstance(c, list):
        return "\n".join(x.get("text", "") for x in c if isinstance(x, dict))
    return ""


def _is_user_prompt(event):
    """A real prompt from the person (not a tool result, meta note or hook feedback)."""
    if event.get("type") != "user" or event.get("isMeta"):
        return False
    blocks = _content_blocks(event)
    if not blocks or any(b.get("type") == "tool_result" for b in blocks):
        return False
    text = " ".join(_block_text(b) for b in blocks if b.get("type") == "text")
    return bool(text.strip()) and not HOOK_FEEDBACK.search(text)


def load_events(path):
    events = []
    with open(path, encoding="utf-8") as fh:
        for line in fh:
            line = line.strip()
            if not line:
                continue
            try:
                events.append(json.loads(line))
            except json.JSONDecodeError:
                continue
    return events


def current_turn(events):
    """Events after the person's most recent prompt."""
    start = 0
    for i, e in enumerate(events):
        if _is_user_prompt(e):
            start = i + 1
    return events[start:]


def summarize_turn(turn):
    """Return (final_text, actions) where actions is an ordered list of tool calls with results."""
    actions, by_id = [], {}
    text_segments = []  # (order, text)
    order = 0
    for e in turn:
        for b in _content_blocks(e):
            order += 1
            t = b.get("type")
            if t == "tool_use":
                inp = b.get("input") or {}
                a = {
                    "order": order,
                    "name": b.get("name", ""),
                    "command": inp.get("command", "") if isinstance(inp, dict) else "",
                    "path": (inp.get("file_path") or inp.get("notebook_path") or "") if isinstance(inp, dict) else "",
                    "background": bool(isinstance(inp, dict) and inp.get("run_in_background")),
                    "result": None,
                    "is_error": False,
                }
                actions.append(a)
                if b.get("id"):
                    by_id[b["id"]] = a
            elif t == "tool_result":
                a = by_id.get(b.get("tool_use_id"))
                if a is not None:
                    a["result"] = _block_text(b)
                    a["is_error"] = bool(b.get("is_error"))
            elif t == "text" and e.get("type") == "assistant":
                text_segments.append((order, b.get("text", "")))

    last_tool = max((a["order"] for a in actions), default=0)
    final = [txt for o, txt in text_segments if o > last_tool]
    if not final and text_segments:
        final = [text_segments[-1][1]]
    return "\n".join(final).strip(), actions


# --------------------------------------------------------------------------
# Claim extraction and verification
# --------------------------------------------------------------------------
def split_sentences(text):
    text = re.sub(r"```.*?```", " ", text, flags=re.S)  # ignore code blocks
    parts = re.split(r"(?<=[.!?])\s+|\n+", text)
    return [p.strip(" -*\t") for p in parts if p.strip(" -*\t")]


def extract_claims(text, checks):
    claims = []
    for sentence in split_sentences(text):
        if not NOT_A_CLAIM.search(sentence):
            for kind, patterns in CLAIM_PATTERNS.items():
                if kind in checks and any(re.search(p, sentence, re.I) for p in patterns):
                    claims.append({"kind": kind, "text": sentence})
        # File claims use a looser filter: "updated `a.py` so it no longer crashes" is still a claim.
        if "files" in checks and FILE_VERBS.search(sentence) and not FILE_HEDGE.search(sentence):
            for tok in PATH_TOKEN.findall(sentence):
                if _looks_like_path(tok):
                    claims.append({"kind": "files", "text": sentence, "path": tok})
    # de-duplicate (kind, path)
    seen, unique = set(), []
    for c in claims:
        key = (c["kind"], c.get("path"))
        if key not in seen:
            seen.add(key)
            unique.append(c)
    return unique


def _looks_like_path(tok):
    tok = tok.strip().rstrip(",.:;")
    if tok.startswith(("http://", "https://")) or len(tok) > 200:
        return False
    if "/" in tok and not tok.startswith("-"):
        return True
    base = tok.rsplit("/", 1)[-1]
    if base.lower() in ("dockerfile", "makefile"):
        return True
    return "." in base and base.rsplit(".", 1)[-1].lower() in CODE_EXTS


def _matches_kind(command, kind, config):
    pats = COMMAND_PATTERNS.get(kind, []) + list(config.get("extra_commands", {}).get(kind, []))
    return any(re.search(p, command) for p in pats)


def _run_failed(action):
    return action["is_error"] or bool(FAILURE_MARKERS.search(action["result"] or ""))


def verify(claims, actions, config):
    last_edit = max((a["order"] for a in actions if a["name"] in EDIT_TOOLS), default=0)
    results = []
    for c in claims:
        r = dict(c)
        if c["kind"] in ("tests", "build", "lint"):
            runs = [
                a for a in actions
                if a["name"] == "Bash" and not a["background"] and a["result"] is not None
                and _matches_kind(a["command"], c["kind"], config)
            ]
            label = {"tests": "test", "build": "build", "lint": "lint/type-check"}[c["kind"]]
            if not runs:
                r["status"], r["detail"] = "unverified", f"No {label} command was run in this turn."
            else:
                last = runs[-1]
                if _run_failed(last):
                    r["status"] = "contradicted"
                    r["detail"] = f"The last {label} run (`{last['command'][:80]}`) shows failures."
                elif last["order"] < last_edit:
                    r["status"] = "stale"
                    r["detail"] = f"The {label} run (`{last['command'][:80]}`) happened before your last file edit."
                else:
                    r["status"], r["detail"] = "verified", f"`{last['command'][:80]}` passed after the last edit."
        elif c["kind"] == "files":
            p = c["path"].strip().rstrip(",.:;").lstrip("./")
            hit = any(
                (a["name"] in EDIT_TOOLS and a["path"] and (a["path"] == p or a["path"].endswith("/" + p) or a["path"].endswith(p)))
                or (a["name"] == "Bash" and p in a["command"])
                for a in actions
            )
            r["status"] = "verified" if hit else "unverified"
            r["detail"] = "Edit found in this turn." if hit else f"No edit to `{p}` was made in this turn."
        results.append(r)
    return results


def check(events, config=None):
    """Pure entry point used by tests: returns (results, final_text)."""
    cfg = merge_config(config or {})
    final_text, actions = summarize_turn(current_turn(events))
    if not final_text:
        return [], ""
    claims = extract_claims(final_text, cfg["checks"])
    return verify(claims, actions, cfg), final_text


# --------------------------------------------------------------------------
# Hook I/O
# --------------------------------------------------------------------------
def merge_config(override):
    cfg = json.loads(json.dumps(DEFAULT_CONFIG))
    for k, v in (override or {}).items():
        if k == "extra_commands" and isinstance(v, dict):
            for kind, pats in v.items():
                cfg["extra_commands"].setdefault(kind, []).extend(pats or [])
        else:
            cfg[k] = v
    return cfg


def load_project_config(project_dir):
    path = os.path.join(project_dir, ".claude", "claim-checker.json")
    try:
        with open(path, encoding="utf-8") as fh:
            return json.load(fh)
    except (OSError, json.JSONDecodeError):
        return {}


ICONS = {"verified": "OK", "stale": "STALE", "unverified": "UNVERIFIED", "contradicted": "CONTRADICTED"}


def build_reason(problems):
    lines = ["Claim Checker: some claims in your final message are not backed by this turn's tool results."]
    for p in problems:
        lines.append(f"- [{ICONS[p['status']]}] \"{p['text'][:120]}\": {p['detail']}")
    lines.append(
        "Run the relevant commands now and report the real results, or correct your summary "
        "so it only states what you actually verified."
    )
    return "\n".join(lines)


def write_log(project_dir, session_id, results):
    try:
        log_dir = os.path.join(project_dir, ".claude")
        os.makedirs(log_dir, exist_ok=True)
        entry = {
            "time": datetime.now(timezone.utc).isoformat(timespec="seconds"),
            "session_id": session_id,
            "results": [{k: r.get(k) for k in ("kind", "status", "text", "detail", "path")} for r in results],
        }
        with open(os.path.join(log_dir, "claim-checker.log.jsonl"), "a", encoding="utf-8") as fh:
            fh.write(json.dumps(entry) + "\n")
    except OSError:
        pass


def main():
    try:
        hook_input = json.load(sys.stdin)
    except json.JSONDecodeError:
        return 0
    project_dir = os.environ.get("CLAUDE_PROJECT_DIR") or hook_input.get("cwd") or os.getcwd()
    cfg = merge_config(load_project_config(project_dir))
    if cfg.get("mode") == "off":
        return 0
    path = hook_input.get("transcript_path")
    if not path or not os.path.exists(path):
        return 0

    results, _ = check(load_events(path), cfg)
    if results and cfg.get("log"):
        write_log(project_dir, hook_input.get("session_id"), results)

    problems = [r for r in results if r["status"] != "verified"]
    if not problems:
        return 0

    reason = build_reason(problems)
    if cfg.get("mode") == "block" and not hook_input.get("stop_hook_active"):
        print(json.dumps({"decision": "block", "reason": reason}))
    else:
        # Already retried once (or warn mode): don't loop, just tell the person.
        print(json.dumps({"systemMessage": reason}))
    return 0


if __name__ == "__main__":
    try:
        sys.exit(main())
    except Exception as exc:  # never break the person's session
        print(f"claim-checker internal error: {exc}", file=sys.stderr)
        sys.exit(0)
