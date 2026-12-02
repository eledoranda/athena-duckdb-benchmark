"""Build a single-file HTML dashboard (use case + results) from the benchmark reports.

Sources, per TPC-H scale:
- the most complete finished run in reports/<timestamp>/ (executions.csv, quality.csv, summary.md);
- otherwise the progress log logs/run-<scale>.log of a run still in progress (shown as partial).

The output is docs/index.html, a single static page that GitHub Pages serves as-is. It has no scripts
besides a few lines for tabs; fonts load from Google Fonts and fall back to system fonts offline.
"""

import csv
import html
import json
import math
import re
import statistics
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path

from bench.config import ENGINE_DUCKDB, ENGINE_V3, PROJECT_ROOT, QUERIES_DIR, REPORTS_DIR, TPCH_SCALES, load_settings
from bench import aws, billing
from bench.report import compute_cost, estimated_cost

LOGS_DIR = PROJECT_ROOT / "logs"
ANNOUNCEMENT = "https://aws.amazon.com/about-aws/whats-new/2026/12/amazon-athena-now-powered-by-duckdb/"
DML_TIMEOUT_S = 1800  # Athena's default DML timeout; a timed-out v3 run took at least this long
SCAN_ANOMALY = 2.0  # flag DuckDB scan figures more than 2x away from v3's for the same query



# --- loading ------------------------------------------------------------------------------


@dataclass
class Run:
    scale: str
    source: str  # report folder or log file name
    partial: bool
    executions: list[dict]  # query_id, engine, iteration, state, error, total_s, gb, usd
    quality: dict[str, dict] = field(default_factory=dict)  # query_id -> row of quality.csv


def _run_usd(engine: str, bytes_scanned: int | None, dpu_ms: int | None, succeeded: bool) -> float | None:
    """Cost of one run under its engine's pricing. Failed queries are not billed on v3."""
    if not succeeded:
        return 0.0 if engine == ENGINE_V3 else None
    st = load_settings()
    if engine == ENGINE_DUCKDB:
        return compute_cost(dpu_ms, st.price_per_dpu_hour_duckdb) if dpu_ms is not None else None
    return estimated_cost(bytes_scanned, st.price_per_tb_v3)


def _report_runs() -> list[Run]:
    runs = []
    for folder in sorted(p for p in REPORTS_DIR.glob("*/") if (p / "executions.csv").exists()):
        header = (folder / "summary.md").read_text().splitlines()[0]
        match = re.search(r"TPC-H (\S+) ", header)
        if not match:
            continue
        try:  # DuckDB compute figures, cached in billing.csv after the first fetch
            dpu = billing.load_or_fetch(folder, lambda: aws.client(load_settings(), "athena"))
        except Exception as e:  # no AWS access: costs for DuckDB stay unknown
            print(f"[dashboard] no DPU figures for {folder.name}: {e}")
            dpu = {}
        executions = []
        with open(folder / "executions.csv") as f:
            for r in csv.DictReader(f):
                ok = r["state"] == "SUCCEEDED"
                dpu_ms = dpu.get(r["query_execution_id"], (None, None))[1]
                if dpu_ms is None and r.get("dpu_ms"):
                    dpu_ms = int(r["dpu_ms"])
                executions.append({
                    "query_id": r["query_id"], "engine": r["engine"], "iteration": int(r["iteration"]),
                    "state": r["state"], "error": r["error"],
                    "total_s": int(r["total_ms"]) / 1000 if r["total_ms"] else None,
                    "gb": int(r["bytes_scanned"]) / 1e9 if r["bytes_scanned"] else None,
                    "usd": _run_usd(r["engine"], int(r["bytes_scanned"]) if r["bytes_scanned"] else None, dpu_ms, ok),
                })
        with open(folder / "quality.csv") as f:
            quality = {r["query_id"]: r for r in csv.DictReader(f)}
        runs.append(Run(match.group(1), folder.name, False, executions, quality))
    return runs


_LOG_LINE = re.compile(r"^  it(\d+) (q\d+) (\S+)\s+(?:([\d.]+)s\s+([\d.]+) GB|(\w+): (.*))$")


def _log_run(scale: str) -> Run | None:
    path = LOGS_DIR / f"run-{scale}.log"
    if not path.exists():
        return None
    executions = []
    for line in path.read_text().splitlines():
        m = _LOG_LINE.match(line)
        if not m:
            continue
        ok = m.group(4) is not None
        executions.append({
            "query_id": m.group(2), "engine": m.group(3), "iteration": int(m.group(1)),
            "state": "SUCCEEDED" if ok else m.group(6), "error": "" if ok else m.group(7),
            "total_s": float(m.group(4)) if ok else None, "gb": float(m.group(5)) if ok else None,
            # the log has no DPU figures, so DuckDB cost is unknown until the report is written
            "usd": _run_usd(m.group(3), int(float(m.group(5)) * 1e9), None, ok) if ok else None,
        })
    return Run(scale, path.name, True, executions) if executions else None


def load_runs() -> list[Run]:
    """One run per scale: the finished report with the most executions, else the progress log."""
    best: dict[str, Run] = {}
    for run in _report_runs():
        if run.scale not in best or len(run.executions) > len(best[run.scale].executions):
            best[run.scale] = run
    for scale in TPCH_SCALES:
        if scale not in best and (run := _log_run(scale)):
            best[scale] = run
    return [best[s] for s in TPCH_SCALES if s in best]


# --- metrics ------------------------------------------------------------------------------


@dataclass
class QueryStats:
    query_id: str
    median_s: dict[str, float | None]
    median_gb: dict[str, float | None]
    median_usd: dict[str, float | None]
    failures: dict[str, list[str]]
    runs: dict[str, int]

    @property
    def v3_timed_out(self) -> bool:
        return self.median_s[ENGINE_V3] is None and any("timeout" in e.lower() for e in self.failures[ENGINE_V3])

    @property
    def speedup(self) -> float | None:
        """v3 time / DuckDB time; for a v3 timeout, the lower bound DML_TIMEOUT_S / DuckDB time."""
        v3, duck = self.median_s[ENGINE_V3], self.median_s[ENGINE_DUCKDB]
        if duck and v3:
            return v3 / duck
        if duck and self.v3_timed_out:
            return DML_TIMEOUT_S / duck
        return None

    @property
    def cost_saving(self) -> float | None:
        """1 - DuckDB cost / v3 cost, from per-query medians."""
        v3, duck = self.median_usd[ENGINE_V3], self.median_usd[ENGINE_DUCKDB]
        return 1 - duck / v3 if v3 and duck is not None else None

    @property
    def scan_ratio(self) -> float | None:
        v3, duck = self.median_gb[ENGINE_V3], self.median_gb[ENGINE_DUCKDB]
        return duck / v3 if v3 and duck is not None else None


def query_stats(run: Run) -> list[QueryStats]:
    stats = []
    for q in sorted({e["query_id"] for e in run.executions}):
        median_s, median_gb, median_usd, failures, counts = {}, {}, {}, {}, {}
        for engine in (ENGINE_V3, ENGINE_DUCKDB):
            rows = [e for e in run.executions if e["query_id"] == q and e["engine"] == engine]
            ok = [e for e in rows if e["state"] == "SUCCEEDED"]
            median_s[engine] = statistics.median(e["total_s"] for e in ok) if ok else None
            median_gb[engine] = statistics.median(e["gb"] for e in ok) if ok else None
            costs = [e["usd"] for e in ok if e.get("usd") is not None]
            median_usd[engine] = statistics.median(costs) if costs and len(costs) == len(ok) else None
            failures[engine] = [f'{e["state"]}: {e["error"]}' for e in rows if e["state"] != "SUCCEEDED"]
            counts[engine] = len(rows)
        stats.append(QueryStats(q, median_s, median_gb, median_usd, failures, counts))
    return stats


@dataclass
class ScaleSummary:
    @property
    def cost_saving(self) -> float | None:
        v3, duck = self.total_usd[ENGINE_V3], self.total_usd[ENGINE_DUCKDB]
        return 1 - duck / v3 if v3 and duck is not None else None

    run: Run
    queries: list[QueryStats]
    iterations_done: int
    total_s: dict[str, float]  # over queries where both engines succeeded
    total_ratio: float | None
    total_usd: dict[str, float | None]  # sum of per-query median costs, same queries as total_s
    median_speedup: float | None
    duck_wins: int
    compared: int
    v3_timeouts: list[str]
    duck_failures: list[str]
    scan_anomalies: list[QueryStats]
    matches: int | None
    quality_rows: int


def summarise(run: Run) -> ScaleSummary:
    queries = query_stats(run)
    both = [q for q in queries if q.median_s[ENGINE_V3] and q.median_s[ENGINE_DUCKDB]]
    totals = {e: sum(q.median_s[e] for q in both) for e in (ENGINE_V3, ENGINE_DUCKDB)}
    speedups = [q.speedup for q in queries if q.speedup]
    n_queries = len(queries)
    iterations_done = max(
        (i for i in {e["iteration"] for e in run.executions}
         if sum(e["iteration"] == i for e in run.executions) == 2 * n_queries),
        default=0,
    )
    matches = sum(r["status"] == "MATCH" for r in run.quality.values()) if run.quality else None
    return ScaleSummary(
        run=run,
        queries=queries,
        iterations_done=iterations_done,
        total_s=totals,
        total_ratio=totals[ENGINE_V3] / totals[ENGINE_DUCKDB] if totals[ENGINE_DUCKDB] else None,
        total_usd={e: (sum(q.median_usd[e] for q in both) if all(q.median_usd[e] is not None for q in both) else None)
                   for e in (ENGINE_V3, ENGINE_DUCKDB)},
        median_speedup=statistics.median(speedups) if speedups else None,
        duck_wins=sum(s > 1 for s in speedups),
        compared=len(speedups),
        v3_timeouts=[q.query_id for q in queries if q.v3_timed_out],
        duck_failures=[q.query_id for q in queries if q.failures[ENGINE_DUCKDB]],
        scan_anomalies=[q for q in queries if q.scan_ratio is not None
                        and not (1 / SCAN_ANOMALY <= q.scan_ratio <= SCAN_ANOMALY)],
        matches=matches,
        quality_rows=len(run.quality),
    )


# --- style ------------------------------------------------------------------------------
# Neutral graphite surfaces. Colour belongs to the engines only: DuckDB yellow, Athena v3 pastel orange.

ACCENT = "#fff100"  # DuckDB yellow, from duckdb.org
ATHENA = "#f4b183"  # pastel orange for Athena v3
SLOWER = ATHENA  # bars where Athena v3 wins
V3_BAR = ATHENA
DUCK_BAR = ACCENT

INFO_ICON = ('<svg width="14" height="14" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.5" '
             'aria-hidden="true"><circle cx="12" cy="12" r="10"/><path d="M12 16v-4M12 8h.01"/></svg>')


def _chip(text: str) -> str:
    return f'<span class="chip">{INFO_ICON}{html.escape(text)}</span>'


# --- SVG charts ---------------------------------------------------------------------------


def _x(value: float, lo: float, hi: float, x0: float, width: float) -> float:
    """Position on a log axis."""
    value = min(max(value, lo), hi)
    return x0 + (math.log(value) - math.log(lo)) / (math.log(hi) - math.log(lo)) * width


def scaling_chart(summaries: list[ScaleSummary]) -> str:
    """Main chart: speedup (log axis) against data size.

    Grey lines are single queries, the yellow line is all queries together. At the largest size a hollow
    yellow dot marks the headline figure without queries that timed out.
    """
    w, h, left, right, top, bottom = 1200, 440, 120, 190, 28, 56
    lo, hi = 1 / 4, 32
    n = len(summaries)
    xs = [left + i * (w - left - right) / max(n - 1, 1) for i in range(n)]

    def y(v: float) -> float:
        v = min(max(v, lo), hi)
        return top + (1 - (math.log(v) - math.log(lo)) / (math.log(hi) - math.log(lo))) * (h - top - bottom)

    parts = [f'<svg viewBox="0 0 {w} {h}" class="chart main" role="img" aria-label="DuckDB speedup over Athena v3 by data size">']
    # faster / slower bands
    for tick in (0.25, 0.5, 1, 2, 4, 8, 16, 32):
        cls = "base" if tick == 1 else "grid"
        parts.append(f'<line x1="{left}" y1="{y(tick):.1f}" x2="{w - right}" y2="{y(tick):.1f}" class="{cls}"/>'
                     f'<text x="{left - 12}" y="{y(tick) + 4:.1f}" class="tick" text-anchor="end">{tick:g}x</text>')
    parts.append(f'<text x="{left + 12}" y="{top + 20}" class="zone" style="fill:var(--duck)">↑ DuckDB faster</text>'
                 f'<text x="{left + 12}" y="{h - bottom - 10}" class="zone" style="fill:var(--athena)">↓ Athena v3 faster</text>')
    mid_y = (top + h - bottom) / 2
    parts.append(f'<text transform="translate(28 {mid_y:.0f}) rotate(-90)" class="axis-title" text-anchor="middle">'
                 'Speedup, v3 time ÷ DuckDB time (log scale)</text>')
    for x, s in zip(xs, summaries):
        label = s.run.scale + (" (partial)" if s.run.partial else "")
        parts.append(f'<text x="{x:.1f}" y="{h - 24}" class="axis" text-anchor="middle">{label}</text>')
    parts.append(f'<text x="{(left + w - right) / 2:.0f}" y="{h - 4}" class="axis-title" text-anchor="middle">Data size</text>')

    by_query: dict[str, list[float | None]] = {}
    for i, s in enumerate(summaries):
        for q in s.queries:
            by_query.setdefault(q.query_id, [None] * n)[i] = q.speedup
    for qid, values in sorted(by_query.items()):
        pts = [(xs[i], y(v)) for i, v in enumerate(values) if v]
        if len(pts) > 1:
            d = " ".join(f"{'M' if j == 0 else 'L'}{px:.1f},{py:.1f}" for j, (px, py) in enumerate(pts))
            parts.append(f'<path d="{d}" class="qline"><title>{qid}</title></path>')

    # right-hand labels: top and bottom queries at the largest size, then the suite
    last = sorted(((qid, v[-1]) for qid, v in by_query.items() if v[-1]), key=lambda t: t[1])
    labels = [(y(v), f"{qid} {v:.1f}x", "qlabel") for qid, v in last[-3:] + last[:2]]
    largest = summaries[-1]
    if largest.total_ratio:
        labels.append((y(largest.total_ratio), f"All queries {largest.total_ratio:.2f}x", "suite"))
    hl = headline(largest)
    if hl["excluded"] and hl["speedup"]:
        labels.append((y(hl["speedup"]), f"Without {', '.join(hl['excluded'])} {hl['speedup']:.2f}x", "suite-alt"))
    placed: list[float] = []
    for ly, text, cls in sorted(labels):
        ly += 4
        while any(abs(ly - p) < 16 for p in placed):
            ly += 16
        placed.append(ly)
        parts.append(f'<text x="{xs[-1] + 14:.1f}" y="{ly:.1f}" class="{cls}">{text}</text>')

    # the suite line, in the accent
    pts = [(xs[i], y(s.total_ratio), s) for i, s in enumerate(summaries) if s.total_ratio]
    d = " ".join(f"{'M' if j == 0 else 'L'}{px:.1f},{py:.1f}" for j, (px, py, _) in enumerate(pts))
    parts.append(f'<path d="{d}" class="total"/>')
    for px, py, s in pts:
        parts.append(f'<circle cx="{px:.1f}" cy="{py:.1f}" r="6" class="dot"/>')
        if s is not largest:
            above = s.total_ratio >= 1
            ty = py - 16 if above else py + 26
            parts.append(f'<text x="{px:.1f}" y="{ty:.1f}" class="value-pill" text-anchor="middle">{s.total_ratio:.2f}x</text>')
    if hl["excluded"] and hl["speedup"]:
        parts.append(f'<circle cx="{xs[-1]:.1f}" cy="{y(hl["speedup"]):.1f}" r="6" class="dot-alt"/>')
    parts.append("</svg>")
    return "".join(parts)


def speedup_chart(queries: list[QueryStats]) -> str:
    """Horizontal bars on a log axis centred at 1x: right = DuckDB faster, left = slower."""
    lo, hi, x0, width, row = 1 / 4, 32, 64, 960, 28
    height = row * len(queries) + 48
    center = _x(1, lo, hi, x0, width)
    parts = [f'<svg viewBox="0 0 1200 {height}" class="chart" role="img" aria-label="Speedup per query">']
    for tick in (0.25, 0.5, 1, 2, 4, 8, 16, 32):
        x = _x(tick, lo, hi, x0, width)
        parts.append(f'<line x1="{x:.1f}" y1="20" x2="{x:.1f}" y2="{height - 24}" class="{"base" if tick == 1 else "grid"}"/>'
                     f'<text x="{x:.1f}" y="{height - 6}" class="tick" text-anchor="middle">{tick:g}x</text>')
    parts.append(f'<text x="{center - 8:.1f}" y="12" class="tick" text-anchor="end" style="fill:var(--athena)">Athena v3 faster</text>'
                 f'<text x="{center + 8:.1f}" y="12" class="tick" style="fill:var(--duck)">DuckDB faster</text>')
    for i, q in enumerate(queries):
        y = 22 + i * row
        parts.append(f'<text x="{x0 - 12}" y="{y + 17}" class="label" text-anchor="end">{q.query_id}</text>')
        s = q.speedup
        if s is None:
            parts.append(f'<text x="{center + 8:.1f}" y="{y + 17}" class="tick">no comparison, a run failed</text>')
            continue
        x = _x(s, lo, hi, x0, width)
        left, w = (center, x - center) if s >= 1 else (x, center - x)
        fill = ACCENT if s >= 1 else SLOWER
        extra = ' fill-opacity="0.35" stroke="%s" stroke-dasharray="4 3"' % ACCENT if q.v3_timed_out else ""
        text = f">{s:.0f}x, v3 timed out" if q.v3_timed_out else f"{s:.2f}x"
        tx, anchor = (x + 8, "start") if s >= 1 else (x - 8, "end")
        parts.append(f'<rect x="{left:.1f}" y="{y + 6}" width="{max(w, 1.5):.1f}" height="{row - 12}" fill="{fill}"{extra}/>'
                     f'<text x="{tx:.1f}" y="{y + 17}" class="value" text-anchor="{anchor}">{text}</text>')
    parts.append("</svg>")
    return "".join(parts)


def scan_chart(queries: list[QueryStats]) -> str:
    """Paired bars (log GB axis) of reported data scanned, with suspect DuckDB figures marked."""
    lo, hi, x0, width, row = 0.01, 10_000, 64, 900, 30
    height = row * len(queries) + 36
    parts = [f'<svg viewBox="0 0 1200 {height}" class="chart" role="img" aria-label="Reported data scanned">']
    for tick in (0.01, 0.1, 1, 10, 100, 1000, 10000):
        x = _x(tick, lo, hi, x0, width)
        parts.append(f'<line x1="{x:.1f}" y1="6" x2="{x:.1f}" y2="{height - 24}" class="grid"/>'
                     f'<text x="{x:.1f}" y="{height - 6}" class="tick" text-anchor="middle">{tick:g} GB</text>')
    for i, q in enumerate(queries):
        y = 8 + i * row
        parts.append(f'<text x="{x0 - 12}" y="{y + 17}" class="label" text-anchor="end">{q.query_id}</text>')
        for j, (engine, color) in enumerate(((ENGINE_V3, V3_BAR), (ENGINE_DUCKDB, DUCK_BAR))):
            gb = q.median_gb[engine]
            if gb is None:
                continue
            w = _x(max(gb, lo), lo, hi, x0, width) - x0
            parts.append(f'<rect x="{x0}" y="{y + 4 + j * 11}" width="{max(w, 1.5):.1f}" height="9" fill="{color}"/>')
        r = q.scan_ratio
        if r is not None and not (1 / SCAN_ANOMALY <= r <= SCAN_ANOMALY):
            parts.append(f'<text x="{x0 + width + 16}" y="{y + 17}" class="suspect">DuckDB reports {r:.2g}x of v3</text>')
    parts.append("</svg>")
    return "".join(parts)


# --- query explanations -------------------------------------------------------------------

TPCH_TABLE_NAMES = ("lineitem", "orders", "customer", "part", "partsupp", "supplier", "nation", "region")

# (label, regex on the SQL without comments, case-insensitive)
SQL_FEATURES = [
    ("CTE", r"^\s*with\b"),
    ("correlated / scalar subquery", r"[(<>=]\s*\(\s*select\b"),
    ("IN subquery", r"\bin\s*\(\s*select\b"),
    ("EXISTS", r"(?<!not )\bexists\s*\("),
    ("NOT EXISTS", r"\bnot\s+exists\b"),
    ("outer join", r"\bleft\s+outer\s+join\b"),
    ("COUNT DISTINCT", r"count\s*\(\s*distinct\b"),
    ("CASE", r"\bcase\s+when\b"),
    ("LIKE", r"\blike\b"),
    ("HAVING", r"\bhaving\b"),
    ("top-N (LIMIT)", r"\blimit\s+\d+"),
]


@dataclass
class QueryDoc:
    query_id: str
    title: str
    description: str
    tables: list[str]
    features: list[str]
    sql: str


def load_query_docs() -> list[QueryDoc]:
    """Title and description come from the leading comment lines of each queries/tpch/*.sql file;
    tables and SQL features are read from the SQL itself."""
    docs = []
    for path in sorted(QUERIES_DIR.glob("*.sql")):
        text = path.read_text().strip()
        lines = text.splitlines()
        comments = []
        while lines and lines[0].startswith("--"):
            comments.append(lines.pop(0)[2:].strip())
        sql = "\n".join(lines).strip()
        title = re.sub(r"^TPC-H Q\d+:\s*", "", comments[0]) if comments else path.stem
        lowered = sql.lower()
        no_literals = re.sub(r"'[^']*'", "''", lowered)  # so '%Customer%Complaints%' is not a table
        tables = [t for t in TPCH_TABLE_NAMES if re.search(rf"\b{t}\b", no_literals)]
        features = [label for label, rx in SQL_FEATURES if re.search(rx, lowered, re.MULTILINE)]
        docs.append(QueryDoc(path.stem, title, " ".join(comments[1:]), tables, features, sql))
    return docs





# --- what each test cost ------------------------------------------------------------------

_CTAS_LINE = re.compile(r"^\[ctas\] [a-z]+: [\d.]+s, scanned ([\d.]+) GB$")


def setup_scan_gb(scale: str) -> float | None:
    """GB scanned by the CTAS/INSERT statements that loaded the tables, from logs/run-<scale>.log."""
    path = LOGS_DIR / f"run-{scale}.log"
    if not path.exists():
        return None
    gbs = [float(m.group(1)) for line in path.read_text().splitlines() if (m := _CTAS_LINE.match(line))]
    return sum(gbs) if gbs else None


@dataclass
class CostRow:
    summary: ScaleSummary
    setup_gb: float | None
    setup_usd: float | None
    usd: dict[str, float]  # engine -> cost of all its successful benchmark runs
    usage: dict[str, str]  # engine -> what was billed, e.g. "0.47 TB" or "2.4 DPU-hours"
    runs: dict[str, int]
    unknown: dict[str, int]  # successful runs with no cost figure (DuckDB runs read from a progress log)


def cost_rows(summaries: list[ScaleSummary]) -> list[CostRow]:
    """Spend per data size: setup plus every benchmark run, each engine under its own pricing."""
    st = load_settings()
    rows = []
    for s in summaries:
        setup_gb = setup_scan_gb(s.run.scale)
        usd, usage, runs, unknown = {}, {}, {}, {}
        for engine in (ENGINE_V3, ENGINE_DUCKDB):
            ex = [e for e in s.run.executions if e["engine"] == engine]
            ok = [e for e in ex if e["state"] == "SUCCEEDED"]
            known = [e["usd"] for e in ok if e.get("usd") is not None]
            usd[engine] = sum(known)
            runs[engine] = len(ex)
            unknown[engine] = len(ok) - len(known)
            if engine == ENGINE_V3:
                usage[engine] = f"{sum(e['gb'] or 0 for e in ok) * 1e9 / 1024**4:,.2f} TB scanned"
            else:
                usage[engine] = f"{usd[engine] / st.price_per_dpu_hour_duckdb:,.1f} DPU-hours"
        setup_usd = estimated_cost(int(setup_gb * 1e9), st.price_per_tb_v3) if setup_gb is not None else None
        rows.append(CostRow(s, setup_gb, setup_usd, usd, usage, runs, unknown))
    return rows


def _cost_section(summaries: list[ScaleSummary]) -> str:
    st = load_settings()
    body, grand = [], 0.0
    for r in cost_rows(summaries):
        s = r.summary
        total = (r.setup_usd or 0) + r.usd[ENGINE_V3] + r.usd[ENGINE_DUCKDB]
        grand += total
        notes = []
        if r.setup_gb is None:
            notes.append("setup not logged")
        if r.unknown[ENGINE_DUCKDB]:
            notes.append(f"DuckDB cost for {r.unknown[ENGINE_DUCKDB]} runs not yet known")
        saving = s.cost_saving
        saving_cell = "–" if saving is None else f"{saving:.0%} cheaper" if saving >= 0 else f"{-saving:.0%} dearer"
        setup = "–" if r.setup_usd is None else f"${r.setup_usd:,.2f}"
        setup_gb = "" if r.setup_gb is None else f"<div class='note'>{r.setup_gb:,.0f} GB scanned</div>"
        body.append(
            f"<tr><td class='size'>{s.run.scale}{' ' + _chip('Partial') if s.run.partial else ''}</td>"
            f"<td class='num {'cheaper' if (saving or 0) > 0 else 'dearer'}'>{saving_cell}</td>"
            f"<td class='num'>{setup}{setup_gb}</td>"
            f"<td class='num'>${r.usd[ENGINE_V3]:,.2f}<div class='note'>{r.usage[ENGINE_V3]}, {r.runs[ENGINE_V3]} runs</div></td>"
            f"<td class='num'>${r.usd[ENGINE_DUCKDB]:,.2f}<div class='note'>{r.usage[ENGINE_DUCKDB]}, {r.runs[ENGINE_DUCKDB]} runs</div></td>"
            f"<td class='num'>${total:,.2f}</td><td class='muted'>{html.escape('; '.join(notes)) or 'None'}</td></tr>"
        )
    return (
        "<section><h2>What each test cost</h2>"
        f"<div class='banner'>{_chip('Preview')} The DuckDB engine is in preview. Its price, "
        f"${st.price_per_dpu_hour_duckdb:g} per DPU-hour, is the preview price published on the Athena pricing page "
        "and can change at general availability. Engine v3 prices are generally available</div>"
        "<p class='lede wide'>Costs are calculated, not taken from a bill: each run is priced under its engine's pricing from the "
        "<a href='https://aws.amazon.com/athena/pricing/'>Athena pricing page</a>. Engine v3 bills the data a query scans, "
        f"${st.price_per_tb_v3:g} per TB with a 10 MB minimum. The DuckDB engine bills the compute a query uses, "
        f"${st.price_per_dpu_hour_duckdb:g} per DPU-hour metered per millisecond, read from each query's "
        "<code>DpuConsumedInMillis</code></p>"
        "<div class='table'><table><thead><tr><th>Data size</th><th class='num'>DuckDB vs v3</th>"
        "<th class='num'>Setup, loading tables</th><th class='num'>Athena v3 runs</th><th class='num'>DuckDB runs</th>"
        "<th class='num'>Spent</th><th>Notes</th></tr></thead>"
        f"<tbody>{''.join(body)}<tr class='total'><td><b>All sizes</b></td><td></td><td></td><td></td><td></td>"
        f"<td class='num'><b>${grand:,.2f}</b></td><td></td></tr></tbody></table></div>"
        "<p class='caption'>DuckDB vs v3 compares the sum of per-query median costs over the queries both engines finished, "
        "the same basis as the speedup. Spent is everything the benchmark ran. Excludes S3 storage and requests "
        "(a few dollars per month at these sizes), the smoke-test run and the ad-hoc diagnostic queries. Setup at 10GB "
        "cost about $0.05 (11 GB scanned) but was not logged. Failed and timed-out v3 queries are not billed</p></section>"
    )


# --- icons (lucide, 24x24 paths, drawn at 16px with a 1.5 stroke) -------------------------

ICON_PATHS = {
    "zap": '<path d="M4 14a1 1 0 0 1-.78-1.63l9.9-10.2a.5.5 0 0 1 .86.46l-1.92 6.02A1 1 0 0 0 13 10h7a1 1 0 0 1 .78 1.63l-9.9 10.2a.5.5 0 0 1-.86-.46l1.92-6.02A1 1 0 0 0 11 14z"/>',
    "coins": '<circle cx="8" cy="8" r="6"/><path d="M18.09 10.37A6 6 0 1 1 10.34 18"/><path d="M7 6h1v4"/><path d="m16.71 13.88.7.71-2.82 2.82"/>',
    "database": '<ellipse cx="12" cy="5" rx="9" ry="3"/><path d="M3 5V19A9 3 0 0 0 21 19V5"/><path d="M3 12A9 3 0 0 0 21 12"/>',
    "check": '<circle cx="12" cy="12" r="10"/><path d="m9 12 2 2 4-4"/>',
    "chart": '<path d="M3 3v16a2 2 0 0 0 2 2h16"/><path d="m19 9-5 5-4-4-3 3"/>',
    "code": '<path d="m16 18 6-6-6-6"/><path d="m8 6-6 6 6 6"/>',
    "trophy": '<path d="M6 9H4.5a2.5 2.5 0 0 1 0-5H6"/><path d="M18 9h1.5a2.5 2.5 0 0 0 0-5H18"/><path d="M4 22h16"/><path d="M10 14.66V17c0 .55-.47.98-.97 1.21C7.85 18.75 7 20.24 7 22"/><path d="M14 14.66V17c0 .55.47.98.97 1.21C16.15 18.75 17 20.24 17 22"/><path d="M18 2H6v7a6 6 0 0 0 12 0V2Z"/>',
    "info": '<circle cx="12" cy="12" r="10"/><path d="M12 16v-4"/><path d="M12 8h.01"/>',
    "receipt": '<path d="M4 2v20l2-1 2 1 2-1 2 1 2-1 2 1 2-1 2 1V2l-2 1-2-1-2 1-2-1-2 1-2-1-2 1Z"/><path d="M16 8h-6a2 2 0 1 0 0 4h4a2 2 0 1 1 0 4H8"/><path d="M12 17.5v-11"/>',
    "drive": '<line x1="22" x2="2" y1="12" y2="12"/><path d="M5.45 5.11 2 12v6a2 2 0 0 0 2 2h16a2 2 0 0 0 2-2v-6l-3.45-6.89A2 2 0 0 0 16.76 4H7.24a2 2 0 0 0-1.79 1.11z"/>',
    "alert": '<path d="m21.73 18-8-14a2 2 0 0 0-3.48 0l-8 14A2 2 0 0 0 4 21h16a2 2 0 0 0 1.73-3"/><path d="M12 9v4"/><path d="M12 17h.01"/>',
    "server": '<rect width="20" height="8" x="2" y="2" rx="2"/><rect width="20" height="8" x="2" y="14" rx="2"/><path d="M6 6h.01"/><path d="M6 18h.01"/>',
    "repeat": '<path d="m17 2 4 4-4 4"/><path d="M3 11v-1a4 4 0 0 1 4-4h14"/><path d="m7 22-4-4 4-4"/><path d="M21 13v1a4 4 0 0 1-4 4H3"/>',
    "timer": '<path d="M10 2h4"/><path d="M12 14l3-3"/><circle cx="12" cy="14" r="8"/>',
    "gauge": '<path d="m12 14 4-4"/><path d="M3.34 19a10 10 0 1 1 17.32 0"/>',
    "terminal": '<path d="m7 11 2-2-2-2"/><path d="M11 13h4"/><rect width="18" height="18" x="3" y="3" rx="2" ry="2"/>',
    "layers": '<path d="M12.83 2.18a2 2 0 0 0-1.66 0L2.6 6.08a1 1 0 0 0 0 1.83l8.58 3.91a2 2 0 0 0 1.66 0l8.58-3.9a1 1 0 0 0 0-1.83Z"/><path d="m22 17.65-9.17 4.16a2 2 0 0 1-1.66 0L2 17.65"/><path d="m22 12.65-9.17 4.16a2 2 0 0 1-1.66 0L2 12.65"/>',
}


def icon(name: str, size: int = 16) -> str:
    return (f'<svg class="icon" width="{size}" height="{size}" viewBox="0 0 24 24" fill="none" stroke="currentColor" '
            f'stroke-width="1.5" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true">{ICON_PATHS[name]}</svg>')


SECTION_ICONS = {
    "Speedup by data size": "chart", "What each test cost": "receipt",
    "Per query, by size": "layers", "Reported data scanned": "drive", "Caveats": "alert", "The queries": "code",
}


def _decorate(page: str) -> str:
    """Put one icon before each section heading and summary label."""
    def h2(m):
        title = m.group(1)
        name = "trophy" if title.startswith("Leaderboard") else SECTION_ICONS.get(title)
        return f"<h2>{icon(name, 20)}{title}</h2>" if name else m.group(0)
    page = re.sub(r"<h2>([^<]+)</h2>", h2, page)
    for label, name in (("Speed at ", "zap"), ("Cost at ", "coins"), ("Smaller data", "database"), ("Same answer", "check")):
        page = page.replace(f'<div class="label">{label}', f'<div class="label">{icon(name)}{label}', 1)
    # colour key on every column that belongs to one engine (not on comparisons like "DuckDB vs v3")
    def keyed(m):
        cls, text = m.group(1), m.group(2)
        if text in ("DuckDB faster", "DuckDB vs v3"):
            return m.group(0)
        engine = "duck" if text.startswith("DuckDB") else "athena"
        return f"<th class='{cls}'><span class='key {engine}'></span>{text}</th>"
    page = re.sub(r"<th class='(num[^']*)'>((?:Athena v3|v3|DuckDB)[^<]*)</th>", keyed, page)
    page = page.replace('data-panel="tab-results">Results', f'data-panel="tab-results">{icon("gauge")}Results', 1)
    page = page.replace('data-panel="tab-queries">Queries', f'data-panel="tab-queries">{icon("terminal")}Queries', 1)
    return page


# --- HTML pieces --------------------------------------------------------------------------


def _fmt_s(v: float | None) -> str:
    if v is None:
        return "–"
    return f"{v:,.0f} s" if v >= 100 else f"{v:.1f} s"


def _fmt_x(v: float | None) -> str:
    return "–" if v is None else f"{v:.2f}x"


def _fmt_gb(v: float | None) -> str:
    return "–" if v is None else (f"{v:,.0f}" if v >= 100 else f"{v:.2f}" if v < 10 else f"{v:.1f}")


def _fmt_usd(v: float | None) -> str:
    if v is None:
        return "–"
    return f"${v:,.2f}" if v >= 1 else f"${v:.4f}"


def _saving_cell(saving: float | None) -> str:
    if saving is None:
        return "<td class='num muted'>–</td>"
    return f"<td class='num now {'cheaper' if saving > 0 else 'dearer'}'>{_fmt_saving(saving)}</td>"


def _speed_cell(q: QueryStats | None, emphasis: bool = False, quiet: bool = False) -> str:
    """Speedup cell. quiet=True keeps it neutral (used for the smaller sizes in multi-size tables)."""
    sp = q.speedup if q else None
    if sp is None:
        return "<td class='num muted'>–</td>"
    text = f">{sp:.0f}x" if q.v3_timed_out else f"{sp:.2f}x"
    tone = "muted" if quiet else ("faster" if sp >= 1 else "slower")
    return f"<td class='num {tone}{' now' if emphasis else ''}'>{text}</td>"


def _check_cell(quality: dict | None, partial: bool) -> str:
    if not quality:
        return "<td class='muted'>Pending</td>" if partial else "<td class='muted'>–</td>"
    if quality["status"] == "MATCH":
        return "<td>Match</td>"
    detail = html.escape(quality["detail"])
    return f"<td><span class='differs'>{quality['status'].capitalize()}</span><div class='note'>{detail}</div></td>"


def _fmt_saving(saving: float | None) -> str:
    if saving is None:
        return "–"
    return f"{saving:.0%} cheaper" if saving >= 0 else f"{-saving:.0%} dearer"


def headline(s: ScaleSummary) -> dict:
    """Speedup and cost saving over queries where every run succeeded on both engines.

    A query with a timed-out run (q17 on v3 at 3TB) is left out of the headline, because one
    30-minute query would otherwise dominate the sum. The figures with it are reported next to it.
    """
    clean = [q for q in s.queries if q.median_s[ENGINE_V3] and q.median_s[ENGINE_DUCKDB]
             and not q.failures[ENGINE_V3] and not q.failures[ENGINE_DUCKDB]]
    excluded = [q.query_id for q in s.queries if q not in clean]
    t = {e: sum(q.median_s[e] for q in clean) for e in (ENGINE_V3, ENGINE_DUCKDB)}
    known = all(q.median_usd[e] is not None for q in clean for e in (ENGINE_V3, ENGINE_DUCKDB))
    c = {e: sum(q.median_usd[e] for q in clean) for e in (ENGINE_V3, ENGINE_DUCKDB)} if known and clean else None
    return {
        "queries": len(clean), "excluded": excluded, "seconds": t,
        "speedup": t[ENGINE_V3] / t[ENGINE_DUCKDB] if t[ENGINE_DUCKDB] else None,
        "usd": c, "saving": 1 - c[ENGINE_DUCKDB] / c[ENGINE_V3] if c and c[ENGINE_V3] else None,
    }


def _summary(summaries: list[ScaleSummary]) -> str:
    """Two key figures (speedup, cost) at the largest size, plus two compact figures."""
    largest = summaries[-1]
    by_scale = {s.run.scale: s for s in summaries}
    mid = by_scale.get("100GB") or summaries[0]
    h = headline(largest)
    finished = [s for s in summaries if s.matches is not None]
    matched = sum(s.matches for s in finished)
    compared = sum(s.quality_rows for s in finished)
    partial = _chip("Partial run") if largest.run.partial else ""
    excluded = ", ".join(h["excluded"])
    mid_saving = headline(mid)["saving"]
    with_all = (f"With {excluded}, which timed out once on v3: {_fmt_x(largest.total_ratio)} faster, "
                f"{_fmt_saving(largest.cost_saving)}") if h["excluded"] else ""
    return f"""
<section class="summary">
  <div class="figure key-fig">
    <div class="label">Speed at {largest.run.scale} {partial}</div>
    <div class="big">{_fmt_x(h["speedup"])} faster</div>
    <p>{_fmt_s(h["seconds"][ENGINE_V3])} on Athena v3, {_fmt_s(h["seconds"][ENGINE_DUCKDB])} on DuckDB, vs up to 2x claimed</p>
  </div>
  <div class="figure key-fig">
    <div class="label">Cost at {largest.run.scale}</div>
    <div class="big">{f"{h['saving']:.0%}" if h["saving"] is not None else "–"} cheaper</div>
    <p>{_fmt_usd(h["usd"][ENGINE_V3]) if h["usd"] else "–"} on Athena v3, {_fmt_usd(h["usd"][ENGINE_DUCKDB]) if h["usd"] else "–"} on DuckDB, vs up to 50% claimed. Preview pricing</p>
  </div>
  <div class="figure">
    <div class="label">Smaller data</div>
    <div class="mid">{_fmt_x(mid.total_ratio)}</div>
    <p>Speedup at {mid.run.scale}. Slower, still {f"{mid_saving:.0%}" if mid_saving is not None else "–"} cheaper</p>
  </div>
  <div class="figure">
    <div class="label">Same answer</div>
    <div class="mid">{matched}/{compared}</div>
    <p>One q22 difference at 100GB</p>
  </div>
</section>
<p class="caption">{h["queries"]} queries that completed on every run. {with_all + ". " if with_all else ""}Costs are calculated from the
<a href="https://aws.amazon.com/athena/pricing/">Athena pricing page</a></p>"""


def _scale_table(summaries: list[ScaleSummary]) -> str:
    rows = []
    for s in summaries:
        quality = f"{s.matches}/{s.quality_rows}" if s.matches is not None else "Pending"
        status = f"{s.iterations_done} of 3 iterations" if s.run.partial else f"{s.iterations_done} iterations"
        failures = []
        v3_failed = [f"{q.query_id} ({len(q.failures[ENGINE_V3])} of {q.runs[ENGINE_V3]} runs)"
                     for q in s.queries if q.failures[ENGINE_V3]]
        if v3_failed:
            failures.append("v3 timeout " + ", ".join(v3_failed))
        if s.duck_failures:
            failures.append("DuckDB " + ", ".join(s.duck_failures))
        rows.append(
            f"<tr><td class='size'>{s.run.scale}{' ' + _chip('Partial') if s.run.partial else ''}"
            f"<div class='note'>{status}</div></td>"
            f"<td class='num'>{_fmt_s(s.total_s[ENGINE_V3])}</td><td class='num'>{_fmt_s(s.total_s[ENGINE_DUCKDB])}</td>"
            f"<td class='num {'faster' if (s.total_ratio or 0) >= 1 else 'slower'}'>{_fmt_x(s.total_ratio)}</td>"
            f"<td class='num'>{_fmt_x(s.median_speedup)}</td><td class='num'>{s.duck_wins}/{s.compared}</td>"
            f"<td class='num'>{quality}</td><td class='num {'cheaper' if (s.cost_saving or 0) > 0 else 'dearer'}'>{_fmt_saving(s.cost_saving)}</td>"
            f"<td class='muted'>{html.escape('; '.join(failures)) or 'None'}</td></tr>"
        )
    return (
        "<div class='table'><table><thead><tr><th>Data size</th><th class='num'>v3 total</th><th class='num'>DuckDB total</th>"
        "<th class='num'>Speedup</th><th class='num'>Median query</th><th class='num'>DuckDB faster</th>"
        "<th class='num'>Same answer</th><th class='num'>Cost vs v3</th><th>Failures</th></tr></thead>"
        f"<tbody>{''.join(rows)}</tbody></table></div>"
        "<p class='caption'>Totals are sums of per-query medians over every query both engines completed, so the 3TB row "
        "includes q17 (4.92x); the headline figure above leaves it out because one of its v3 runs timed out. "
        "Speedup is v3 time divided by DuckDB time</p>"
    )


def _leaderboard(summaries: list[ScaleSummary]) -> str:
    """The queries ranked by speedup at the largest size, with the speedup at every size next to it."""
    largest = summaries[-1]
    docs = {d.query_id: d for d in load_query_docs()}
    per_scale = [{q.query_id: q for q in s.queries} for s in summaries]
    ranked = sorted(largest.queries, key=lambda q: -(q.speedup or 0))
    size_heads = "".join(
        f"<th class='num{' now' if s is largest else ''}'>{s.run.scale}</th>" for s in summaries)
    rows = []
    for rank, q in enumerate(ranked, 1):
        doc = docs.get(q.query_id)
        title = re.sub(r"\s*\(.*\)$", "", doc.title[:1].upper() + doc.title[1:]) if doc else ""
        speeds = "".join(
            _speed_cell(ps.get(q.query_id), emphasis=(i == len(per_scale) - 1), quiet=(i < len(per_scale) - 1))
            for i, ps in enumerate(per_scale))
        v3_note = (f"<div class='note'>{len(q.failures[ENGINE_V3])} of {q.runs[ENGINE_V3]} runs timed out</div>"
                   if q.failures[ENGINE_V3] else "")
        rows.append(
            f"<tr><td class='rank'>{rank}</td>"
            f"<td><span class='qid'>{q.query_id}</span><div class='note'>{html.escape(title)}</div></td>"
            f"{speeds}"
            f"<td class='num'>{'timed out' if q.v3_timed_out else _fmt_s(q.median_s[ENGINE_V3])}{v3_note}</td>"
            f"<td class='num'>{_fmt_s(q.median_s[ENGINE_DUCKDB])}</td>"
            f"{_saving_cell(q.cost_saving)}{_check_cell(largest.run.quality.get(q.query_id), largest.run.partial)}</tr>"
        )
    span = len(summaries)
    return (
        "<div class='table board'><table><thead>"
        f"<tr class='group'><th></th><th></th><th class='num' colspan='{span}'>DuckDB speedup by data size</th>"
        f"<th class='num' colspan='2'>Median time at {largest.run.scale}</th><th></th><th></th></tr>"
        f"<tr><th class='rank'>Rank</th><th>Query</th>{size_heads}"
        "<th class='num'>Athena v3</th><th class='num'>DuckDB</th><th class='num now'>Cost vs v3</th><th>Answer</th></tr></thead>"
        f"<tbody>{''.join(rows)}</tbody></table></div>"
        f"<p class='caption'>Ranked by speedup at {largest.run.scale}. Speedup is v3 time divided by DuckDB time: "
        "above 1x DuckDB is faster (yellow), below 1x Athena v3 is faster (orange). Cost: green where DuckDB is cheaper, red where it costs more</p>"
    )


def _query_table(s: ScaleSummary) -> str:
    rows = []
    for q in s.queries:
        fails = []
        for engine, label in ((ENGINE_V3, "v3"), (ENGINE_DUCKDB, "DuckDB")):
            if q.failures[engine]:
                fails.append(f"{label} {len(q.failures[engine])}/{q.runs[engine]}: {q.failures[engine][0][:60]}")
        r = q.scan_ratio
        suspect = " suspect" if r is not None and not (1 / SCAN_ANOMALY <= r <= SCAN_ANOMALY) else ""
        rows.append(
            f"<tr><td class='qid'>{q.query_id}</td><td class='num'>{_fmt_s(q.median_s[ENGINE_V3])}</td>"
            f"<td class='num'>{_fmt_s(q.median_s[ENGINE_DUCKDB])}</td>{_speed_cell(q)}"
            f"<td class='num'>{_fmt_gb(q.median_gb[ENGINE_V3])}</td><td class='num{suspect}'>{_fmt_gb(q.median_gb[ENGINE_DUCKDB])}</td>"
            f"<td class='num'>{_fmt_usd(q.median_usd[ENGINE_V3])}</td><td class='num'>{_fmt_usd(q.median_usd[ENGINE_DUCKDB])}</td>"
            f"{_check_cell(s.run.quality.get(q.query_id), s.run.partial)}"
            f"<td class='muted'>{html.escape('; '.join(fails))}</td></tr>"
        )
    return (
        "<div class='table'><table><thead><tr><th>Query</th><th class='num'>v3 median</th><th class='num'>DuckDB median</th>"
        "<th class='num'>Speedup</th><th class='num'>v3 GB</th><th class='num'>DuckDB GB</th>"
        "<th class='num'>v3 $</th><th class='num'>DuckDB $</th>"
        f"<th>Answer</th><th>Failures</th></tr></thead><tbody>{''.join(rows)}</tbody></table></div>"
    )


# TPC-H row counts per scale factor 1 (about 1 GB); nation and region are fixed size.
TPCH_ROWS_PER_SF = {"lineitem": 6_000_000, "orders": 1_500_000, "partsupp": 800_000, "part": 200_000,
                    "customer": 150_000, "supplier": 10_000}
TPCH_FIXED_ROWS = {"nation": 25, "region": 5}
SCALE_FACTOR = {"10GB": 10, "100GB": 100, "3TB": 3000, "10TB": 10000, "30TB": 30000}


# Measured with count(*) on each table at each size (queries/tpch/table_rows.json); TPC-H sizes as a fallback.
_MEASURED = QUERIES_DIR / "table_rows.json"
MEASURED_ROWS: dict[str, dict[str, int]] = json.loads(_MEASURED.read_text()) if _MEASURED.exists() else {}


def rows_read(tables: list[str], scale: str) -> int:
    """Upper bound of rows a query reads: the full size of every table it touches."""
    measured = MEASURED_ROWS.get(scale, {})
    sf = SCALE_FACTOR[scale]
    return sum(measured.get(t) or TPCH_FIXED_ROWS.get(t) or TPCH_ROWS_PER_SF[t] * sf for t in tables)


def _fmt_rows(n: int | None) -> str:
    if n is None:
        return "–"
    for unit, size in (("B", 1e9), ("M", 1e6), ("K", 1e3)):
        if n >= size:
            v = n / size
            return f"{v:.1f}{unit}" if v < 10 else f"{v:.0f}{unit}"
    return f"{n:,}"


def _query_docs_section(summaries: list[ScaleSummary]) -> str:
    speed = {s.run.scale: {q.query_id: q for q in s.queries} for s in summaries}
    head = "".join(f"<th class='num{' now' if s is summaries[-1] else ''}'>{s.run.scale}</th>" for s in summaries)
    rows = []
    for d in load_query_docs():
        cells = "".join(_speed_cell(speed[s.run.scale].get(d.query_id), emphasis=(s is summaries[-1]),
                                    quiet=(s is not summaries[-1])) for s in summaries)
        largest = summaries[-1]
        q_rows = largest.run.quality.get(d.query_id, {}).get("rows_a")
        returned = "–" if q_rows in (None, "") else (f"{int(q_rows):,}+" if int(q_rows) >= 100_000 else f"{int(q_rows):,}")
        q3 = speed[largest.run.scale].get(d.query_id)
        v3_time = ("timed out" if q3 and q3.v3_timed_out else _fmt_s(q3.median_s[ENGINE_V3])) if q3 else "–"
        duck_time = _fmt_s(q3.median_s[ENGINE_DUCKDB]) if q3 else "–"
        volume = (f"<td class='num'>{_fmt_rows(rows_read(d.tables, largest.run.scale))}</td>"
                  f"<td class='num'>{returned}</td>"
                  f"<td class='num'>{v3_time}</td><td class='num'>{duck_time}</td>")
        joins = len(d.tables) - 1
        shape = "No joins" if joins == 0 else f"{len(d.tables)} tables"
        tags = "".join(f"<span class='tag'>{html.escape(f)}</span>" for f in d.features)
        fallback = "Scan, filter, aggregate" if joins == 0 else "Joins and aggregation"
        rows.append(
            f"<tr><td class='qid'>{d.query_id}</td>"
            f"<td class='what'><div class='title'>{html.escape(d.title[:1].upper() + d.title[1:])}</div>"
            f"<div class='desc'>{html.escape(d.description)}</div>"
            f"<details><summary>SQL</summary><pre>{html.escape(d.sql)}</pre></details></td>"
            f"<td class='shape'>{shape}<div class='note'>{', '.join(d.tables)}</div>"
            f"<div class='tags'>{tags or f'<span class=muted>{fallback}</span>'}</div></td>{volume}{cells}</tr>"
        )
    return (
        "<p class='lede'>The 22 TPC-H queries model a wholesale supplier. <code>lineitem</code> (order lines, about 70% of "
        "the data) and <code>orders</code> are the large tables, <code>part</code>, <code>partsupp</code>, "
        "<code>customer</code> and <code>supplier</code> are mid-sized, and <code>nation</code> and <code>region</code> are "
        "tiny lookups. Each query answers one business question and stresses different engine work: full scans, wide "
        "joins, correlated subqueries and top-N sorts. The 3TB columns show how much each query reads and returns and how long it took on each engine (median of 3 runs); the last columns show the DuckDB speedup at each data size.</p>"
        "<div class='table'><table class='queries'><thead>"
        f"<tr class='group'><th></th><th></th><th></th><th class='num' colspan='4'>At {summaries[-1].run.scale}</th>"
        f"<th class='num' colspan='{len(summaries)}'>DuckDB speedup</th></tr>"
        "<tr><th>Query</th><th>What it answers</th><th>Tables and SQL</th>"
        "<th class='num'>Rows read</th><th class='num'>Rows returned</th>"
        "<th class='num'>Athena v3</th><th class='num'>DuckDB</th>"
        f"{head}</tr></thead><tbody>{''.join(rows)}</tbody></table></div>"
        "<p class='caption'>Descriptions are paraphrased from the TPC-H specification and kept as comments in "
        "queries/tpch/*.sql. Tables and features are detected from the SQL text. Rows read is an upper bound: the measured row "
        "count (count(*)) of every table the query touches; Parquet lets engines skip parts of it. Rows returned is the result size; "
        "100,000+ means the result was capped at 100,000 rows for the answer check. q11 returns 0 rows at 3TB because its "
        "threshold is the 1GB value</p>"
    )


FONTS = ("https://fonts.googleapis.com/css2?family=Newsreader:opsz,wght@6..72,400..600"
         "&family=IBM+Plex+Mono:wght@400;500&display=swap")

CSS = """
:root {
  --bg:#141415; --surface:#19191b; --raised:#232325; --line:rgba(148,168,196,.16); --line2:rgba(148,168,196,.28);
  --text:#ededed; --text2:#a1a1a6; --muted:#85858b;
  --duck:#fff100; --athena:#f4b183; --save:#4cc38a; --cost-up:#e5484d; --suspect:#a1a1a6;
  --sans:"Helvetica Neue", Helvetica, Arial, sans-serif;
  --display:Newsreader, Georgia, "Times New Roman", serif;
  --mono:"IBM Plex Mono", ui-monospace, SFMono-Regular, Menlo, monospace;
  --ease:cubic-bezier(.22,1,.36,1);
}
* { box-sizing:border-box }
html { background:var(--bg) }
body { margin:0; font:400 15px/22px var(--sans); color:var(--text); background:var(--bg); -webkit-font-smoothing:antialiased }
main { max-width:1280px; margin:0 auto; padding:72px 32px 96px }
a { color:var(--text); text-decoration:underline; text-decoration-color:var(--line2); text-underline-offset:3px }
a:hover { text-decoration-color:var(--text2) }
code { font:400 13px/1 var(--mono); color:var(--text); background:var(--raised); padding:2px 6px; border-radius:0 }
.num, .qid, .size, .rank, .tick, .label, .value, .tag { font-family:var(--mono); font-variant-numeric:tabular-nums }
.big, .mid { font-variant-numeric:tabular-nums }

/* engine keys: the one signature */
.key { display:inline-block; width:10px; height:10px; border-radius:0; vertical-align:1px; margin-right:8px }
th .key { width:8px; height:8px; margin-right:6px; vertical-align:0 }
.key.duck { background:var(--duck) } .key.athena { background:var(--athena) }

/* header */
.masthead { max-width:none }
h1 .duck { color:var(--duck) }
h1 { font:400 64px/1.04 var(--display); font-variation-settings:'opsz' 72; letter-spacing:-.025em; margin:0 0 20px }
.masthead .sub { font-size:18px; line-height:28px; color:var(--text2); margin:0 }
.masthead .sub b { font-weight:500; color:var(--text) }
.nowrap { white-space:nowrap }

/* summary */
.summary { display:grid; grid-template-columns:1.6fr 1.6fr 1fr 1fr; margin:56px 0 0; border:1px solid var(--line);
  border-radius:0; overflow:hidden; background:var(--surface) }
.figure { padding:24px; border-left:1px solid var(--line) } .figure:first-child { border-left:0 }
.figure .label { font-family:var(--sans); font-size:13px; line-height:20px; color:var(--text2) }
.figure .big { white-space:nowrap; font:400 52px/1 var(--display); font-variation-settings:'opsz' 72; letter-spacing:-.025em; color:var(--duck); margin:16px 0 12px }
.figure .mid { font:400 34px/1 var(--display); font-variation-settings:'opsz' 72; letter-spacing:-.01em; color:var(--text); margin:16px 0 12px }
.figure p { margin:0; font-size:13px; line-height:20px; color:var(--muted) }
.figure.key-fig p { font-size:14px; color:var(--text2) }

/* tabs */
.tabs { display:flex; gap:4px }
.main-tabs { margin-top:72px }
.main-tabs > .tabs { border-bottom:1px solid var(--line); gap:32px }
.main-tabs > .tabs button { font:500 16px/1.2 var(--sans); color:var(--muted); background:none; border:0; padding:0 0 12px;
  margin-bottom:-1px; border-bottom:2px solid transparent; cursor:pointer; transition:color 160ms var(--ease), border-color 160ms var(--ease) }
.main-tabs > .tabs button:hover { color:var(--text2) }
.main-tabs > .tabs button.active { color:var(--text); border-bottom-color:var(--text) }
.seg { display:inline-flex; background:var(--surface); border:1px solid var(--line); border-radius:0; padding:4px; gap:4px; margin:8px 0 24px }
.seg button { font:500 13px/20px var(--mono); color:var(--text2); background:none; border:0; border-radius:0; padding:6px 16px; cursor:pointer;
  transition:background-color 160ms var(--ease), color 160ms var(--ease) }
.seg button:hover { color:var(--text) }
.seg button.active { background:var(--raised); color:var(--text); box-shadow:inset 0 1px 0 rgba(255,255,255,.06) }
button:focus-visible, summary:focus-visible { outline:2px solid var(--text2); outline-offset:2px }
.panel { display:none } .panel.active { display:block }

/* sections */
section { margin-top:72px }
h2 { font:400 30px/1.2 var(--display); font-variation-settings:'opsz' 72; letter-spacing:-.015em; margin:0 0 8px }
h3 { font:500 15px/22px var(--sans); margin:32px 0 12px }
.lede { font-size:15px; line-height:24px; color:var(--text2); max-width:none; margin:0 0 24px }
.lede.wide { max-width:none }
.caption { font-size:13px; line-height:20px; color:var(--muted); margin:12px 0 0 }
.facts { margin:8px 0 0; padding:0; list-style:none; display:grid; grid-template-columns:repeat(5, 1fr) }
.facts li { padding:4px 24px; font-size:13px; line-height:20px; color:var(--text2); border-left:1px solid var(--line) }
.facts li:first-child { border-left:0; padding-left:0 }
.facts li b .icon { margin-right:6px }
.facts li code { white-space:normal; word-break:normal; overflow-wrap:normal }
.facts li b { display:block; font-weight:500; color:var(--text); margin-bottom:4px }

/* tables */
.table { background:var(--surface); border:1px solid var(--line); border-radius:0; overflow-x:auto }
table { width:100%; border-collapse:collapse; font-size:14px; line-height:20px }
th { font:400 13px/20px var(--sans); color:var(--text2); text-align:left; padding:16px; border-bottom:1px solid var(--line2); white-space:nowrap }
td { padding:14px 16px; border-bottom:1px solid var(--line); vertical-align:top }
tbody tr:last-child td { border-bottom:0 }
tbody tr { transition:background-color 120ms var(--ease) } tbody tr:hover { background:rgba(237,237,237,.02) }
.num { text-align:right; white-space:nowrap }
th.num { font-family:var(--sans) }
th.sortable { cursor:pointer; user-select:none; transition:color 120ms var(--ease) } th.sortable:hover { color:var(--text) }
th .sort { margin-left:6px; vertical-align:-1px; opacity:.45 } th[data-dir] { color:var(--text) } th[data-dir] .sort { opacity:1 }
th.sortable:focus-visible { outline:2px solid var(--text2); outline-offset:-2px }
.icon { display:inline-block; flex:none; vertical-align:-2px; margin-right:8px; color:var(--muted) }
h2 .icon { vertical-align:-2px; margin-right:10px } .figure .label .icon { margin-right:6px }
.main-tabs > .tabs button .icon { vertical-align:-2px; margin-right:6px }
td.faster { color:var(--duck) } td.slower { color:var(--athena) } td.cheaper { color:var(--save) } td.dearer { color:var(--cost-up) }
td.suspect { color:var(--text2); text-decoration:underline dotted var(--muted); text-underline-offset:3px } .muted { color:var(--muted) }
.note { font-size:13px; line-height:20px; color:var(--muted); margin-top:2px }
.differs { color:var(--athena) }
.qid { color:var(--text) }
.size { white-space:nowrap }
.board td { vertical-align:middle; padding-top:12px; padding-bottom:12px }
.board .rank { width:64px; text-align:center; color:var(--muted) }
.board th.rank { font-family:var(--sans) }
th.now, td.now { background:rgba(237,237,237,.025) }
.board tr.group th { border-bottom:0; padding-bottom:0; color:var(--muted); font-size:12px }
.queries td.what { min-width:220px; max-width:360px } .queries td.shape { min-width:150px; max-width:220px } .queries th, .queries td { padding-left:12px; padding-right:12px } .queries .tags { margin-top:8px }
.queries tr.group th { border-bottom:0; padding-bottom:0; color:var(--muted); font-size:12px } .queries .title { font-weight:500 } .queries .desc { color:var(--text2); margin-top:2px }
.tag { display:inline-block; font-size:12px; line-height:16px; color:var(--text2); border:1px solid var(--line2);
  border-radius:0; padding:2px 6px; margin:0 4px 4px 0; white-space:nowrap }
.chip { display:inline-flex; align-items:center; gap:4px; font:500 12px/16px var(--sans); color:var(--text);
  background:var(--raised); border:1px solid var(--line2); border-radius:0; padding:2px 8px; vertical-align:middle }
details { margin-top:8px } summary { cursor:pointer; color:var(--text2); font-size:13px; width:max-content }
summary:hover { color:var(--text) }
pre { font:400 12px/18px var(--mono); color:var(--text2); background:var(--bg); border:1px solid var(--line);
  border-radius:0; padding:12px 16px; overflow-x:auto; margin:8px 0 0 }

/* charts */
.chart { width:100%; height:auto; display:block; background:var(--surface); border:1px solid var(--line); border-radius:0; padding:16px 8px }
.chart.main { padding:24px 16px }
.chart .grid { stroke:var(--line) } .chart .base { stroke:var(--muted); stroke-dasharray:3 3 }
.chart .tick { font-size:12px; fill:var(--muted) } .chart .axis { font:500 14px var(--mono); fill:var(--text2) }
.chart .label { font-size:13px; fill:var(--text2) } .chart .value { font-size:13px; fill:var(--text) }
.chart .qline { fill:none; stroke:var(--text2); stroke-opacity:.18; stroke-width:1.25 }
.chart .qline:hover { stroke-opacity:.7 }
.chart .qlabel { font:400 12px var(--mono); fill:var(--muted) }
.chart .suite { font:500 14px var(--mono); fill:var(--duck) } .chart .suite-alt { font:400 13px var(--mono); fill:var(--text2) }
.chart .value-pill { font:500 14px var(--mono); fill:var(--text) }
.chart .zone { font:400 12px var(--sans); fill:var(--muted) } .chart .axis-title { font:400 13px var(--sans); fill:var(--muted) }
.chart .dot-alt { fill:var(--surface); stroke:var(--duck); stroke-width:2 }
.chart .total { fill:none; stroke:var(--duck); stroke-width:2.5; stroke-linejoin:round; stroke-linecap:round }
.chart .dot { fill:var(--duck); stroke:var(--surface); stroke-width:3 }
.chart .suspect { font:400 12px var(--mono); fill:var(--muted) }
.legend { display:flex; gap:24px; font-size:13px; color:var(--text2); margin:0 0 12px }
.banner { width:100%; display:flex; gap:12px; align-items:center; background:var(--surface); border:1px solid var(--line);
  border-radius:0; padding:12px 16px; font-size:14px; color:var(--text2); margin-bottom:24px }

@media (max-width:900px) {
  main { padding:40px 20px 64px } h1 { font-size:40px }
  .summary { grid-template-columns:1fr } .figure { border-left:0; border-top:1px solid var(--line) } .figure:first-child { border-top:0 }
  .figure .big { font-size:40px; white-space:normal } .figure .mid { font-size:30px }
  .facts { grid-template-columns:1fr } .facts li { border-left:0; padding:12px 0; border-top:1px solid var(--line) }
  .facts li:first-child { border-top:0 } h2 { font-size:26px }
  .masthead .sub { font-size:16px; line-height:26px }
}
"""

TABS_JS = r"""
// Sortable tables: click a column header to sort, click again to reverse.
const SORT_ICON = '<svg class="sort" width="12" height="12" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><path d="m7 15 5 5 5-5"/><path d="m7 9 5-5 5 5"/></svg>';
function sortValue(td) {
  const t = td.textContent.trim();
  const m = t.replace(/,/g, '').match(/-?\d+(\.\d+)?/);
  if (!m || t === '–') return t === '–' ? -Infinity : t.toLowerCase();
  let v = parseFloat(m[0]);
  if (/TB\b/.test(t)) v *= 1000;
  const unit = t.match(/^[\d.,]+([KMB])$/);
  if (unit) v *= {K: 1e3, M: 1e6, B: 1e9}[unit[1]];
  if (/dearer/.test(t)) v = -v;
  return v;
}
document.querySelectorAll('.table table').forEach(table => {
  const head = table.tHead && table.tHead.rows[table.tHead.rows.length - 1];
  const body = table.tBodies[0];
  if (!head || !body || body.rows.length < 2) return;
  [...head.cells].forEach((th, col) => {
    if (!th.textContent.trim()) return;
    th.classList.add('sortable'); th.tabIndex = 0; th.insertAdjacentHTML('beforeend', SORT_ICON);
    const run = () => {
      const dir = th.dataset.dir === 'asc' ? 'desc' : 'asc';
      head.querySelectorAll('th').forEach(h => { delete h.dataset.dir; h.removeAttribute('aria-sort'); });
      th.dataset.dir = dir; th.setAttribute('aria-sort', dir === 'asc' ? 'ascending' : 'descending');
      const fixed = [...body.rows].filter(r => r.classList.contains('total'));
      const rows = [...body.rows].filter(r => !r.classList.contains('total'));
      rows.sort((a, b) => {
        const x = sortValue(a.cells[col]), y = sortValue(b.cells[col]);
        const c = (typeof x === 'number' && typeof y === 'number') ? x - y : String(x).localeCompare(String(y));
        return dir === 'asc' ? c : -c;
      });
      rows.concat(fixed).forEach(r => body.appendChild(r));
    };
    th.addEventListener('click', run);
    th.addEventListener('keydown', e => { if (e.key === 'Enter' || e.key === ' ') { e.preventDefault(); run(); } });
  });
});
document.querySelectorAll('[data-panel]').forEach(b => b.addEventListener('click', () => {
  const group = b.closest('.tabgroup');  // switch only within this tab group
  group.querySelectorAll(':scope > .tabs > button, :scope > .seg > button, :scope > .panel')
       .forEach(e => e.classList.remove('active'));
  b.classList.add('active'); document.getElementById(b.dataset.panel).classList.add('active');
}));
"""


def _max_rows_read(summaries: list[ScaleSummary]) -> str:
    """Largest rows-read upper bound of any query at the largest size, in words, e.g. '26 billion'."""
    n = max(rows_read(d.tables, summaries[-1].run.scale) for d in load_query_docs())
    for unit, size in (("billion", 1e9), ("million", 1e6)):
        if n >= size:
            return f"{round(n / size):,} {unit}"
    return f"{n:,}"


def _size_list(summaries: list[ScaleSummary]) -> str:
    """'<b>10GB</b>, <b>100GB</b> and <b>3TB</b>', highlighted in the intro."""
    names = [f"<b>{s.run.scale}</b>" for s in summaries]
    return names[0] if len(names) == 1 else ", ".join(names[:-1]) + " and " + names[-1]


def render(summaries: list[ScaleSummary]) -> str:
    largest = summaries[-1]

    seg, panels = [], []
    for i, s in enumerate(summaries):
        pid = f"scale-{s.run.scale}"
        active = " active" if i == len(summaries) - 1 else ""
        seg.append(f'<button class="{active.strip()}" data-panel="{pid}">{s.run.scale}</button>')
        banner = (f"<div class='banner'>{_chip('Partial')} Built from the progress log, {s.iterations_done} of 3 "
                  "iterations complete. The answer check runs when the benchmark finishes</div>") if s.run.partial else ""
        anomalies = ", ".join(f"{q.query_id} ({q.scan_ratio:.2g}x)" for q in s.scan_anomalies) or "none"
        panels.append(
            f'<div class="panel{active}" id="{pid}">{banner}'
            f"<h3>Speedup per query</h3>{speedup_chart(s.queries)}"
            f"<h3>Reported data scanned, median</h3>"
            f"<div class='legend'><span><span class='key athena'></span>Athena v3</span>"
            f"<span><span class='key duck'></span>DuckDB</span></div>{scan_chart(s.queries)}"
            f"<p class='caption'>Suspect DuckDB figures, more than {SCAN_ANOMALY:g}x away from v3: {anomalies}</p>"
            f"<h3>All queries</h3>{_query_table(s)}</div>"
        )

    return f"""<!doctype html>
<html lang="en"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width, initial-scale=1">
<title>{PAGE_TITLE}</title>
<meta name="description" content="{PAGE_DESCRIPTION}">
<link rel="canonical" href="{SITE_URL}">
<meta property="og:type" content="website">
<meta property="og:title" content="{PAGE_TITLE}">
<meta property="og:description" content="{PAGE_DESCRIPTION}">
<meta property="og:url" content="{SITE_URL}">
<meta name="twitter:card" content="summary">
<meta name="twitter:title" content="{PAGE_TITLE}">
<meta name="twitter:description" content="{PAGE_DESCRIPTION}">
<link rel="preconnect" href="https://fonts.googleapis.com"><link rel="preconnect" href="https://fonts.gstatic.com" crossorigin>
<link rel="stylesheet" href="{FONTS}">
<style>{CSS}</style></head>
<body><main>

<header class="masthead">
  <h1>Athena on <span class="duck">DuckDB</span> benchmark</h1>
  <p class="sub">Working in the field, I meet many customers who want to query their data directly in S3, with nothing to
  provision. When AWS put DuckDB inside Athena, promising queries up to 2x faster than engine version 3 (based on Trino)
  and up to 50% cheaper on queries of 100 GB or more, I wanted to see it for myself. So I ran the same TPC-H data and SQL on both engines in us-east-1 at
  {len(summaries)} data sizes, {_size_list(summaries)}, with single queries reading up to <b>{_max_rows_read(summaries)}</b> rows.
  These are my results, and you can run the same test yourself. <span class="nowrap">Updated {datetime.now():%Y-%m-%d}</span></p>
</header>

{_summary(summaries)}

<section>
  <div>
    <h2>Use case</h2>
    <p class="lede">In December 2026 AWS announced <a href="{ANNOUNCEMENT}">Amazon Athena powered by DuckDB</a> in preview,
    with queries up to 2x faster than engine version 3 and up to 50% lower cost on queries of 100 GB or more. Before moving workloads we
    want to know whether that holds for our kind of SQL, at which data size it starts to matter, and whether the answers stay the same</p>
  </div>
  <ul class="facts">
    <li><b>{icon('database')}Data</b><span>TPC-H from the public copy at <code>s3://redshift-downloads/<wbr>TPC-H/2.18/</code>, converted once to
    Parquet. Both engines read the same files</span></li>
    <li><b>{icon('server')}Workgroups</b><span>Two in us-east-1, one on Athena engine version 3 (Trino) and one on DuckDB</span></li>
    <li><b>{icon('repeat')}Runs</b><span>One query at a time, 3 iterations, result reuse off. The engine that goes first alternates each iteration</span></li>
    <li><b>{icon('timer')}Speed</b><span>Total execution time per query, median of the successful runs</span></li>
    <li><b>{icon('check')}Answers</b><span>First result set of each engine compared row by row, numbers at the precision of the less precise value</span></li>
  </ul>
</section>

<div class="tabgroup main-tabs">
<div class="tabs"><button class="active" data-panel="tab-results">Results</button><button data-panel="tab-queries">Queries</button></div>

<div class="panel active" id="tab-results">


<section>
  <h2>Speedup by data size</h2>
  <p class="lede">Each grey line is one query, the yellow line is the whole suite. Below 1x DuckDB is slower.
  The engines are level at 10GB, DuckDB falls behind at 100GB, and pulls ahead at 3TB on the heavy joins</p>
  {scaling_chart(summaries)}
  <div style="margin-top:24px">{_scale_table(summaries)}</div>
</section>

{_cost_section(summaries)}

<section>
  <h2>Leaderboard at {largest.run.scale}</h2>
  <p class="lede">Multi-table joins and large aggregations gain the most. Single-table scans such as q01, q06 and q19 stay
  slower on DuckDB at every size tested</p>
  {_leaderboard(summaries)}
</section>

<section>
  <h2>Per query, by size</h2>
  <div class="tabgroup">
    <div class="seg">{''.join(seg)}</div>
    {''.join(panels)}
  </div>
</section>



<section>
  <h2>Reported data scanned</h2>
  <p class="lede wide">DuckDB is billed on compute, so its scan figures don't affect cost, but they aren't reliable for tracking usage.
  The same query can report different amounts on different runs (q07 at 100GB: 10.7 GB, then 0.07 GB), joins with
  <code>lineitem</code> often report only the smaller table, and q20 at 3TB reported 1,259 GB without being stopped by the
  1,000 GiB scan limit. The one real saving is q15, where DuckDB reads <code>lineitem</code> once instead of twice</p>
</section>

<section>
  <h2>Caveats</h2>
  <p class="lede wide">The DuckDB engine is in preview, so its speed and the $0.35 per DPU-hour price can change before general
  availability. The test covers one region (us-east-1), Parquet tables only, and one query at a time, with no concurrency
  test. LIMIT queries with ties can legitimately return different rows on the two engines, and the 10GB answer check ran before a fix to the number comparison</p>
</section>

</div>

<div class="panel" id="tab-queries">
<section>
  <h2>The queries</h2>
  {_query_docs_section(summaries)}
</section>
</div>
</div>

</main><script>{TABS_JS}</script></body></html>
"""


SITE_DIR = PROJECT_ROOT / "docs"  # GitHub Pages serves this folder
SITE_URL = "https://eledoranda.github.io/athena-duckdb-benchmark/"
PAGE_TITLE = "Athena on DuckDB vs Athena engine v3 (Trino): TPC-H benchmark"
PAGE_DESCRIPTION = ("TPC-H benchmark of Amazon Athena powered by DuckDB against Athena engine version 3 (Trino) "
                    "at 10GB, 100GB and 3TB: speed, cost per query, same-answer checks and SQL dialect differences")


def build() -> Path:
    runs = load_runs()
    if not runs:
        raise SystemExit("No reports or progress logs found. Run `python -m bench run` first.")
    SITE_DIR.mkdir(exist_ok=True)
    out = SITE_DIR / "index.html"
    out.write_text(_decorate(render([summarise(r) for r in runs])))
    (SITE_DIR / "robots.txt").write_text(f"User-agent: *\nAllow: /\nSitemap: {SITE_URL}sitemap.xml\n")
    (SITE_DIR / "sitemap.xml").write_text(
        '<?xml version="1.0" encoding="UTF-8"?>\n'
        '<urlset xmlns="http://www.sitemaps.org/schemas/sitemap/0.9">\n'
        f"  <url><loc>{SITE_URL}</loc><lastmod>{datetime.now():%Y-%m-%d}</lastmod></url>\n"
        "</urlset>\n")
    return out
