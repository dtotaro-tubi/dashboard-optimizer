---
description: Optimize a Databricks Lakeview dashboard's queries using Claude
argument-hint: <dashboard-url> [--profile <profile>] [--output-dir <dir>] [--publish] [--publish-only <json-file>]
allowed-tools: Bash
---

## Task

Run the dashboard optimizer on the given URL and report results.

The user invoked this command with: $ARGUMENTS

## Steps

1. Run the optimizer:

```
python3 /Users/dtotaro/Code/claude/dashboard-optimizer/optimize.py $ARGUMENTS
```

2. After it completes, summarize:
   - How many datasets were in the original dashboard
   - How many optimizations were proposed and which datasets are absorbed
   - Key redundancies found (shared CTEs, repeated table scans, etc.)
   - Output file paths
   - If `--publish` was passed, show the URL of the newly created dashboard

If the command fails, show the error and suggest a fix.
