# Databricks Dashboard Query Optimizer

Uses Claude to analyze a Databricks Lakeview (AI/BI) dashboard and identify
redundant SQL logic across its datasets — shared CTEs, repeated table scans,
duplicate filters — then proposes consolidated queries and outputs a modified
dashboard JSON ready for re-import.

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

To optimize and immediately publish the result as a new dashboard:

```
/optimize-dashboard https://your-workspace.cloud.databricks.com/dashboards/abc123 --publish
```

### Via CLI

```bash
python3 optimize.py <dashboard-url> [--profile <profile>] [--output-dir ./output] [--publish]
```

```bash
# Optimize and write output files
python3 optimize.py "https://your-workspace.cloud.databricks.com/dashboards/abc123"

# Optimize and publish directly to Databricks (creates a new dashboard)
python3 optimize.py "https://your-workspace.cloud.databricks.com/dashboards/abc123" --publish

# Custom name suffix (default: " (Optimized)")
python3 optimize.py "https://your-workspace.cloud.databricks.com/dashboards/abc123" \
  --publish --publish-suffix " - Optimized v2"

# Skip analysis and publish an already-generated JSON file directly
python3 optimize.py "https://your-workspace.cloud.databricks.com/dashboards/abc123" \
  --publish-only "output/My Dashboard-optimized.json"

# Different profile or output directory
python3 optimize.py "https://your-workspace.cloud.databricks.com/dashboards/abc123" \
  --profile my-profile --output-dir ./results
```

## Setup

```bash
pip install -r requirements.txt
```

Credentials are read from `~/.databrickscfg`. The target profile needs at least
read access to the Lakeview Dashboards API.

```ini
# ~/.databrickscfg
[claude]
host  = https://your-workspace.cloud.databricks.com
token = dapi...
```

**Anthropic API:** The script uses `ANTHROPIC_API_KEY` by default. If running
inside Claude Code on AWS Bedrock, it auto-detects `CLAUDE_CODE_USE_BEDROCK=1`
and uses `AnthropicBedrock()` instead — no extra config needed.

## Output

Two files are written to `--output-dir` (default: `./output`):

| File | Description |
|------|-------------|
| `<dashboard-name>-report.md` | Human-readable analysis with proposed SQL |
| `<dashboard-name>-optimized.json` | Modified dashboard JSON, importable via Databricks UI |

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
  FROM tubidw.experiment_byuser
  WHERE experiment__name IN ('android_...', 'ios_...')
),
...
\`\`\`
```

### Publishing

Use `--publish` to create a new dashboard directly in Databricks. The new dashboard
is named `<original name> (Optimized)` — the original is always left untouched.

```
/optimize-dashboard https://... --publish
# Published: https://your-workspace.cloud.databricks.com/dashboards/<new-id>
```

## How it works

1. Fetches the dashboard via `GET /api/2.0/lakeview/dashboards/<id>`
2. Extracts all `datasets[].queryLines` and joins them into SQL strings
3. Sends all queries to Claude with a prompt asking it to identify shared CTEs,
   redundant scans, and merge opportunities
4. Parses Claude's XML-structured response into optimization proposals
5. Applies the merges to the serialized dashboard JSON, remapping widget
   references from absorbed datasets to their primary survivor
