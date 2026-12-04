"""CLI entry point for Svior behavioral evaluations (mock smoke or live model)."""
from __future__ import annotations

import argparse
import asyncio
import json
import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from evals.runner import run_eval_suite


def _format_report(report: dict) -> str:
    s = report["summary"]
    lines = [
        f"Svior Eval Report  mode={report['mode']}  ts={report['timestamp']}",
        "-" * 78,
        f"Pass rate          : {s['passed']}/{s['total']} ({s['pass_rate'] * 100:.1f}%)",
        f"System prefix calm : {s['system_prefix_stable_rate'] * 100:.1f}%",
        f"Tool discipline    : {s['tool_discipline_rate'] * 100:.1f}%",
        f"KV-Cache hit ratio : {s['overall_cache_hit_ratio'] * 100:.1f}% "
        f"({s['total_cached_tokens']}/{s['total_prompt_tokens']} prompt tokens)",
        f"Avg tokens / case  : {s['avg_total_tokens']}",
        "-" * 78,
    ]
    for item in report["cases"]:
        status = "PASS" if item["passed"] else "FAIL"
        lines.append(
            f"[{status}] {item['case_id']:<26} "
            f"tokens={item['total_tokens']:<5} "
            f"cache={item['cache_hit_ratio'] * 100:5.1f}% "
            f"tools={','.join(item['tools_called']) or '-'}"
        )
        for reason in item["failures"]:
            lines.append(f"       -> {reason}")
    return "\n".join(lines)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Run Svior Agent behavioral evaluations.")
    parser.add_argument("--cases", default=str(ROOT / "evals" / "cases.jsonl"), help="Path to JSONL eval cases.")
    parser.add_argument("--mode", choices=("mock", "live"), default="mock", help="mock (offline) or live (real LLM).")
    parser.add_argument("--config", default=None, help="Path to svior.json when running in live mode.")
    parser.add_argument("--only", nargs="*", default=None, help="Run only specified case IDs.")
    parser.add_argument("--save", action="store_true", help="Write full JSON report to evals/reports/.")
    args = parser.parse_args(argv)

    report = asyncio.run(
        run_eval_suite(
            args.cases,
            mode=args.mode,
            config_path=args.config,
            case_ids=set(args.only) if args.only else None,
        )
    )
    print(_format_report(report))
    if args.save:
        out_dir = ROOT / "evals" / "reports"
        out_dir.mkdir(parents=True, exist_ok=True)
        out_file = out_dir / f"eval-{args.mode}-{time.strftime('%Y%m%d-%H%M%S')}.json"
        out_file.write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8")
        print(f"\nSaved JSON report to: {out_file}")
    return 0 if report["summary"]["passed"] == report["summary"]["total"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
