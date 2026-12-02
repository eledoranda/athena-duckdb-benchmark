"""Write executions.csv, quality.csv and summary.md for one benchmark run."""

import csv
import statistics
from dataclasses import asdict
from datetime import datetime, timezone
from pathlib import Path

from bench.benchmark import Execution
from bench.config import ENGINE_DUCKDB, ENGINE_V3, REPORTS_DIR, Settings
from bench.quality import Comparison

EXECUTION_FIELDS = [
    "query_id", "engine", "workgroup", "iteration", "state", "engine_version",
    "total_ms", "engine_ms", "queue_ms", "planning_ms", "bytes_scanned", "dpu_count", "dpu_ms",
    "est_cost_usd", "query_execution_id", "error",
]


def estimated_cost(bytes_scanned: int | None, price_per_tb: float) -> float:
    """Engine v3: billed per TB scanned, with a 10 MB minimum per query."""
    if bytes_scanned is None:
        return 0.0
    billable = max(bytes_scanned, 10 * 1024**2)
    return billable / 1024**4 * price_per_tb


def compute_cost(dpu_ms: int | None, price_per_dpu_hour: float) -> float:
    """DuckDB engine: billed per DPU-hour of compute, metered per millisecond.

    Uses DpuConsumedInMillis (DPU x milliseconds). The 100 ms minimum per query is not applied; at the
    DPU sizes seen here it changes a query's cost by a fraction of a cent.
    """
    if dpu_ms is None:
        return 0.0
    return dpu_ms / 3_600_000 * price_per_dpu_hour


def run_cost(engine: str, bytes_scanned: int | None, dpu_ms: int | None, settings: Settings) -> float:
    """Cost of one successful run under the pricing of its engine (https://aws.amazon.com/athena/pricing/)."""
    if engine == ENGINE_DUCKDB:
        return compute_cost(dpu_ms, settings.price_per_dpu_hour_duckdb)
    return estimated_cost(bytes_scanned, settings.price_per_tb_v3)


def write(settings: Settings, executions: list[Execution], comparisons: list[Comparison]) -> Path:
    out_dir = REPORTS_DIR / datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
    out_dir.mkdir(parents=True, exist_ok=True)

    with open(out_dir / "executions.csv", "w", newline="") as f:
        writer = csv.DictWriter(f, fieldnames=EXECUTION_FIELDS)
        writer.writeheader()
        for e in executions:
            r = e.run
            writer.writerow({
                "query_id": e.query_id, "engine": e.engine, "workgroup": e.workgroup,
                "iteration": e.iteration, "state": r.state, "engine_version": r.engine_version,
                "total_ms": r.total_ms, "engine_ms": r.engine_ms, "queue_ms": r.queue_ms,
                "planning_ms": r.planning_ms, "bytes_scanned": r.bytes_scanned, "dpu_count": r.dpu_count,
                "dpu_ms": r.dpu_ms,
                "est_cost_usd": f"{run_cost(e.engine, r.bytes_scanned, r.dpu_ms, settings):.6f}",
                "query_execution_id": r.query_execution_id, "error": r.error,
            })

    with open(out_dir / "quality.csv", "w", newline="") as f:
        writer = csv.DictWriter(f, fieldnames=["query_id", "status", "rows_a", "rows_b", "detail"])
        writer.writeheader()
        for c in comparisons:
            writer.writerow(asdict(c))

    (out_dir / "summary.md").write_text(_summary(settings, executions, comparisons))
    return out_dir


def _median(values: list[float]) -> float | None:
    return statistics.median(values) if values else None


def _summary(settings: Settings, executions: list[Execution], comparisons: list[Comparison]) -> str:
    quality = {c.query_id: c for c in comparisons}
    lines = [
        f"# TPC-H {settings.tpch_scale} ({settings.table_format}): Athena v3 vs DuckDB",
        "",
        f"- Database: `{settings.database}`, iterations: {settings.iterations}",
        f"- Workgroups: v3 = `{settings.workgroup_v3}`, DuckDB = `{settings.workgroup_duckdb}`",
        f"- Times are medians of successful runs. Cost is an estimate at "
        f"${settings.price_per_tb_v3}/TB scanned (v3) and ${settings.price_per_dpu_hour_duckdb}/DPU-hour (DuckDB).",
        "",
        "| Query | v3 total s | DuckDB total s | Speedup | v3 GB | DuckDB GB | v3 $ | DuckDB $ | Failures v3/DuckDB | Result check |",
        "|---|---:|---:|---:|---:|---:|---:|---:|---|---|",
    ]

    totals = {ENGINE_V3: [0.0, 0.0], ENGINE_DUCKDB: [0.0, 0.0]}  # engine -> [seconds, dollars]
    for query_id in sorted({e.query_id for e in executions}):
        cells = {}
        for engine in (ENGINE_V3, ENGINE_DUCKDB):
            runs = [e.run for e in executions if e.query_id == query_id and e.engine == engine]
            ok = [r for r in runs if r.succeeded]
            seconds = _median([r.total_ms / 1000 for r in ok])
            gb = _median([(r.bytes_scanned or 0) / 1e9 for r in ok])
            cost = _median([run_cost(engine, r.bytes_scanned, r.dpu_ms, settings) for r in ok])
            cells[engine] = (seconds, gb, cost, len(runs) - len(ok))
            if seconds is not None:
                totals[engine][0] += seconds
                totals[engine][1] += cost

        v3, dk = cells[ENGINE_V3], cells[ENGINE_DUCKDB]
        speedup = f"{v3[0] / dk[0]:.2f}x" if v3[0] and dk[0] else "-"
        check = quality[query_id]
        check_text = check.status if check.status == "MATCH" else f"{check.status}: {check.detail}"
        lines.append(
            f"| {query_id} | {_fmt(v3[0])} | {_fmt(dk[0])} | {speedup} | {_fmt(v3[1], 3)} | {_fmt(dk[1], 3)} "
            f"| {_fmt(v3[2], 5)} | {_fmt(dk[2], 5)} | {v3[3]}/{dk[3]} | {check_text} |"
        )

    matches = sum(c.status == "MATCH" for c in comparisons)
    lines += [
        "",
        f"**Sum of medians:** v3 {totals[ENGINE_V3][0]:.1f}s / ${totals[ENGINE_V3][1]:.4f}, "
        f"DuckDB {totals[ENGINE_DUCKDB][0]:.1f}s / ${totals[ENGINE_DUCKDB][1]:.4f} "
        "(only queries that succeeded count toward each engine's total).",
        "",
        f"**Result check:** {matches}/{len(comparisons)} queries returned the same answer on both engines.",
        "",
    ]
    return "\n".join(lines)


def _fmt(value: float | None, digits: int = 2) -> str:
    return "-" if value is None else f"{value:.{digits}f}"
