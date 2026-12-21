"""Rebuilding a Collection keeps the campaign's metadata."""

from __future__ import annotations

import json
from pathlib import Path

import fsspec

from oceanstream.stac.publish import kept_metadata, publish, water_lineage
from oceanstream.stac.tracks import track_features


def _item(day: str, geometry: dict | None = None) -> dict:
    return {
        "type": "Feature", "id": day, "bbox": [1.0, 2.0, 3.0, 4.0], "geometry": geometry,
        "properties": {"oceanstream:day": day, "start_datetime": f"{day}T00:00:00Z",
                       "end_datetime": f"{day}T23:59:00Z", "oceanstream:frequencies": [38000.0]},
        "assets": {},
    }


def _root(tmp_path: Path) -> Path:
    root = tmp_path / "products" / "X"
    for day in ("2022-06-21", "2022-06-22"):
        (root / day).mkdir(parents=True)
        (root / day / "item.json").write_text(json.dumps(_item(day)))
    return root


META = {"title": "X (R/V Test)", "license": "CC0-1.0", "keywords": ["acoustics"],
        "providers": [{"name": "NOAA NCEI", "roles": ["host"]}],
        "oceanstream:platform": {"name": "Test", "type": "research_vessel"},
        "links": [{"rel": "cite-as", "href": "https://doi.org/10.1/x"}]}


def test_metadata_is_applied_then_kept_on_a_plain_rebuild(tmp_path: Path) -> None:
    root = _root(tmp_path)
    coll = publish(str(root), "X", metadata=META, nasc_export=False)
    assert coll["license"] == "CC0-1.0" and coll["title"] == "X (R/V Test)"
    assert coll["summaries"]["oceanstream:days"] == ["2022-06-21", "2022-06-22"]

    # A later run that passes no metadata (e.g. the Prefect flow) keeps it.
    again = publish(str(root), "X", nasc_export=False)
    assert again["license"] == "CC0-1.0"
    assert again["oceanstream:platform"] == META["oceanstream:platform"]
    rels = [link["rel"] for link in again["links"]]
    assert rels.count("cite-as") == 1 and rels.count("item") == 2



def test_a_child_collection_is_linked_on_every_rebuild(tmp_path: Path) -> None:
    root = _root(tmp_path)
    (root / "ancillary").mkdir()
    (root / "ancillary" / "collection.json").write_text(json.dumps(
        {"type": "Collection", "id": "X-ancillary", "title": "X ancillary sensor data"}))
    for metadata in (META, None):  # with the campaign's metadata, then a plain rebuild
        coll = publish(str(root), "X", metadata=metadata, nasc_export=False)
        children = [link for link in coll["links"] if link["rel"] == "child"]
        assert children == [{"rel": "child", "href": "./ancillary/collection.json",
                             "type": "application/json", "title": "X ancillary sensor data"}]
        assert coll["summaries"]["oceanstream:days"] == ["2022-06-21", "2022-06-22"]


def test_a_collection_id_names_the_collection_and_its_items(tmp_path: Path) -> None:
    root = _root(tmp_path)
    assert publish(str(root), "X", nasc_export=False)["id"] == "X"  # MN5: the cruise's own
    # The ingest's echosounder Collection sits below the campaign's, so it needs another id.
    coll = publish(str(root), "X", ["2022-06-21"], collection_id="X-echodata", nasc_export=False)
    item = json.loads((root / "2022-06-21" / "item.json").read_text())
    assert coll["id"] == "X-echodata" and item["collection"] == "X-echodata"
    assert item["id"] == "X_2022-06-21"


def _store(root: Path, name: str, attrs: dict, v2: bool = False) -> None:
    store = root / name
    store.mkdir(parents=True)
    if v2:
        (store / ".zattrs").write_text(json.dumps(attrs))
    else:
        (store / "zarr.json").write_text(json.dumps({"zarr_format": 3, "attributes": attrs}))


def test_water_lineage_comes_from_the_sv_stores_note(tmp_path: Path) -> None:
    fs = fsspec.filesystem("file")
    day, root = "2024-04-10", str(tmp_path)
    assert water_lineage(fs, root, day) == ""  # no stores
    _store(tmp_path / day, f"{day}--short_pulse.zarr", {"environment": "From 8 CTD casts"})
    _store(tmp_path / day, f"{day}--short_pulse--mvbs.zarr", {"environment": "not the Sv's"})
    assert water_lineage(fs, root, day) == "Water properties: From 8 CTD casts"
    _store(tmp_path / day, f"{day}--long_pulse.zarr", {"environment": "From 8 CTD casts"}, v2=True)
    assert water_lineage(fs, root, day) == "Water properties: From 8 CTD casts"  # one note
    other = "2024-04-11"
    _store(tmp_path / other, f"{other}--long_pulse.zarr", {"environment": "Globe"})
    _store(tmp_path / other, f"{other}--short_pulse.zarr", {"environment": "Casts"})
    assert water_lineage(fs, root, other) == (
        "Water properties: long_pulse: Globe | short_pulse: Casts")
    _store(tmp_path / "2024-04-12", "2024-04-12--short_pulse.zarr", {})  # the raw files' water
    assert water_lineage(fs, root, "2024-04-12") == ""


def test_kept_metadata_drops_generated_fields() -> None:
    old = {"type": "Collection", "id": "X", "extent": {}, "summaries": {}, "assets": {},
           "license": "CC0-1.0", "links": [{"rel": "item", "href": "./a"},
                                           {"rel": "related", "href": "https://x"}]}
    assert kept_metadata(old) == {"license": "CC0-1.0",
                                  "links": [{"rel": "related", "href": "https://x"}]}


def test_track_features_skip_items_without_positions() -> None:
    line = {"type": "LineString", "coordinates": [[0, 0], [1, 1], [2, 2]]}
    items = {"a/item.json": _item("2022-06-21", line), "b/item.json": _item("2022-06-22")}
    coll = {"links": [{"rel": "item", "href": "./a/item.json"},
                      {"rel": "item", "href": "./b/item.json"}]}
    feats = track_features(coll, items.__getitem__, "ncei_x")
    assert len(feats) == 1
    assert feats[0]["properties"] == {
        "date": "2022-06-21", "time_start": "2022-06-21T00:00:00Z",
        "time_end": "2022-06-21T23:59:00Z", "point_count": 3,
        "feature_type": "echodata_track", "campaign_id": "ncei_x"}
