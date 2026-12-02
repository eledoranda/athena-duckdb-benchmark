"""Run every TPC-H query on both workgroups and collect timings and result sets."""

from dataclasses import dataclass

from bench import aws
from botocore.exceptions import BotoCoreError, ClientError

from bench.athena import QueryRun, run_query
from bench.billing import fetch_dpu
from bench.config import ENGINE_DUCKDB, ENGINE_V3, QUERIES_DIR, Settings
from bench.quality import Comparison, compare


@dataclass
class Execution:
    """One row of executions.csv."""

    query_id: str
    engine: str
    workgroup: str
    iteration: int
    run: QueryRun


def load_queries(selected: list[str]) -> dict[str, str]:
    """query id (file stem, e.g. 'q01') -> SQL text, sorted by id."""
    queries = {p.stem: p.read_text().strip().rstrip(";") for p in sorted(QUERIES_DIR.glob("*.sql"))}
    if selected:
        missing = set(selected) - set(queries)
        if missing:
            raise ValueError(f"Unknown query ids: {sorted(missing)}")
        queries = {q: queries[q] for q in selected}
    return queries


def run(settings: Settings) -> tuple[list[Execution], list[Comparison]]:
    athena = aws.client(settings, "athena")
    queries = load_queries(settings.queries)
    workgroups = settings.workgroups
    print(f"Running {len(queries)} queries x {settings.iterations} iterations on "
          f"{workgroups[ENGINE_V3]} and {workgroups[ENGINE_DUCKDB]} (database {settings.database})")

    executions: list[Execution] = []
    first_rows: dict[tuple[str, str], list] = {}  # (query, engine) -> rows of first successful run

    for iteration in range(1, settings.iterations + 1):
        # Alternate which engine goes first, so neither always benefits from warm S3/metadata caches.
        order = [ENGINE_V3, ENGINE_DUCKDB] if iteration % 2 else [ENGINE_DUCKDB, ENGINE_V3]
        for query_id, sql in queries.items():
            for engine in order:
                need_rows = (query_id, engine) not in first_rows
                try:
                    result = run_query(athena, sql, workgroups[engine], settings.database, fetch_rows=need_rows)
                except (BotoCoreError, ClientError) as e:  # record and keep going; one API error must not end the run
                    result = QueryRun(query_execution_id="", state="ERROR", error=str(e))
                executions.append(Execution(query_id, engine, workgroups[engine], iteration, result))
                if result.succeeded and need_rows:
                    first_rows[(query_id, engine)] = result.rows
                _print_progress(query_id, engine, iteration, result)

    # DPU figures (what the DuckDB engine bills) often arrive after SUCCEEDED, so fetch them again now.
    try:
        figures = fetch_dpu(athena, [e.run.query_execution_id for e in executions if e.engine == ENGINE_DUCKDB])
        for e in executions:
            if e.run.query_execution_id in figures:
                e.run.dpu_count, e.run.dpu_ms = figures[e.run.query_execution_id]
    except (BotoCoreError, ClientError) as err:
        print(f"Could not fetch DPU figures: {err}")

    comparisons = [
        compare(q, first_rows.get((q, ENGINE_V3)), first_rows.get((q, ENGINE_DUCKDB))) for q in queries
    ]
    return executions, comparisons


def _print_progress(query_id: str, engine: str, iteration: int, r: QueryRun) -> None:
    if r.succeeded:
        print(f"  it{iteration} {query_id} {engine:<9} {r.total_ms / 1000:7.2f}s "
              f"{(r.bytes_scanned or 0) / 1e9:8.3f} GB", flush=True)
    else:
        print(f"  it{iteration} {query_id} {engine:<9} {r.state}: {r.error[:150]}", flush=True)
