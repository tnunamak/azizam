"""What the card rule decided, as JSON for the owner.

    python -m gateway.card_report [--db PATH]

PATH defaults to AZIZAM_ARBITRATION_DB, else data/arbitration.db. It is opened read-only. ``peak_mb`` is the most memory
each engine was seen to hold: the number to state as ``resources.vram_gb_estimate`` when a record states none.
"""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

from gateway.arbitration.store import StoreSchemaError, default_path, read_cards


def build_report(path: Path) -> dict:
    seen = read_cards(path)
    peaks: dict[str, dict[str, int]] = {}
    for row in seen["peaks"]:
        peaks.setdefault(row["engine"], {})[str(row["card"])] = row["max_mb"]
    plan = seen["plan"] or {"decides": False, "engines": {}, "uncovered": {}}
    totals: dict[str, int] = {}
    for row in seen["decisions"]:
        totals[row["outcome"]] = totals.get(row["outcome"], 0) + row["count"]
    return {
        "at": seen["at"], "decides": plan["decides"], "only": plan.get("only"),
        "engines": {engine: {**said, "peak_mb": peaks.get(engine, {})} for engine, said in plan["engines"].items()},
        "not_covered": plan["uncovered"], "totals": totals,
        "decisions": [{**{key: value for key, value in row.items() if key != "sum_ms"},
                       "max_ms": round(row["max_ms"], 2), "mean_ms": round(row["sum_ms"] / row["count"], 2)}
                      for row in seen["decisions"]],
        "waits": seen["waits"],
    }


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="python -m gateway.card_report", description="What the card rule decided, as JSON.")
    parser.add_argument("--db", type=Path, default=None, help="ledger file (default: AZIZAM_ARBITRATION_DB or data/arbitration.db)")
    args = parser.parse_args(argv)
    try:
        report = build_report(args.db if args.db is not None else default_path())
    except (FileNotFoundError, StoreSchemaError) as error:
        print(str(error), file=sys.stderr)
        return 1
    print(json.dumps(report, indent=2, sort_keys=True))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
