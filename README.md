# Databricks Dashboard Query Optimizer

Uses Claude to analyze a Databricks Lakeview (AI/BI) dashboard and identify
redundant SQL logic across its datasets — shared CTEs, repeated table scans,
duplicate filters — then proposes consolidated queries and outputs a modified
dashboard JSON ready for import.

## Problem

Lakeview dashboards execute each dataset independently on every refresh. When
multiple datasets share identical CTEs (e.g. the same `experiment_data` filter
repeated across 16 queries), that logic runs redundantly every time. This tool
finds those patterns and proposes merges.

## Usage

### Via Claude Code (recommended)

Open this project in Claude Code and use the slash command:

```
/optimize-dashboard https://your-workspace.cloud.databricks.com/dashboards/abc123
```

### Via CLI

```bash
python3 optimize.py <dashboard-url> [--profile <profile>] [--output-dir ./output]
```

```bash
# Use the default [claude] profile from ~/.databrickscfg
python3 optimize.py "https://your-workspace.cloud.databricks.com/dashboards/abc123"

# Specify a different profile or output directory
python3 optimize.py "https://your-workspace.cloud.databricks.com/dashboards/abc123" \
  --profile my-profile --output-dir ./results
```

All common Databricks dashboard URL formats are supported:

```
https://<workspace>/dashboards/<id>
https://<workspace>/dashboardsv3/<id>/published
https://<workspace>/sql/dashboardsv3/<id>/pages/<page-id>
```

## Setup

```bash
pip install -r requirements.txt
```

Credentials are read from `~/.databrickscfg`. The target profile needs at least
read access to the Lakeview Dashboards API. Generate a personal access token in
the Databricks UI under **Settings → Developer → Access tokens**.

```ini
# ~/.databrickscfg
[claude]
host  = https://your-workspace.cloud.databricks.com
token = dapi...
```

**Anthropic API:** The script uses `ANTHROPIC_API_KEY` by default. If running
inside Claude Code on AWS Bedrock, it auto-detects `CLAUDE_CODE_USE_BEDROCK=1`
and uses `AnthropicBedrock()` instead — no extra config needed.

**Bedrock model selection:** When running on Bedrock, the tool tries a short
ordered list of models (Sonnet 4.5 → Haiku 4.5) and uses the first one your
AWS role can invoke. If your org's service control policy denies all of them,
override the choice with the `BEDROCK_MODEL` environment variable:

```bash
export BEDROCK_MODEL=us.anthropic.claude-haiku-4-5-20251001-v1:0
```

When `BEDROCK_MODEL` is set, it's used verbatim and no fallback is attempted.

## Output

Two files are written to `--output-dir` (default: `./output`):

| File | Description |
|------|-------------|
| `<dashboard-name>-report.md` | Human-readable analysis with proposed SQL |
| `<dashboard-name>-optimized.lvdash.json` | Modified dashboard JSON, importable via Databricks UI |

### Example report

```
# Dashboard Query Optimization Report
**Dashboard:** [Mobile] Scenes V2

**Total datasets:** 16
**Proposed merges:** 3
**Datasets that can be eliminated:** 10
**Resulting dataset count:** 6

## Summary

Most queries share an identical `experiment_data` CTE that filters experiment
exposures, and 14 of 16 datasets scan the same table with identical date/platform
filters. I've identified 3 consolidation groups.

## Proposed Optimizations

### Optimization 1: Merge into `dbfe937e`

**Queries involved:** AVT by New vs Returning V2, AVT Comparison by Using Scenes or Not V2,
Avg Video Count by % of Completion V2

**Datasets absorbed:** `f7890db7`, `c98fcb82`

**Explanation:** These three datasets share identical experiment_data and use_scenes CTEs
and all join device_metric_daily with the same filters. They differ only in their final
aggregations and can be consolidated with shared CTEs at the top.

**Consolidated SQL:**
\`\`\`sql
WITH experiment_data AS (
  SELECT DISTINCT device_id, experiment__parameter_value AS cohort, ...
  FROM your_catalog.your_schema.experiment_byuser
  WHERE experiment__name IN ('android_...', 'ios_...')
),
...
\`\`\`
```

## How it works

1. Fetches the dashboard via `GET /api/2.0/lakeview/dashboards/<id>`
2. Extracts all `datasets[].queryLines` and joins them into SQL strings
3. Sends all queries to Claude with a prompt asking it to identify shared CTEs,
   redundant scans, and merge opportunities
4. Parses Claude's XML-structured response into optimization proposals
5. Applies the merges to the serialized dashboard JSON, remapping widget
   references from absorbed datasets to their primary survivor
