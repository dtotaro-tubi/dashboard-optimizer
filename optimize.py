#!/usr/bin/env python3
"""
Databricks Dashboard Query Optimizer

Fetches a Lakeview dashboard, uses Claude to identify shared CTEs and redundant
logic across datasets, and outputs a human-readable report and modified dashboard
JSON ready for import.

Usage:
    python optimize.py <dashboard-url> [--profile claude] [--output-dir ./output]
    python optimize.py <dashboard-url> --anthropic-key sk-ant-...
"""

import argparse
import configparser
import json
import os
import re
import sys
from pathlib import Path

import anthropic
import requests


# ---------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------

def parse_args():
    parser = argparse.ArgumentParser(
        description="Optimize Databricks Lakeview dashboard queries using Claude"
    )
    parser.add_argument("dashboard_url", help="Full dashboard URL")
    parser.add_argument(
        "--profile",
        default="claude",
        help="Databricks config profile (default: claude)",
    )
    parser.add_argument(
        "--output-dir",
        default="./output",
        help="Output directory for report and JSON (default: ./output)",
    )
    parser.add_argument(
        "--anthropic-key",
        default=None,
        help="Anthropic API key (overrides ANTHROPIC_API_KEY env var)",
    )
    return parser.parse_args()


# ---------------------------------------------------------------------------
# Databricks credentials
# ---------------------------------------------------------------------------

def load_databricks_config(profile: str) -> tuple[str, str]:
    """Return (host, token) from ~/.databrickscfg for the given profile."""
    cfg_path = Path.home() / ".databrickscfg"
    if not cfg_path.exists():
        sys.exit(f"ERROR: ~/.databrickscfg not found")

    cfg = configparser.ConfigParser()
    cfg.read(cfg_path)

    if profile not in cfg:
        available = [s for s in cfg.sections()]
        sys.exit(f"ERROR: Profile [{profile}] not found. Available: {available}")

    host = cfg[profile].get("host", "").rstrip("/")
    token = cfg[profile].get("token", "")

    if not host or not token:
        sys.exit(f"ERROR: Profile [{profile}] missing host or token")

    return host, token


# ---------------------------------------------------------------------------
# Dashboard fetching
# ---------------------------------------------------------------------------

def parse_dashboard_id(url: str) -> str:
    """
    Extract the dashboard ID from a Databricks dashboard URL.

    Handles:
      - https://<host>/dashboards/<id>
      - https://<host>/dashboards/folder/.../<id>
      - https://<host>/dashboardsv3/<id>/published?...
      - https://<host>/sql/dashboardsv3/<id>/pages/<page-id>?...
    """
    # Strip query string before parsing
    path = url.split("?")[0].rstrip("/")

    # Match a hex ID segment (20+ chars) anywhere in the path
    matches = re.findall(r"/([a-f0-9]{20,})(?:/|$)", path)
    if matches:
        return matches[0]

    sys.exit(f"ERROR: Cannot parse dashboard ID from URL: {url}")


def fetch_dashboard(host: str, token: str, dashboard_id: str) -> dict:
    """Fetch the dashboard JSON from the Lakeview API."""
    url = f"{host}/api/2.0/lakeview/dashboards/{dashboard_id}"
    headers = {"Authorization": f"Bearer {token}"}

    print(f"Fetching dashboard {dashboard_id} from {host} ...")
    resp = requests.get(url, headers=headers, timeout=30)

    if resp.status_code == 404:
        sys.exit(f"ERROR: Dashboard not found (404). Check the URL and profile.")
    if resp.status_code == 401:
        sys.exit(f"ERROR: Authentication failed (401). Check your token.")
    resp.raise_for_status()

    return resp.json()


def extract_datasets(dashboard_json: dict) -> tuple[str, dict, list[dict]]:
    """
    Returns (display_name, serialized_dashboard_dict, datasets).

    Each dataset item:
        {
            "name": "<short hash>",
            "displayName": "<human label>",
            "sql": "<full SQL string>",
            "queryLines": [...]   # original lines
        }
    """
    display_name = dashboard_json.get("display_name", "dashboard")

    raw_serialized = dashboard_json.get("serialized_dashboard", "{}")
    if isinstance(raw_serialized, str):
        serialized = json.loads(raw_serialized)
    else:
        serialized = raw_serialized

    raw_datasets = serialized.get("datasets", [])
    datasets = []
    for ds in raw_datasets:
        query_lines = ds.get("queryLines", [])
        sql = "\n".join(query_lines) if query_lines else ds.get("query", "")
        datasets.append(
            {
                "name": ds.get("name", ""),
                "displayName": ds.get("displayName", ds.get("name", "")),
                "sql": sql,
                "queryLines": query_lines,
            }
        )

    return display_name, serialized, datasets


# ---------------------------------------------------------------------------
# Claude analysis
# ---------------------------------------------------------------------------

SYSTEM_PROMPT = """\
You are a SQL optimization expert specializing in Databricks SQL and dashboard query analysis.
Your task is to analyze a set of dashboard datasets (SQL queries) and identify consolidation
opportunities, specifically:

1. Datasets that share identical or near-identical CTEs or subqueries
2. Queries that scan the same tables with the same filters — these could share a CTE
3. Any other significant redundancies (repeated logic, duplicate aggregations, etc.)

For each proposed optimization:
- List which datasets (by name and displayName) would be merged or refactored
- Explain the redundancy clearly
- Provide the consolidated SQL (using shared CTEs at the top)
- Specify which dataset name should survive (the "primary" name to keep)
- List dataset names that are absorbed (to be removed)

Be conservative: only merge queries where the consolidation is safe and produces
identical results. Do not merge queries with fundamentally different filters or
grain unless they can be cleanly separated with a WHERE clause.

CRITICAL: Before proposing any merge, verify that all datasets being merged produce
output with the same column names and semantics (same final SELECT schema). If the
datasets output different columns or different row shapes, they CANNOT be merged —
even if they share intermediate CTEs. Widgets are bound to specific column names
from each dataset; merging queries with different output schemas will break the dashboard.

If two datasets share CTEs but differ in their final SELECT output, do NOT merge them.
Instead, list them in unchanged_datasets and explain that they have incompatible output schemas.

IMPORTANT Databricks SQL rules for consolidated_sql:
- Window functions are NOT allowed inside HAVING clauses. If you need to filter based on a window function result (e.g. filtering rows where a percentage > threshold), compute the window function in a subquery or inner CTE first, then filter with WHERE in an outer query.
  Bad:  HAVING count(*) / sum(count(*)) OVER() > 0.01
  Good: Wrap in a subquery: SELECT ... FROM (SELECT ..., count(*) / sum(count(*)) OVER() AS pct FROM ...) WHERE pct > 0.01
- Do NOT use GROUPING SETS to merge multiple aggregation dimensions into one query. GROUPING SETS cause window functions to compute their denominators across all grouping combinations instead of within each dimension, producing incorrect results. Instead, write each aggregation dimension as its own CTE (e.g. overall_agg, by_type_agg, by_genre_agg) and UNION ALL them at the end. Each CTE computes its own window functions independently, ensuring correct results.

IMPORTANT formatting rules for consolidated_sql:
- Do NOT use -- line comments anywhere in the SQL. They are unsafe when queries are stored as single lines.
- If you need to add a comment, use /* block comment */ syntax instead.
- Write each clause (WITH, SELECT, FROM, WHERE, GROUP BY, ORDER BY, etc.) on its own line.
- Each CTE definition should start on a new line.

Structure your response using these XML tags:
<summary>Brief overview of findings</summary>
<optimizations>
  <optimization>
    <datasets_involved>comma-separated list of dataset names</datasets_involved>
    <display_names>comma-separated list of displayNames</display_names>
    <primary_dataset>name of the surviving dataset</primary_dataset>
    <absorbed_datasets>comma-separated names of datasets to remove</absorbed_datasets>
    <explanation>Why these can be merged and what the redundancy is</explanation>
    <consolidated_sql>The new SQL for the primary dataset</consolidated_sql>
  </optimization>
</optimizations>
<unchanged_datasets>
  <dataset>
    <name>dataset name</name>
    <reason>Why this dataset was left unchanged</reason>
  </dataset>
</unchanged_datasets>
"""


def build_analysis_prompt(datasets: list[dict]) -> str:
    lines = [
        f"I have a Databricks Lakeview dashboard with {len(datasets)} datasets. "
        "Please analyze these queries for consolidation opportunities.\n\n"
    ]
    for i, ds in enumerate(datasets, 1):
        lines.append(f"## Dataset {i}: {ds['displayName']} (name: {ds['name']})\n")
        lines.append("```sql\n")
        lines.append(ds["sql"] or "(empty query)")
        lines.append("\n```\n\n")
    return "".join(lines)


# Default ordered fallback list for Bedrock. Org-level AWS service control
# policies sometimes deny access to newer models, so the tool tries Sonnet
# first and falls back to Haiku to stay usable in restricted environments.
BEDROCK_MODEL_FALLBACKS = [
    "us.anthropic.claude-sonnet-4-5-20250929-v1:0",
    "us.anthropic.claude-haiku-4-5-20251001-v1:0",
]


def _make_client(api_key: str | None):
    """
    Return (client, model_candidates) tuple.

    When CLAUDE_CODE_USE_BEDROCK=1 the environment uses AWS Bedrock for
    inference. Otherwise use the standard Anthropic API (api_key can be
    passed explicitly or resolved from ANTHROPIC_API_KEY).
    """
    if os.environ.get("CLAUDE_CODE_USE_BEDROCK") == "1":
        return anthropic.AnthropicBedrock(), _bedrock_model_candidates()
    if api_key:
        return anthropic.Anthropic(api_key=api_key), ["claude-opus-4-6"]
    return anthropic.Anthropic(), ["claude-opus-4-6"]


def _bedrock_model_candidates() -> list[str]:
    """
    Return an ordered list of Bedrock model IDs to try.

    An explicit BEDROCK_MODEL override is respected verbatim (no fallback);
    otherwise the default fallback list is returned.
    """
    override = os.environ.get("BEDROCK_MODEL")
    if override:
        return [override]
    return list(BEDROCK_MODEL_FALLBACKS)


def call_claude(datasets: list[dict], api_key: str | None = None) -> str:
    """Call Claude to analyze datasets. Returns the full response text."""
    client, candidates = _make_client(api_key)

    prompt = build_analysis_prompt(datasets)
    use_bedrock = os.environ.get("CLAUDE_CODE_USE_BEDROCK") == "1"

    last_error: Exception | None = None
    for i, model in enumerate(candidates):
        print(f"Sending {len(datasets)} datasets to Claude ({model}) for analysis ...")

        # Bedrock models may not support adaptive thinking; use standard params
        create_kwargs: dict = dict(
            model=model,
            max_tokens=16000,
            system=SYSTEM_PROMPT,
            messages=[{"role": "user", "content": prompt}],
        )
        if not use_bedrock:
            create_kwargs["thinking"] = {"type": "adaptive"}

        try:
            full_response = []
            with client.messages.stream(**create_kwargs) as stream:
                for event in stream:
                    if (
                        event.type == "content_block_delta"
                        and hasattr(event.delta, "type")
                        and event.delta.type == "text_delta"
                    ):
                        chunk = event.delta.text
                        full_response.append(chunk)
                        print(chunk, end="", flush=True)

                stream.get_final_message()

            print("\n")  # newline after streaming
            return "".join(full_response)
        except (anthropic.PermissionDeniedError, anthropic.NotFoundError) as e:
            last_error = e
            remaining = candidates[i + 1:]
            print(f"\n  Model '{model}' not available: {type(e).__name__}")
            if remaining:
                print(f"  Falling back to next candidate ...")
                continue
            break

    sys.exit(
        "\n".join([
            "",
            "ERROR: No available Bedrock model succeeded.",
            f"  Last error: {last_error}",
            "",
            "  Your AWS role may not have access to any of the default models.",
            "  Set BEDROCK_MODEL to one your role can invoke, e.g.:",
            "    export BEDROCK_MODEL=us.anthropic.claude-haiku-4-5-20251001-v1:0",
        ])
    )


# ---------------------------------------------------------------------------
# Parse Claude response
# ---------------------------------------------------------------------------

def extract_xml_tag(text: str, tag: str) -> str:
    """Extract the content of the first occurrence of <tag>...</tag>."""
    pattern = rf"<{tag}>(.*?)</{tag}>"
    match = re.search(pattern, text, re.DOTALL)
    return match.group(1).strip() if match else ""


def parse_optimizations(claude_response: str) -> list[dict]:
    """Parse all <optimization> blocks from Claude's response."""
    optimizations = []
    opt_pattern = re.findall(
        r"<optimization>(.*?)</optimization>", claude_response, re.DOTALL
    )
    for opt_text in opt_pattern:
        datasets_involved = [
            s.strip()
            for s in extract_xml_tag(opt_text, "datasets_involved").split(",")
            if s.strip()
        ]
        display_names = [
            s.strip()
            for s in extract_xml_tag(opt_text, "display_names").split(",")
            if s.strip()
        ]
        primary = extract_xml_tag(opt_text, "primary_dataset").strip()
        absorbed_raw = extract_xml_tag(opt_text, "absorbed_datasets").strip()
        absorbed = [
            s.strip() for s in absorbed_raw.split(",") if s.strip() and s.strip() != "none"
        ]
        explanation = extract_xml_tag(opt_text, "explanation")
        consolidated_sql = extract_xml_tag(opt_text, "consolidated_sql")

        # Strip markdown code fences if Claude wrapped the SQL
        consolidated_sql = re.sub(r"^```(?:sql)?\n?", "", consolidated_sql)
        consolidated_sql = re.sub(r"\n?```$", "", consolidated_sql).strip()

        # Skip if the SQL is just a placeholder comment (no real SQL statements)
        sql_has_content = bool(
            re.search(r'\b(SELECT|WITH|INSERT|UPDATE|DELETE)\b', consolidated_sql, re.IGNORECASE)
        )
        if primary and consolidated_sql and sql_has_content:
            optimizations.append(
                {
                    "datasets_involved": datasets_involved,
                    "display_names": display_names,
                    "primary_dataset": primary,
                    "absorbed_datasets": absorbed,
                    "explanation": explanation,
                    "consolidated_sql": consolidated_sql,
                }
            )
    return optimizations


def parse_unchanged(claude_response: str) -> list[dict]:
    """Parse all <dataset> blocks inside <unchanged_datasets>."""
    unchanged_section = extract_xml_tag(claude_response, "unchanged_datasets")
    unchanged = []
    ds_pattern = re.findall(
        r"<dataset>(.*?)</dataset>", unchanged_section, re.DOTALL
    )
    for ds_text in ds_pattern:
        name = extract_xml_tag(ds_text, "name")
        reason = extract_xml_tag(ds_text, "reason")
        if name:
            unchanged.append({"name": name, "reason": reason})
    return unchanged


# ---------------------------------------------------------------------------
# Generate report
# ---------------------------------------------------------------------------

def generate_report(
    display_name: str,
    datasets: list[dict],
    summary: str,
    optimizations: list[dict],
    unchanged: list[dict],
) -> str:
    lines = []
    lines.append(f"# Dashboard Query Optimization Report\n")
    lines.append(f"**Dashboard:** {display_name}\n\n")
    lines.append(f"**Total datasets:** {len(datasets)}\n")

    absorbed_total = sum(len(o["absorbed_datasets"]) for o in optimizations)
    lines.append(f"**Proposed merges:** {len(optimizations)}\n")
    lines.append(f"**Datasets that can be eliminated:** {absorbed_total}\n")
    lines.append(
        f"**Resulting dataset count:** {len(datasets) - absorbed_total}\n\n"
    )

    lines.append("---\n\n## Summary\n\n")
    lines.append(summary or "_No summary provided._")
    lines.append("\n\n")

    if optimizations:
        lines.append("---\n\n## Proposed Optimizations\n\n")
        for i, opt in enumerate(optimizations, 1):
            primary = opt["primary_dataset"]
            absorbed = opt["absorbed_datasets"]
            display = ", ".join(opt["display_names"]) if opt["display_names"] else primary
            lines.append(f"### Optimization {i}: Merge into `{primary}`\n\n")
            lines.append(f"**Queries involved:** {display}\n\n")
            if absorbed:
                lines.append(
                    f"**Datasets absorbed (to be removed):** "
                    + ", ".join(f"`{a}`" for a in absorbed)
                    + "\n\n"
                )
            lines.append(f"**Explanation:**\n\n{opt['explanation']}\n\n")
            lines.append(f"**Consolidated SQL:**\n\n```sql\n{opt['consolidated_sql']}\n```\n\n")

    if unchanged:
        lines.append("---\n\n## Datasets Left Unchanged\n\n")
        for ds in unchanged:
            lines.append(f"- **`{ds['name']}`**: {ds['reason']}\n")
        lines.append("\n")

    return "".join(lines)


# ---------------------------------------------------------------------------
# Generate optimized dashboard JSON
# ---------------------------------------------------------------------------

def generate_optimized_json(
    serialized: dict,
    datasets: list[dict],
    optimizations: list[dict],
) -> dict:
    """
    Return a modified copy of serialized_dashboard with:
    - Merged datasets having the consolidated SQL
    - Absorbed datasets removed
    - Page widget references updated to point to the surviving dataset name
    """
    import copy

    result = copy.deepcopy(serialized)

    # Build a displayName -> name lookup so we tolerate Claude using displayNames
    display_to_name = {
        ds.get("displayName", ""): ds.get("name", "")
        for ds in datasets
    }

    def resolve(identifier: str) -> str:
        """Return the canonical hash name, resolving displayName if needed."""
        if identifier in display_to_name:
            return display_to_name[identifier]
        return identifier

    # Build a mapping: absorbed_name -> primary_name
    remap: dict[str, str] = {}
    primary_sqls: dict[str, str] = {}

    for opt in optimizations:
        primary = resolve(opt["primary_dataset"])
        sql = opt["consolidated_sql"]
        primary_sqls[primary] = sql
        for absorbed in opt["absorbed_datasets"]:
            remap[resolve(absorbed)] = primary

    # Update datasets list
    new_datasets = []
    for ds in result.get("datasets", []):
        name = ds.get("name", "")
        if name in remap:
            # This dataset is absorbed — skip it
            continue
        if name in primary_sqls:
            # Update the SQL for the primary dataset.
            # Databricks concatenates queryLines without a separator, so each
            # line must carry its own trailing newline.
            new_sql = primary_sqls[name]
            ds = dict(ds)
            ds["queryLines"] = [line + "\n" for line in new_sql.splitlines()]
        new_datasets.append(ds)

    result["datasets"] = new_datasets

    # Update page widget references
    for page in result.get("pages", []):
        for layout in page.get("layout", []):
            widget = layout.get("widget", {})
            # Widgets reference datasets via spec.query.datasetName or similar paths
            _remap_widget(widget, remap)

    return result


def _remap_widget(widget: dict, remap: dict[str, str]) -> None:
    """Recursively walk a widget dict and update any dataset name references."""
    if not isinstance(widget, dict):
        return

    for key, value in widget.items():
        if key == "datasetName" and isinstance(value, str) and value in remap:
            widget[key] = remap[value]
        elif key == "name" and isinstance(value, str) and key == "name":
            # Don't remap widget 'name' fields — only dataset references
            pass
        elif isinstance(value, dict):
            _remap_widget(value, remap)
        elif isinstance(value, list):
            for item in value:
                if isinstance(item, dict):
                    _remap_widget(item, remap)


# ---------------------------------------------------------------------------
# Main
# ---------------------------------------------------------------------------

def safe_filename(name: str) -> str:
    """Sanitize a string for use as a filename."""
    return re.sub(r'[<>:"/\\|?*]', "", name).strip()


def main():
    args = parse_args()

    # Load credentials
    host, token = load_databricks_config(args.profile)

    # Parse dashboard ID
    dashboard_id = parse_dashboard_id(args.dashboard_url)

    # Fetch dashboard
    dashboard_json = fetch_dashboard(host, token, dashboard_id)
    display_name, serialized, datasets = extract_datasets(dashboard_json)

    print(f"\nDashboard: {display_name}")
    print(f"Datasets found: {len(datasets)}")
    for ds in datasets:
        line_count = len(ds["sql"].splitlines())
        print(f"  - {ds['displayName']} ({ds['name']}): {line_count} lines")

    if not datasets:
        sys.exit("ERROR: No datasets found in this dashboard.")

    # Call Claude (api_key=None means the SDK resolves via env/keychain)
    claude_response = call_claude(datasets, api_key=args.anthropic_key)

    # Parse response
    summary = extract_xml_tag(claude_response, "summary")
    optimizations = parse_optimizations(claude_response)
    unchanged = parse_unchanged(claude_response)

    print(f"Optimizations proposed: {len(optimizations)}")
    absorbed_total = sum(len(o["absorbed_datasets"]) for o in optimizations)
    print(f"Datasets to eliminate: {absorbed_total}")

    # Prepare output directory
    output_dir = Path(args.output_dir)
    output_dir.mkdir(parents=True, exist_ok=True)

    safe_name = safe_filename(display_name)

    # Write report
    report_path = output_dir / f"{safe_name}-report.md"
    report_content = generate_report(
        display_name, datasets, summary, optimizations, unchanged
    )
    report_path.write_text(report_content, encoding="utf-8")
    print(f"\nReport written to: {report_path}")

    # Generate and write optimized JSON
    optimized_serialized = generate_optimized_json(serialized, datasets, optimizations)

    # Write just the serialized_dashboard content as .lvdash.json (Databricks import format)
    json_path = output_dir / f"{safe_name}-optimized.lvdash.json"
    json_path.write_text(
        json.dumps(optimized_serialized, indent=2), encoding="utf-8"
    )
    print(f"Optimized dashboard JSON written to: {json_path}")

    print(
        f"\nDone! Original datasets: {len(datasets)}, "
        f"Optimized: {len(datasets) - absorbed_total}"
    )


if __name__ == "__main__":
    main()
