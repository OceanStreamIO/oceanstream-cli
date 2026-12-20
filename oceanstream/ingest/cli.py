"""``oceanstream ingest``: list what raw data a bucket holds, and process it from a spec."""

from __future__ import annotations

import json
import os
import tempfile
from pathlib import Path
from typing import Literal

import typer

app = typer.Typer(
    help="Process raw data held in an organisation's bucket (Kubernetes Jobs).",
    no_args_is_help=True,
)


@app.command("scan")
def scan_command(
    bucket: str = typer.Option(..., help="Bucket name."),
    prefix: str = typer.Option(..., help="Folder to list, e.g. <root>/<campaign>/raw/echodata."),
    endpoint: str = typer.Option(
        ...,
        envvar="OCEANSTREAM_S3_ENDPOINT",
        help="S3 endpoint URL, e.g. https://s3.waw3-1.cloudferro.com.",
    ),
    region: str = typer.Option("", help="S3 region, e.g. waw3-1."),
    addressing: str = typer.Option("virtual", help="virtual (CloudFerro) or path (EDITO MinIO)."),
) -> None:
    """Print, as JSON, what kinds of raw data are under a prefix, by day, with warnings."""
    from . import scan, storage  # noqa: PLC0415
    from .spec import StorageSpec  # noqa: PLC0415

    if addressing not in ("virtual", "path"):
        raise typer.BadParameter("virtual or path", param_hint="--addressing")
    style: Literal["virtual", "path"] = "path" if addressing == "path" else "virtual"
    target = StorageSpec(endpoint=endpoint, region=region, bucket=bucket, addressing=style)
    try:
        s3 = storage.client(target)
    except RuntimeError as e:
        typer.secho(f"✗ {e}", err=True, fg=typer.colors.RED)
        raise typer.Exit(1) from e
    typer.echo(json.dumps(scan.scan(s3, bucket, prefix), indent=1))


@app.command("run")
def run_command(
    spec_file: Path = typer.Option(
        ...,
        "--spec",
        exists=True,
        dir_okay=False,
        help="Ingest spec (oceanstream.ingest-spec/v1, JSON).",
    ),
    work_dir: Path | None = typer.Option(
        None,
        "--work-dir",
        envvar="OCEANSTREAM_WORK_DIR",
        help="Scratch for raw files and products (the Job's emptyDir); default a temporary folder.",
    ),
) -> None:
    """Stage, process, upload and catalogue one spec. Progress is printed as JSON lines.

    Exit codes: 0 done, 3 done with failed days, 1 failed (the manifest says why).
    """
    from pydantic import ValidationError  # noqa: PLC0415

    from . import run, storage  # noqa: PLC0415
    from .spec import IngestSpec  # noqa: PLC0415

    try:
        spec = IngestSpec.load(spec_file)
    except (ValidationError, ValueError) as e:
        typer.secho(
            f"✗ {spec_file} is not a usable ingest spec:\n{e}", err=True, fg=typer.colors.RED
        )
        raise typer.Exit(2) from e
    if work_dir is None:
        work_dir = Path(
            tempfile.mkdtemp(prefix=f"ingest-{spec.run_id}-", dir=os.environ.get("TMPDIR"))
        )
    try:
        s3 = storage.client(spec.storage)
    except RuntimeError as e:
        typer.secho(f"✗ {e}", err=True, fg=typer.colors.RED)
        raise typer.Exit(1) from e
    manifest = run.run(spec, work_dir, s3=s3)
    raise typer.Exit(run.exit_code(manifest))
