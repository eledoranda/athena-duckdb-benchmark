"""Delete everything `setup` created: workgroups, Glue databases, the bucket and its contents."""

from botocore.exceptions import ClientError

from bench import aws
from bench.config import Settings


def run(settings: Settings, confirmed: bool) -> None:
    bucket = aws.bucket_name(settings)
    targets = [
        f"workgroups {settings.workgroup_v3}, {settings.workgroup_duckdb} (and their query history)",
        f"Glue databases {settings.database}, {settings.raw_database} (and their tables)",
        f"S3 bucket {bucket} (all objects)",
    ]
    print("This deletes:\n  - " + "\n  - ".join(targets))
    if not confirmed:
        print("Dry run. Re-run with --yes to delete.")
        return

    athena = aws.client(settings, "athena")
    for wg in settings.workgroups.values():
        _ignore_missing(lambda: athena.delete_work_group(WorkGroup=wg, RecursiveDeleteOption=True))
        print(f"[workgroup] deleted {wg}")

    glue = aws.client(settings, "glue")
    for db in (settings.database, settings.raw_database):
        _ignore_missing(lambda: glue.delete_database(Name=db))
        print(f"[glue] deleted {db}")

    s3 = aws.session(settings).resource("s3")
    try:
        b = s3.Bucket(bucket)
        b.objects.all().delete()
        b.object_versions.all().delete()
        b.delete()
        print(f"[bucket] deleted {bucket}")
    except ClientError as e:
        if e.response["Error"]["Code"] != "NoSuchBucket":
            raise


def _ignore_missing(action) -> None:
    try:
        action()
    except ClientError as e:
        if e.response["Error"]["Code"] not in ("EntityNotFoundException", "InvalidRequestException"):
            raise
