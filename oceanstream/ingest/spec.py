"""The ingest spec: one run of one kind of data for one campaign (``oceanstream.ingest-spec/v1``).

The platform writes it; ``oceanstream ingest run --spec`` reads it. It names the bucket but
never holds its keys: those come from the environment (``storage.py``).
"""

from __future__ import annotations

import json
import re
from pathlib import Path
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

SCHEMA = "oceanstream.ingest-spec/v1"
Schema = Literal["oceanstream.ingest-spec/v1"]
DepthColours = Literal["stretch", "basemap"]
DataType = Literal["geotrack", "echodata", "adcp", "multibeam"]
DATA_TYPES: tuple[str, ...] = ("geotrack", "echodata", "adcp", "multibeam")

# Campaign and run ids become object-storage prefixes and pipeline names (hpc/flowlib.NAME_RE).
NAME_RE = re.compile(r"^[A-Za-z0-9_.-]+$")
DAY_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")
_PREFIX_PART = re.compile(r"^[A-Za-z0-9._=-]+$")

# Flags the run sets itself, so a spec cannot point the pipeline elsewhere.
RESERVED_FLAGS = frozenset(
    {
        "--storage-backend",
        "--s3-bucket",
        "--s3-prefix",
        "--s3-endpoint-url",
        "--s3-region",
        "--raw-source",
        "--raw-dir",
        "--raw-cache-dir",
        "--local-save",
        "--output-dir",
        "--output-container",
        "--cruise-id",
        "--start-date",
        "--end-date",
        "--upload-after",
        "--stop-after-stage",
        "--n-workers",
        "--memory-limit",
        "--parallel-workers",
        "--preset",
        "--waveform-mode",
        "--encode-mode",
        "--expected-categories",
        "--gps-dir",  # positions: the run passes the campaign's track data
        "--gps-container",
        "--gps-blob-path",
    }
)


def clean_prefix(value: str) -> str:
    """A key prefix without leading or trailing slashes; refuses empty parts and dot parts."""
    prefix = value.strip().strip("/")
    parts = prefix.split("/") if prefix else []
    if not parts or any(p in ("", ".", "..") or not _PREFIX_PART.match(p) for p in parts):
        raise ValueError(
            f"not a usable prefix: {value!r} (folder names of letters, digits, "
            "dots, dashes and underscores, separated by /)"
        )
    return prefix


def _days(values: list[str]) -> list[str]:
    bad = [d for d in values if not DAY_RE.match(d)]
    if bad:
        raise ValueError(f"days must be YYYY-MM-DD: {', '.join(bad)}")
    return sorted(set(values))


class StorageSpec(BaseModel):
    """The organisation's bucket. Its keys are not here."""

    model_config = ConfigDict(extra="forbid")

    endpoint: str
    region: str = ""
    bucket: str
    addressing: Literal["virtual", "path"] = "virtual"

    @field_validator("endpoint")
    @classmethod
    def _https(cls, v: str) -> str:
        v = v.strip().rstrip("/")
        if not v.startswith(("https://", "http://")):
            raise ValueError(
                "endpoint must be an http(s) URL, such as https://s3.waw3-1.cloudferro.com"
            )
        return v

    @field_validator("bucket")
    @classmethod
    def _bucket(cls, v: str) -> str:
        if not re.match(r"^[a-z0-9][a-z0-9.-]{1,61}[a-z0-9]$", v):
            raise ValueError(f"not a bucket name: {v!r}")
        return v


class StacSpec(BaseModel):
    """What the campaign's STAC Collections say about it."""

    model_config = ConfigDict(extra="forbid")

    title: str = ""
    description: str = ""
    license: str = "proprietary"
    keywords: list[str] = Field(default_factory=list)
    providers: list[dict[str, Any]] = Field(default_factory=list)
    # Links that go with the licence: its terms (rel "license") and the DOI to cite ("cite-as").
    links: list[dict[str, Any]] = Field(default_factory=list)
    # Set once the campaign is published: the public URL of the campaign prefix. Empty while
    # it is private, and links stay relative.
    public_base: str = ""

    def metadata(self) -> dict[str, Any]:
        """The top-level Collection fields to set (empty ones left out)."""
        out: dict[str, Any] = {"license": self.license}
        if self.title:
            out["title"] = self.title
        if self.description:
            out["description"] = self.description
        if self.keywords:
            out["keywords"] = self.keywords
        if self.providers:
            out["providers"] = self.providers
        if self.links:
            out["links"] = [dict(link) for link in self.links]
        return out


class GeotrackOptions(BaseModel):
    model_config = ConfigDict(extra="forbid")

    provider: str | None = None  # None: detect it from the files
    platform_id: str | None = None
    fill_positions_max_gap_minutes: float = Field(default=0.0, ge=0)
    pmtiles: bool = True


class EchodataOptions(BaseModel):
    model_config = ConfigDict(extra="forbid")

    days: list[str] = Field(default_factory=list)  # empty: every day found
    preset: str = ""  # a library preset of the echodata pipeline
    waveform_mode: Literal["CW", "BB"] = "CW"
    encode_mode: Literal["complex", "power", "auto"] = "complex"
    expected_categories: str = ""  # empty: the pipeline's default (long and short pulses)
    dask_workers: int = Field(default=2, ge=1, le=64)
    dask_memory: str = "20GB"
    pipeline_args: list[str] = Field(default_factory=list)
    # Where the pings' positions come from: the raw files' own GPS, or the campaign's processed
    # track data, for platforms whose echosounder files carry none (a Saildrone's, for one).
    positions: Literal["files", "track"] = "files"
    track_platform: str = ""  # the track data's platform_id; needed when it holds several

    @field_validator("days")
    @classmethod
    def _check_days(cls, v: list[str]) -> list[str]:
        return _days(v)

    @field_validator("track_platform")
    @classmethod
    def _platform_name(cls, v: str) -> str:
        if v and not NAME_RE.match(v):
            raise ValueError(f"not a platform name: {v!r}")
        return v

    @model_validator(mode="after")
    def _platform_needs_track(self) -> EchodataOptions:
        if self.track_platform and self.positions != "track":
            raise ValueError("track_platform is used only with positions 'track'")
        return self

    @field_validator("pipeline_args")
    @classmethod
    def _no_reserved(cls, v: list[str]) -> list[str]:
        reserved = sorted({a.split("=", 1)[0] for a in v} & RESERVED_FLAGS)
        if reserved:
            raise ValueError(f"the run sets these itself: {', '.join(reserved)}")
        return v

    @field_validator("preset")
    @classmethod
    def _preset_name(cls, v: str) -> str:
        if v and not NAME_RE.match(v):
            raise ValueError(f"not a preset name: {v!r}")
        return v


class AdcpOptions(BaseModel):
    model_config = ConfigDict(extra="forbid")

    transducer_depth_m: float = Field(default=7.0, ge=0)
    ensemble_interval_s: float = Field(default=120.0, gt=0)


class MultibeamOptions(BaseModel):
    model_config = ConfigDict(extra="forbid")

    days: list[str] = Field(default_factory=list)  # empty: every day found
    resolution_m: float = Field(default=1.0, gt=0)
    mosaic: bool = True
    tiles: bool = True
    depth_colours: list[DepthColours] = Field(
        default_factory=lambda: list[DepthColours](["stretch"])
    )

    @field_validator("days")
    @classmethod
    def _check_days(cls, v: list[str]) -> list[str]:
        return _days(v)

    @model_validator(mode="after")
    def _tiles_need_mosaic(self) -> MultibeamOptions:
        if self.tiles and not self.mosaic:
            raise ValueError("web tiles are drawn from the campaign mosaic: set mosaic too")
        return self


OPTIONS: dict[str, type[BaseModel]] = {
    "geotrack": GeotrackOptions,
    "echodata": EchodataOptions,
    "adcp": AdcpOptions,
    "multibeam": MultibeamOptions,
}


class IngestSpec(BaseModel):
    """One run: process the raw files under ``source_prefix`` into ``output_prefix``."""

    model_config = ConfigDict(extra="forbid", populate_by_name=True)

    schema_: Schema = Field(default="oceanstream.ingest-spec/v1", alias="schema")
    run_id: str
    campaign_id: str
    data_type: DataType
    storage: StorageSpec
    campaign_prefix: str  # <root>/<campaign>
    source_prefix: str  # under campaign_prefix, e.g. <campaign_prefix>/raw/echodata
    output_prefix: str  # under campaign_prefix, e.g. <campaign_prefix>/products/echodata
    options: dict[str, Any] = Field(default_factory=dict)
    stac: StacSpec = Field(default_factory=StacSpec)

    @field_validator("run_id", "campaign_id")
    @classmethod
    def _name(cls, v: str) -> str:
        if not NAME_RE.match(v):
            raise ValueError(f"{v!r}: letters, digits, dots, dashes and underscores only")
        return v

    @field_validator("campaign_prefix", "source_prefix", "output_prefix")
    @classmethod
    def _prefix(cls, v: str) -> str:
        return clean_prefix(v)

    @model_validator(mode="after")
    def _confined(self) -> IngestSpec:
        root = self.campaign_prefix + "/"
        for name in ("source_prefix", "output_prefix"):
            if not getattr(self, name).startswith(root):
                raise ValueError(f"{name} must be under the campaign prefix {root}")
        src, out = self.source_prefix + "/", self.output_prefix + "/"
        if src.startswith(out) or out.startswith(src):
            raise ValueError("source_prefix and output_prefix must not contain each other")
        OPTIONS[self.data_type].model_validate(self.options)  # refuse bad options early
        return self

    @property
    def typed_options(self) -> Any:
        return OPTIONS[self.data_type].model_validate(self.options)

    def run_prefix(self) -> str:
        return f"{self.campaign_prefix}/runs/{self.run_id}"

    @classmethod
    def load(cls, path: Path) -> IngestSpec:
        return cls.model_validate(json.loads(Path(path).read_text()))
