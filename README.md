# Athena on DuckDB benchmark: Athena engine v3 (Trino) vs DuckDB on TPC-H

AWS says Athena on DuckDB is up to 2x faster and 50% cheaper than engine v3, so I tested it on the same TPC-H data and SQL at 10GB, 100GB and 3TB.
In my tests, at 3TB DuckDB was 3x faster and 66% cheaper with the same answers; at 100GB it was slower but still 65% cheaper.
These are my results on one workload in a preview service, so run it on your own data and queries too: everything you need is in this repo.

**Results dashboard:** https://eledoranda.github.io/athena-duckdb-benchmark/


Runs the 22 TPC-H queries on the same tables from two Athena workgroups, one on
`Athena engine version 3` (based on Trino) and one on `DuckDB` ([preview announcement](https://aws.amazon.com/about-aws/whats-new/2026/12/amazon-athena-now-powered-by-duckdb/)),
then reports timings, data scanned, cost, and whether both engines returned the same answer.

Cost is calculated per run from the [Athena pricing page](https://aws.amazon.com/athena/pricing/): engine v3 per TB
scanned (`PRICE_PER_TB_V3`), the DuckDB engine per DPU-hour of compute (`PRICE_PER_DPU_HOUR_DUCKDB`, a preview price),
using each query's `DpuConsumedInMillis`.


## Quick start

```bash
python3 -m venv .venv
.venv/bin/pip install -r requirements.txt
cp .env.example .env          # edit profile, region, scale, names
aws sso login --profile <your-profile>   # the profile set in .env

.venv/bin/python -m bench setup               # bucket, workgroups, Glue tables (idempotent)
.venv/bin/python -m bench run                 # all queries, BENCH_ITERATIONS times per engine
.venv/bin/python -m bench run --queries q01,q06 --iterations 1
.venv/bin/python -m bench dashboard           # rebuild docs/index.html
.venv/bin/python -m bench teardown            # dry run; add --yes to delete
```

## What setup creates

| Resource | Name (defaults) |
|---|---|
| S3 bucket (private, SSE-S3, TLS only) | `athena-duckdb-bench-<account>-<region>` |
| Workgroup, Athena engine version 3 (Trino) | `bench-athena-v3` |
| Workgroup, DuckDB | `bench-duckdb` |
| Glue database, raw text tables | `tpch_bench_raw_<scale>` |
| Glue database, Parquet/Iceberg tables | `tpch_bench_<scale>_<format>` |

The data comes from the public TPC-H set in `s3://redshift-downloads/TPC-H/2.18/`.
CTAS converts it into Parquet (or Iceberg, set `TABLE_FORMAT`) in your bucket.

## Choosing a size

Set `TPCH_SCALE` in `.env` and run `setup` again. Each scale gets its own database, so results do not mix.

| Scale | Raw size | Approx. setup scan cost at $5/TB | Notes |
|---|---|---|---|
| 10GB | 11 GB | $0.06 | copied into your bucket first (source is flat files) |
| 100GB | 100 GB | $0.50 | read in place |
| 3TB | 2.2 TiB | $11 | raise `BYTES_SCANNED_CUTOFF_GB` above 2000 |
| 10TB / 30TB | 10 / 30 TB | $50 / $150 | CTAS of lineitem may hit the 30 min DML timeout |

The DuckDB announcement claims its gains on large datasets, so 100GB and above is where the comparison means most.

## Reports

Each `run` writes `reports/<UTC timestamp>/`:

- `executions.csv`: one row per execution with total, engine, queue and planning time, bytes scanned, DPU, estimated cost, query id.
- `quality.csv`: per query, `MATCH`, `MISMATCH` (with the first differing cell) or `SKIPPED` (a run failed).
- `summary.md`: medians per query and engine, speedup (v3 time / DuckDB time), totals.

Both workgroups publish CloudWatch metrics (namespace `AWS/Athena`, dimension `WorkGroup`) for live monitoring in the console.
