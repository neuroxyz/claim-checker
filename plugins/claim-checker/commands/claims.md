---
description: Show recent Claim Checker results for this project
allowed-tools: Bash(tail:*)
---
Here are the most recent Claim Checker log entries for this project (one JSON object per finished turn):

!`tail -n 10 "${CLAUDE_PROJECT_DIR:-.}/.claude/claim-checker.log.jsonl" 2>/dev/null || echo "No Claim Checker log yet."`

Summarize them for me as a short table: when, each claim, its status (verified / stale / unverified / contradicted) and the detail. Then give a one-line trust score: the share of claims that were verified on the first try.
