"""Fetch the compute figures the DuckDB engine bills on, after the queries have finished.

Athena often fills in DpuCount and DpuConsumedInMillis a little after a query reaches SUCCEEDED,
so they are fetched again in batches and cached per report as reports/<timestamp>/billing.csv.
"""

import csv
from pathlib import Path

BILLING_FIELDS = ["query_execution_id", "dpu_count", "dpu_ms"]


def fetch_dpu(athena, query_ids: list[str]) -> dict[str, tuple[float | None, int | None]]:
    """query id -> (DpuCount, DpuConsumedInMillis), via BatchGetQueryExecution (50 ids per call)."""
    out: dict[str, tuple[float | None, int | None]] = {}
    ids = [q for q in query_ids if q]
    for i in range(0, len(ids), 50):
        for e in athena.batch_get_query_execution(QueryExecutionIds=ids[i:i + 50])["QueryExecutions"]:
            stats = e.get("Statistics", {})
            out[e["QueryExecutionId"]] = (stats.get("DpuCount"), stats.get("DpuConsumedInMillis"))
    return out


def load_or_fetch(report_dir: Path, athena_client_factory) -> dict[str, tuple[float | None, int | None]]:
    """Cached billing figures for one report folder; fetched from Athena on first use.

    athena_client_factory is called only when the cache is missing, so building the dashboard from
    cached reports needs no AWS access.
    """
    cache = report_dir / "billing.csv"
    if cache.exists():
        with open(cache) as f:
            return {
                r["query_execution_id"]: (float(r["dpu_count"]) if r["dpu_count"] else None,
                                          int(r["dpu_ms"]) if r["dpu_ms"] else None)
                for r in csv.DictReader(f)
            }
    with open(report_dir / "executions.csv") as f:
        ids = [r["query_execution_id"] for r in csv.DictReader(f) if r["engine"] == "duckdb"]
    figures = fetch_dpu(athena_client_factory(), ids)
    with open(cache, "w", newline="") as f:
        writer = csv.writer(f)
        writer.writerow(BILLING_FIELDS)
        for qid, (count, ms) in figures.items():
            writer.writerow([qid, "" if count is None else count, "" if ms is None else ms])
    return figures
