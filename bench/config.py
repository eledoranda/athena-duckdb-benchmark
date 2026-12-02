"""Load settings from the .env file (and the process environment)."""

import os
from dataclasses import dataclass
from pathlib import Path

from dotenv import load_dotenv

PROJECT_ROOT = Path(__file__).resolve().parent.parent
QUERIES_DIR = PROJECT_ROOT / "queries" / "tpch"
REPORTS_DIR = PROJECT_ROOT / "reports"

TPCH_SCALES = ("10GB", "100GB", "3TB", "10TB", "30TB")
TABLE_FORMATS = ("PARQUET", "ICEBERG")

# Engine labels used in reports, mapped to the Athena engine version string.
ENGINE_V3 = "athena_v3"
ENGINE_DUCKDB = "duckdb"
ENGINE_VERSIONS = {
    ENGINE_V3: "Athena engine version 3",
    ENGINE_DUCKDB: "DuckDB",
}


@dataclass(frozen=True)
class Settings:
    aws_profile: str | None
    aws_region: str
    project_prefix: str
    bucket_name: str  # may be empty; resolved later from the account id
    glue_database: str
    workgroup_v3: str
    workgroup_duckdb: str
    tpch_scale: str
    table_format: str
    iterations: int
    queries: list[str]
    bytes_scanned_cutoff_gb: int
    price_per_tb_v3: float
    price_per_dpu_hour_duckdb: float

    @property
    def database(self) -> str:
        """Glue database holding the columnar tables the benchmark queries, e.g. tpch_bench_10gb_parquet."""
        return f"{self.glue_database}_{self.tpch_scale.lower()}_{self.table_format.lower()}"

    @property
    def raw_database(self) -> str:
        """Glue database holding the raw text tables, e.g. tpch_bench_raw_10gb."""
        return f"{self.glue_database}_raw_{self.tpch_scale.lower()}"

    @property
    def workgroups(self) -> dict[str, str]:
        """Engine label -> workgroup name."""
        return {ENGINE_V3: self.workgroup_v3, ENGINE_DUCKDB: self.workgroup_duckdb}


def load_settings() -> Settings:
    """Read .env from the project root and validate the values."""
    load_dotenv(PROJECT_ROOT / ".env")

    def get(name: str, default: str = "") -> str:
        return os.getenv(name, default).strip()

    scale = get("TPCH_SCALE", "10GB").upper()
    if scale not in TPCH_SCALES:
        raise ValueError(f"TPCH_SCALE must be one of {TPCH_SCALES}, got {scale!r}")

    table_format = get("TABLE_FORMAT", "PARQUET").upper()
    if table_format not in TABLE_FORMATS:
        raise ValueError(f"TABLE_FORMAT must be one of {TABLE_FORMATS}, got {table_format!r}")

    queries = [q.strip() for q in get("BENCH_QUERIES").split(",") if q.strip()]

    return Settings(
        aws_profile=get("AWS_PROFILE") or None,  # None = default credential chain
        aws_region=get("AWS_REGION", "us-east-1"),
        project_prefix=get("PROJECT_PREFIX", "athena-duckdb-bench"),
        bucket_name=get("BUCKET_NAME"),
        glue_database=get("GLUE_DATABASE", "tpch_bench"),
        workgroup_v3=get("WORKGROUP_V3", "bench-athena-v3"),
        workgroup_duckdb=get("WORKGROUP_DUCKDB", "bench-duckdb"),
        tpch_scale=scale,
        table_format=table_format,
        iterations=int(get("BENCH_ITERATIONS", "3")),
        queries=queries,
        bytes_scanned_cutoff_gb=int(get("BYTES_SCANNED_CUTOFF_GB", "1000")),
        price_per_tb_v3=float(get("PRICE_PER_TB_V3", "5.0")),
        price_per_dpu_hour_duckdb=float(get("PRICE_PER_DPU_HOUR_DUCKDB", "0.35")),
    )
