"""Create the bucket, both workgroups, Glue databases and TPC-H tables.

Every step checks what already exists, so `python -m bench setup` can be re-run.

Data flow:
  public TPC-H text (s3://redshift-downloads)  -> raw external tables  (<db>_raw_<scale>)
  raw tables --CTAS on the v3 workgroup-->      columnar tables       (<db>_<scale>_<format>)
"""

import json

from botocore.exceptions import ClientError

from bench import aws
from bench.athena import run_or_raise, run_query
from bench.config import ENGINE_VERSIONS, Settings

SOURCE_BUCKET = "redshift-downloads"
SOURCE_PREFIX = "TPC-H/2.18"
BATCH_BYTES = 250 * 1024**3  # raw text per CTAS/INSERT statement

# TPC-H schema: table -> list of (column, type).
TPCH_TABLES: dict[str, list[tuple[str, str]]] = {
    "nation": [
        ("n_nationkey", "int"), ("n_name", "string"), ("n_regionkey", "int"), ("n_comment", "string"),
    ],
    "region": [
        ("r_regionkey", "int"), ("r_name", "string"), ("r_comment", "string"),
    ],
    "part": [
        ("p_partkey", "bigint"), ("p_name", "string"), ("p_mfgr", "string"), ("p_brand", "string"),
        ("p_type", "string"), ("p_size", "int"), ("p_container", "string"),
        ("p_retailprice", "decimal(15,2)"), ("p_comment", "string"),
    ],
    "supplier": [
        ("s_suppkey", "bigint"), ("s_name", "string"), ("s_address", "string"), ("s_nationkey", "int"),
        ("s_phone", "string"), ("s_acctbal", "decimal(15,2)"), ("s_comment", "string"),
    ],
    "partsupp": [
        ("ps_partkey", "bigint"), ("ps_suppkey", "bigint"), ("ps_availqty", "int"),
        ("ps_supplycost", "decimal(15,2)"), ("ps_comment", "string"),
    ],
    "customer": [
        ("c_custkey", "bigint"), ("c_name", "string"), ("c_address", "string"), ("c_nationkey", "int"),
        ("c_phone", "string"), ("c_acctbal", "decimal(15,2)"), ("c_mktsegment", "string"),
        ("c_comment", "string"),
    ],
    "orders": [
        ("o_orderkey", "bigint"), ("o_custkey", "bigint"), ("o_orderstatus", "string"),
        ("o_totalprice", "decimal(15,2)"), ("o_orderdate", "date"), ("o_orderpriority", "string"),
        ("o_clerk", "string"), ("o_shippriority", "int"), ("o_comment", "string"),
    ],
    "lineitem": [
        ("l_orderkey", "bigint"), ("l_partkey", "bigint"), ("l_suppkey", "bigint"),
        ("l_linenumber", "int"), ("l_quantity", "decimal(15,2)"), ("l_extendedprice", "decimal(15,2)"),
        ("l_discount", "decimal(15,2)"), ("l_tax", "decimal(15,2)"), ("l_returnflag", "string"),
        ("l_linestatus", "string"), ("l_shipdate", "date"), ("l_commitdate", "date"),
        ("l_receiptdate", "date"), ("l_shipinstruct", "string"), ("l_shipmode", "string"),
        ("l_comment", "string"),
    ],
}


def run(settings: Settings) -> None:
    bucket = aws.bucket_name(settings)
    print(f"Account {aws.account_id(settings)}, region {settings.aws_region}, bucket {bucket}")
    print(f"Dataset TPC-H {settings.tpch_scale} as {settings.table_format} -> database {settings.database}")

    create_bucket(settings, bucket)
    create_workgroups(settings, bucket)
    raw_location = stage_raw_data(settings, bucket)
    create_raw_tables(settings, raw_location)
    create_columnar_tables(settings, bucket, raw_location)
    print("Setup complete.")


# --- S3 -------------------------------------------------------------------------------


def create_bucket(settings: Settings, bucket: str) -> None:
    """Private, encrypted, TLS-only bucket for data and query results."""
    s3 = aws.client(settings, "s3")
    try:
        s3.head_bucket(Bucket=bucket)
        print(f"[bucket] {bucket} exists")
    except ClientError:
        kwargs = {"Bucket": bucket}
        if settings.aws_region != "us-east-1":
            kwargs["CreateBucketConfiguration"] = {"LocationConstraint": settings.aws_region}
        s3.create_bucket(**kwargs)
        print(f"[bucket] created {bucket}")

    s3.put_public_access_block(
        Bucket=bucket,
        PublicAccessBlockConfiguration={
            "BlockPublicAcls": True, "IgnorePublicAcls": True,
            "BlockPublicPolicy": True, "RestrictPublicBuckets": True,
        },
    )
    s3.put_bucket_encryption(
        Bucket=bucket,
        ServerSideEncryptionConfiguration={
            "Rules": [{"ApplyServerSideEncryptionByDefault": {"SSEAlgorithm": "AES256"}}]
        },
    )
    tls_only_policy = {
        "Version": "2012-10-17",
        "Statement": [{
            "Sid": "DenyInsecureTransport",
            "Effect": "Deny",
            "Principal": "*",
            "Action": "s3:*",
            "Resource": [f"arn:aws:s3:::{bucket}", f"arn:aws:s3:::{bucket}/*"],
            "Condition": {"Bool": {"aws:SecureTransport": "false"}},
        }],
    }
    s3.put_bucket_policy(Bucket=bucket, Policy=json.dumps(tls_only_policy))


def stage_raw_data(settings: Settings, bucket: str) -> str:
    """Return the S3 prefix holding one folder per raw table.

    The public 10GB set is flat files (lineitem.tbl, orders.tbl, ...), which Athena cannot
    map to tables, so it is copied server-side into s3://<bucket>/raw/tpch/10gb/<table>/.
    Larger scales already use one folder per table and are read in place.
    """
    if settings.tpch_scale != "10GB":
        return f"s3://{SOURCE_BUCKET}/{SOURCE_PREFIX}/{settings.tpch_scale}"

    s3 = aws.client(settings, "s3")
    dest_prefix = "raw/tpch/10gb"
    for table in TPCH_TABLES:
        src_key = f"{SOURCE_PREFIX}/10GB/{table}.tbl"
        dest_key = f"{dest_prefix}/{table}/{table}.tbl"
        src_size = s3.head_object(Bucket=SOURCE_BUCKET, Key=src_key)["ContentLength"]
        try:
            if s3.head_object(Bucket=bucket, Key=dest_key)["ContentLength"] == src_size:
                print(f"[raw] {table} already copied")
                continue
        except ClientError:
            pass
        print(f"[raw] copying {table} ({src_size / 1e9:.2f} GB)")
        s3.copy({"Bucket": SOURCE_BUCKET, "Key": src_key}, bucket, dest_key)  # multipart, server-side
    return f"s3://{bucket}/{dest_prefix}"


# --- Athena workgroups ------------------------------------------------------------------


def create_workgroups(settings: Settings, bucket: str) -> None:
    """One workgroup per engine, each with its own result prefix and the scan cutoff."""
    athena = aws.client(settings, "athena")
    cutoff_bytes = settings.bytes_scanned_cutoff_gb * 1024**3

    for engine, name in settings.workgroups.items():
        config = {
            "ResultConfiguration": {"OutputLocation": f"s3://{bucket}/athena-results/{name}/"},
            # Not enforced: enforcement rejects CTAS with an explicit table location.
            "EnforceWorkGroupConfiguration": False,
            "PublishCloudWatchMetricsEnabled": True,
            "BytesScannedCutoffPerQuery": cutoff_bytes,
            "EngineVersion": {"SelectedEngineVersion": ENGINE_VERSIONS[engine]},
        }
        try:
            athena.get_work_group(WorkGroup=name)
            athena.update_work_group(
                WorkGroup=name,
                ConfigurationUpdates={
                    "ResultConfigurationUpdates": config["ResultConfiguration"],
                    "EnforceWorkGroupConfiguration": False,
                    "PublishCloudWatchMetricsEnabled": True,
                    "BytesScannedCutoffPerQuery": cutoff_bytes,
                    "EngineVersion": config["EngineVersion"],
                },
                State="ENABLED",
            )
            print(f"[workgroup] updated {name} ({ENGINE_VERSIONS[engine]})")
        except ClientError as e:
            if "is not found" not in str(e) and e.response["Error"]["Code"] != "InvalidRequestException":
                raise
            athena.create_work_group(
                Name=name,
                Configuration=config,
                Description=f"Benchmark workgroup ({ENGINE_VERSIONS[engine]})",
                Tags=[{"Key": "project", "Value": settings.project_prefix}],
            )
            print(f"[workgroup] created {name} ({ENGINE_VERSIONS[engine]})")


# --- Glue tables ------------------------------------------------------------------------


def _existing_tables(settings: Settings, database: str) -> set[str]:
    glue = aws.client(settings, "glue")
    names: set[str] = set()
    for page in glue.get_paginator("get_tables").paginate(DatabaseName=database):
        names.update(t["Name"] for t in page["TableList"])
    return names


def create_raw_tables(settings: Settings, raw_location: str) -> None:
    """External text tables over the pipe-delimited TPC-H files."""
    athena = aws.client(settings, "athena")
    wg = settings.workgroup_v3
    db = settings.raw_database

    run_or_raise(athena, f"CREATE DATABASE IF NOT EXISTS {db}", wg)
    for table, columns in TPCH_TABLES.items():
        cols = ",\n  ".join(f"{name} {dtype}" for name, dtype in columns)
        ddl = (
            f"CREATE EXTERNAL TABLE IF NOT EXISTS {db}.{table} (\n  {cols}\n)\n"
            "ROW FORMAT DELIMITED FIELDS TERMINATED BY '|'\n"
            "STORED AS TEXTFILE\n"
            f"LOCATION '{raw_location}/{table}/'"
        )
        run_or_raise(athena, ddl, wg)
    print(f"[glue] raw tables ready in {db}")


def create_columnar_tables(settings: Settings, bucket: str, raw_location: str) -> None:
    """CTAS each raw table into Parquet or Iceberg in our bucket (runs on the v3 workgroup)."""
    athena = aws.client(settings, "athena")
    s3 = aws.client(settings, "s3")
    wg = settings.workgroup_v3
    db = settings.database
    base_prefix = f"data/tpch/{settings.tpch_scale.lower()}/{settings.table_format.lower()}"

    run_or_raise(athena, f"CREATE DATABASE IF NOT EXISTS {db}", wg)
    existing = _existing_tables(settings, db)

    for table in TPCH_TABLES:
        if table in existing:
            print(f"[ctas] {db}.{table} exists")
            continue
        prefix = f"{base_prefix}/{table}/"
        _delete_prefix(s3, bucket, prefix)  # CTAS needs an empty location (clears a failed earlier attempt)
        location = f"s3://{bucket}/{prefix}"

        if settings.table_format == "ICEBERG":
            props = (f"table_type = 'ICEBERG', location = '{location}', is_external = false, "
                     "format = 'PARQUET', write_compression = 'SNAPPY'")
        else:
            props = f"format = 'PARQUET', write_compression = 'SNAPPY', external_location = '{location}'"

        # Large tables are loaded in batches of source files: CTAS with the first batch, then INSERT INTO.
        # Filtering on "$path" makes Athena read only those files, so batching adds no scan cost,
        # and each statement stays well inside the 30 minute DML timeout.
        batches = _file_batches(s3, f"{raw_location}/{table}/")
        source = f"{settings.raw_database}.{table}"
        for i, files in enumerate(batches):
            where = "" if len(batches) == 1 else " WHERE \"$path\" IN (" + ", ".join(f"'{f}'" for f in files) + ")"
            if i == 0:
                sql = f"CREATE TABLE {db}.{table} WITH ({props}) AS SELECT * FROM {source}{where}"
            else:
                sql = f"INSERT INTO {db}.{table} SELECT * FROM {source}{where}"
            print(f"[ctas] {db}.{table} batch {i + 1}/{len(batches)} ({len(files)} files) ...", flush=True)
            try:
                result = run_or_raise(athena, sql, wg)
            except RuntimeError:
                if i > 0:  # drop the partial table so a re-run starts this table from scratch
                    run_query(athena, f"DROP TABLE IF EXISTS {db}.{table}", wg)
                raise
            print(f"[ctas] {table}: {result.total_ms / 1000:.1f}s, scanned {result.bytes_scanned / 1e9:.2f} GB")


def _file_batches(s3, location: str, max_bytes: int = BATCH_BYTES) -> list[list[str]]:
    """Group the files under an s3:// prefix into batches of at most max_bytes (at least one file each)."""
    bucket, prefix = location.removeprefix("s3://").split("/", 1)
    batches: list[list[str]] = [[]]
    size = 0
    for page in s3.get_paginator("list_objects_v2").paginate(Bucket=bucket, Prefix=prefix):
        for obj in page.get("Contents", []):
            if batches[-1] and size + obj["Size"] > max_bytes:
                batches.append([])
                size = 0
            batches[-1].append(f"s3://{bucket}/{obj['Key']}")
            size += obj["Size"]
    return batches


def _delete_prefix(s3, bucket: str, prefix: str) -> None:
    for page in s3.get_paginator("list_objects_v2").paginate(Bucket=bucket, Prefix=prefix):
        keys = [{"Key": o["Key"]} for o in page.get("Contents", [])]
        if keys:
            s3.delete_objects(Bucket=bucket, Delete={"Objects": keys, "Quiet": True})
