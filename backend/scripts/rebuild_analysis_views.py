"""Rebuild the stored analysis views from the agents' saved text.

Completed analyses store JSON views (debate, trader, risk_manager, verdict,
agent_outputs) and a few numbers (confidence, risk_level, risk_score). Rows
written before the data-integrity fix hold stand-in values there: 85/40
debate scores, canned arguments, '1:2' risk/reward, 'Swing', a 75%
confidence. This script recomputes those columns from the reports each
agent actually wrote, using the same code new analyses use.

Dry run (default) writes nothing and prints what would change:

    cd backend
    PYTHONPATH=.:.. ../tradingagents/bin/python scripts/rebuild_analysis_views.py \
        --report ../../backfill-dry-run.md

Apply, after reviewing the dry run. The old values are saved first:

    PYTHONPATH=.:.. ../tradingagents/bin/python scripts/rebuild_analysis_views.py --apply

Restore from that backup if needed:

    PYTHONPATH=.:.. ../tradingagents/bin/python scripts/rebuild_analysis_views.py \
        --restore analysis_views_backup_<timestamp>.json
"""

from __future__ import annotations

import argparse
import asyncio
import json
import sys
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from dotenv import load_dotenv

load_dotenv(Path(__file__).resolve().parents[1] / ".env")

from app.services.analysis_service import AnalysisService  # noqa: E402

VIEW_COLUMNS = (
    "agent_outputs",
    "debate",
    "trader",
    "risk_manager",
    "verdict",
    "confidence",
    "risk_level",
    "risk_score",
)

# Values shown in the report, as (label, path into the row).
REPORT_FIELDS = (
    ("confidence", ("confidence",)),
    ("risk level", ("risk_level",)),
    ("risk score", ("risk_score",)),
    ("bull conviction", ("debate", "bull", "confidence")),
    ("bear conviction", ("debate", "bear", "confidence")),
    ("bull arguments", ("debate", "bull", "arguments")),
    ("bear arguments", ("debate", "bear", "arguments")),
    ("debate winner", ("debate", "winner")),
    ("trader confidence", ("trader", "confidence")),
    ("risk/reward", ("trader", "riskReward")),
    ("time horizon", ("trader", "timeHorizon")),
    ("position size", ("risk_manager", "positionSizeSuggestion")),
    ("risk warnings", ("risk_manager", "warnings")),
    ("verdict rating", ("verdict", "rating")),
    ("verdict bull score", ("verdict", "bullScore")),
    ("verdict bear score", ("verdict", "bearScore")),
)


def _get(row: dict, path: tuple[str, ...]) -> Any:
    cur: Any = row
    for key in path:
        if not isinstance(cur, dict):
            return None
        cur = cur.get(key)
    return cur


def _show(value: Any) -> str:
    if value is None or value == "" or value == [] or value == {}:
        return "—"
    if isinstance(value, list):
        return f"{len(value)} item(s): " + "; ".join(str(v)[:50] for v in value[:2]) + (" …" if len(value) > 2 else "")
    if isinstance(value, float) and value.is_integer():
        value = int(value)
    return str(value)[:60]


async def rebuild(svc: AnalysisService, row: dict) -> dict:
    """The new view columns for one completed row."""
    fmt = dict(row)
    # Rebuild from the agents' text only; ignore the old stored views.
    for col in ("debate", "trader", "risk_manager", "verdict", "confidence", "risk_level", "risk_score"):
        fmt.pop(col, None)
    await svc._merge_agent_reports(fmt)
    formatted = svc._format_analysis_detail(fmt)
    risk_level = formatted.get("risk_level")
    return {
        "agent_outputs": formatted.get("agent_outputs") or {},
        "debate": formatted.get("debate") or {},
        "trader": formatted.get("trader") or {},
        "risk_manager": formatted.get("risk_manager") or {},
        "verdict": formatted.get("verdict") or {},
        "confidence": formatted.get("confidence"),
        "risk_level": str(risk_level).lower() if risk_level else None,
        "risk_score": formatted.get("risk_score"),
    }


def _same(a: Any, b: Any) -> bool:
    if isinstance(a, (int, float)) and isinstance(b, (int, float)):
        return float(a) == float(b)
    return a == b


async def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--apply", action="store_true", help="write the rebuilt columns (default: dry run)")
    parser.add_argument("--report", help="also write the dry-run report as Markdown to this path")
    parser.add_argument("--restore", help="write back the old values from a backup file and exit")
    args = parser.parse_args()

    svc = AnalysisService()
    table = svc.supabase.table("analyses")

    if args.restore:
        backup = json.loads(Path(args.restore).read_text())
        for job_id, old in backup.items():
            table.update(old).eq("id", job_id).execute()
        print(f"Restored {len(backup)} row(s) from {args.restore}")
        return 0

    rows = (
        table.select("*")
        .eq("status", "completed")
        .order("completed_at", desc=True)
        .execute()
        .data
        or []
    )

    lines = [
        "# Analysis view rebuild — dry run" if not args.apply else "# Analysis view rebuild — applied",
        "",
        f"{len(rows)} completed analyses. For each one, the stored value and the value rebuilt from the agents' own text.",
        "'—' means the agent did not state it, so the page shows it as not reported.",
        "",
    ]
    updates: dict[str, dict] = {}
    backup: dict[str, dict] = {}
    for row in rows:
        new = await rebuild(svc, row)
        changes, kept = [], []
        for label, path in REPORT_FIELDS:
            old_v, new_v = _get(row, path), _get(new, path)
            if not _same(old_v, new_v):
                changes.append((label, old_v, new_v))
            elif _show(new_v) != "—":
                kept.append(f"{label} {_show(new_v)}")
        other = [c for c in VIEW_COLUMNS if not _same(row.get(c), new.get(c))]
        title = f"## {row.get('ticker')} · {str(row.get('completed_at') or '')[:10]} · {row.get('decision')} · `{row['id'][:8]}`"
        lines.append(title)
        if not other:
            lines += ["", "No change.", ""]
            continue
        updates[row["id"]] = new
        backup[row["id"]] = {c: row.get(c) for c in VIEW_COLUMNS}
        lines += ["", "| field | stored now | rebuilt |", "|---|---|---|"]
        for label, old_v, new_v in changes:
            lines.append(f"| {label} | {_show(old_v)} | {_show(new_v)} |")
        if not changes:
            lines.append("| (text and model fields only) | | |")
        if kept:
            lines += ["", "Kept as stored: " + ", ".join(kept) + "."]
        lines.append("")

    lines.append(f"**{len(updates)} of {len(rows)} rows would change.**" if not args.apply else f"**{len(updates)} of {len(rows)} rows updated.**")
    text = "\n".join(lines)
    print(text)
    if args.report:
        Path(args.report).write_text(text + "\n")
        print(f"\nReport written to {args.report}", file=sys.stderr)

    if args.apply and updates:
        stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
        backup_path = Path(f"analysis_views_backup_{stamp}.json")
        backup_path.write_text(json.dumps(backup, indent=2, default=str))
        print(f"Old values saved to {backup_path.resolve()}", file=sys.stderr)
        for job_id, new in updates.items():
            table.update(new).eq("id", job_id).execute()
        print(f"Updated {len(updates)} row(s).", file=sys.stderr)
    elif not args.apply:
        print("\nDry run: nothing was written. Re-run with --apply to write.", file=sys.stderr)
    return 0


if __name__ == "__main__":
    sys.exit(asyncio.run(main()))
