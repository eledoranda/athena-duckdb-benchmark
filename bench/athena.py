"""Run one Athena query, wait for it, and collect its statistics and rows."""

import time
from dataclasses import dataclass, field

TERMINAL_STATES = {"SUCCEEDED", "FAILED", "CANCELLED"}


@dataclass
class QueryRun:
    """Outcome of one query execution."""

    query_execution_id: str
    state: str
    error: str = ""
    engine_version: str = ""
    total_ms: int | None = None
    engine_ms: int | None = None
    queue_ms: int | None = None
    planning_ms: int | None = None
    bytes_scanned: int | None = None
    dpu_count: float | None = None
    dpu_ms: int | None = None  # DPU-milliseconds consumed; what the DuckDB engine bills
    columns: list[str] = field(default_factory=list)
    rows: list[list[str | None]] = field(default_factory=list)

    @property
    def succeeded(self) -> bool:
        return self.state == "SUCCEEDED"


def run_query(
    athena,
    sql: str,
    workgroup: str,
    database: str | None = None,
    fetch_rows: bool = False,
    max_rows: int = 100_000,
    poll_seconds: float = 1.0,
) -> QueryRun:
    """Start a query, poll until it finishes, return stats (and rows if asked).

    Result reuse is explicitly disabled so every run does real work.
    """
    params = {
        "QueryString": sql,
        "WorkGroup": workgroup,
        "ResultReuseConfiguration": {"ResultReuseByAgeConfiguration": {"Enabled": False}},
    }
    if database:
        params["QueryExecutionContext"] = {"Database": database}

    qid = athena.start_query_execution(**params)["QueryExecutionId"]

    while True:
        execution = athena.get_query_execution(QueryExecutionId=qid)["QueryExecution"]
        state = execution["Status"]["State"]
        if state in TERMINAL_STATES:
            break
        time.sleep(poll_seconds)

    stats = execution.get("Statistics", {})
    run = QueryRun(
        query_execution_id=qid,
        state=state,
        error=execution["Status"].get("StateChangeReason", "") if state != "SUCCEEDED" else "",
        engine_version=execution.get("EngineVersion", {}).get("EffectiveEngineVersion", ""),
        total_ms=stats.get("TotalExecutionTimeInMillis"),
        engine_ms=stats.get("EngineExecutionTimeInMillis"),
        queue_ms=stats.get("QueryQueueTimeInMillis"),
        planning_ms=stats.get("QueryPlanningTimeInMillis"),
        bytes_scanned=stats.get("DataScannedInBytes"),
        dpu_count=stats.get("DpuCount"),
        dpu_ms=stats.get("DpuConsumedInMillis"),
    )

    if run.succeeded and fetch_rows:
        run.columns, run.rows = fetch_results(athena, qid, max_rows)
    return run


def run_or_raise(athena, sql: str, workgroup: str, database: str | None = None) -> QueryRun:
    """Run a setup/DDL statement and raise if it fails."""
    run = run_query(athena, sql, workgroup, database)
    if not run.succeeded:
        raise RuntimeError(f"Query {run.query_execution_id} {run.state}: {run.error}\n{sql}")
    return run


def fetch_results(athena, qid: str, max_rows: int) -> tuple[list[str], list[list[str | None]]]:
    """Page through GetQueryResults. Values come back as strings (None for NULL).

    For SELECT queries the first returned row repeats the column names; it is dropped.
    """
    paginator = athena.get_paginator("get_query_results")
    columns: list[str] = []
    rows: list[list[str | None]] = []
    first_page = True

    for page in paginator.paginate(QueryExecutionId=qid, PaginationConfig={"PageSize": 1000}):
        result_set = page["ResultSet"]
        if first_page:
            columns = [c["Name"] for c in result_set["ResultSetMetadata"]["ColumnInfo"]]
        page_rows = [[d.get("VarCharValue") for d in r["Data"]] for r in result_set["Rows"]]
        if first_page and page_rows and page_rows[0] == columns:
            page_rows = page_rows[1:]
        first_page = False
        rows.extend(page_rows)
        if len(rows) >= max_rows:
            return columns, rows[:max_rows]
    return columns, rows
