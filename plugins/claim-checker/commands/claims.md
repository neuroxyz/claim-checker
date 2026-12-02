---
description: Show recent Claim Checker results for this project
allowed-tools: Read
---
Read the file `.claude/claim-checker.log.jsonl` in the current project (one JSON object per finished turn) and look at the last 10 entries. If the file doesn't exist, say "No Claim Checker log yet." and stop.

Summarize them for me as a short table: when, each claim, its status (verified / stale / unverified / contradicted) and the detail. Then give a one-line trust score: the share of claims that were verified on the first try.
