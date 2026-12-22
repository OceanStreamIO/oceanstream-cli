"""An in-memory bucket with the boto3 calls `oceanstream.ingest` makes, and spec helpers."""

from __future__ import annotations

import io
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pytest

from oceanstream.ingest.spec import IngestSpec

BUCKET = "org-bucket"
ROOT = "oceanstream/c1"

# First bytes of each kind of .raw file (see ingest.scan.magic).
EK80 = b"\x00\x00\x10\x00XML0" + b"\x00" * 24
EK60 = b"\x00\x00\x10\x00CON0" + b"\x00" * 24
RDI = b"\x7f\x7f" + b"\x00" * 30


class FakeS3:
    """Objects in a dict; lists in pages of two so paging is exercised."""

    def __init__(self, objects: dict[str, bytes] | None = None) -> None:
        self.objects: dict[str, bytes] = dict(objects or {})
        self.ranged: list[str] = []

    def get_paginator(self, name: str) -> Any:
        assert name == "list_objects_v2"
        objects = self.objects

        class _Pages:
            def paginate(self, Bucket: str, Prefix: str) -> Iterator[dict[str, Any]]:  # noqa: N803
                assert Bucket == BUCKET
                keys = sorted(k for k in objects if k.startswith(Prefix))
                if not keys:
                    yield {}
                for i in range(0, len(keys), 2):
                    yield {
                        "Contents": [{"Key": k, "Size": len(objects[k])} for k in keys[i : i + 2]]
                    }

        return _Pages()

    def get_object(self, Bucket: str, Key: str, Range: str | None = None) -> dict[str, Any]:  # noqa: N803
        data = self.objects[Key]
        if Range:
            self.ranged.append(Key)
            start, end = Range.removeprefix("bytes=").split("-")
            data = data[int(start) : int(end) + 1]
        return {"Body": io.BytesIO(data)}

    def head_object(self, Bucket: str, Key: str) -> dict[str, Any]:  # noqa: N803
        return {"ContentLength": len(self.objects[Key])}

    def download_file(self, Bucket: str, Key: str, Filename: str) -> None:  # noqa: N803
        Path(Filename).write_bytes(self.objects[Key])

    def upload_file(self, Filename: str, Bucket: str, Key: str) -> None:  # noqa: N803
        self.objects[Key] = Path(Filename).read_bytes()

    def put_object(self, Bucket: str, Key: str, Body: bytes, **_: Any) -> dict[str, Any]:  # noqa: N803
        self.objects[Key] = Body
        return {}

    def delete_object(self, Bucket: str, Key: str) -> dict[str, Any]:  # noqa: N803
        assert Bucket == BUCKET
        self.objects.pop(Key, None)
        return {}

    def under(self, prefix: str) -> list[str]:
        return sorted(k for k in self.objects if k.startswith(prefix))


def make_spec(data_type: str, options: dict[str, Any] | None = None, **over: Any) -> IngestSpec:
    data: dict[str, Any] = {
        "schema": "oceanstream.ingest-spec/v1",
        "run_id": "r1",
        "campaign_id": "c1",
        "data_type": data_type,
        "storage": {"endpoint": "https://s3.example.org", "region": "waw3-1", "bucket": BUCKET},
        "campaign_prefix": ROOT,
        "source_prefix": f"{ROOT}/raw/{data_type}",
        "output_prefix": f"{ROOT}/products/{data_type}",
        "options": options or {},
        "stac": {"title": "Campaign one", "license": "CC-BY-4.0"},
    }
    data.update(over)
    return IngestSpec.model_validate(data)


@pytest.fixture
def s3() -> FakeS3:
    return FakeS3()
