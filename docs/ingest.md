# Ingest: process raw data from an organisation's bucket

`oceanstream ingest` processes raw data that an organisation keeps in its own S3 bucket (a CloudFerro bucket, or an EDITO MinIO bucket), writes the products next to it and describes them in STAC. The OceanStream platform starts it as a Kubernetes Job, one Job per run, from an ingest spec; the same command runs anywhere with the bucket's keys.

## Layout in the bucket

Everything of a campaign sits under one prefix, `<root>/<campaign>`:

| Key | What |
|---|---|
| `raw/<type>/...` | The raw files, as the organisation uploaded them. |
| `products/<type>/...` | The products of each kind of data. |
| `products/<type>/collection.json` | Its STAC Collection (track data: `products/geotrack/stac/collection.json`). |
| `collection.json` | The campaign's STAC Collection, with a child per kind of data. |
| `runs/<run>/run-manifest.json` | What a run did and how it ended. |
| `runs/<run>/days/<day>.done` | Echosounder days a run finished, so a restarted Job skips them. |

Every STAC link is relative while the campaign is private. Publishing the campaign sets `stac.public_base` in the spec of its next run (or a republish), which adds absolute `self` and `root` links.

## The four kinds of data

| `data_type` | Reads | Writes |
|---|---|---|
| `echodata` | Simrad EK60/EK80 `.raw` (with `.idx`/`.bot`), a day at a time | The echodata pipeline's products per day (`<day>/`), Items and Collection by `stac.publish` |
| `geotrack` | Track and underway files (`.csv`, `.geocsv`, NMEA logged as `.txt`, SeaBird `.hex`, or `.tar.gz` archives of them) | GeoParquet, track tiles (PMTiles) and their STAC |
| `adcp` | Teledyne RDI `.raw` | `<name>_processed.nc` per file, an Item each |
| `multibeam` | Kongsberg `.all` and `.all.gz`, a day at a time (with the previous day's last file, for pings past midnight) | Soundings, grids and quick-looks per day, the campaign mosaic and its web tiles, an Item per day and one for the mosaic |

Not read yet: Kongsberg `.kmall`, Nortek `.ad2cp`, RDI files other than `.raw` (VMDAS/WinRiver `.ENR`, `.STA`, ...), and track data in `.nmea` files or `.zip` archives. `oceanstream ingest scan` lists them with a warning. Track, ADCP and echosounder files are staged into one folder, so two files of the same name in different folders stop the run.

## Commands

```bash
# What is under a prefix: kinds of data, instruments, days, sizes, and warnings.
oceanstream ingest scan --bucket oidc-someone --prefix oceanstream/c1/raw/echodata \
  --endpoint https://minio.dive.edito.eu --region waw3-1 --addressing path

# Process one spec.
oceanstream ingest run --spec spec.json --work-dir /work
```

Both read the bucket's keys from `AWS_ACCESS_KEY_ID` and `AWS_SECRET_ACCESS_KEY`. The endpoint and the addressing style come from the spec: `virtual` for CloudFerro, `path` for EDITO MinIO.

## The spec

```json
{
  "schema": "oceanstream.ingest-spec/v1",
  "run_id": "r-20261220-1",
  "campaign_id": "c1",
  "data_type": "echodata",
  "storage": {"endpoint": "https://s3.waw3-1.cloudferro.com", "region": "waw3-1",
              "bucket": "org-bucket", "addressing": "virtual"},
  "campaign_prefix": "oceanstream/c1",
  "source_prefix": "oceanstream/c1/raw/echodata",
  "output_prefix": "oceanstream/c1/products/echodata",
  "options": {"days": ["2026-05-01"], "preset": "tpos-sd-2023"},
  "stac": {"title": "Campaign one", "license": "CC-BY-4.0"}
}
```

The source and output prefixes must sit under the campaign prefix and must not contain each other. The options depend on the kind of data (`oceanstream/ingest/spec.py`): echosounder days, preset, waveform and encode modes, Dask workers and extra pipeline flags (flags that point the pipeline at storage are refused); track provider and platform; ADCP transducer depth and ensemble interval; multibeam days, grid resolution, mosaic, tiles and depth colours.

## Progress, results and exit codes

A run prints JSON lines on stdout (`event`: `start`, `scan`, `stage`, `part`, `upload`, `stac`, `done`, `error`) between the plain log of the modules it calls. The runner that started the Job forwards them to the platform. At the end it writes `runs/<run>/run-manifest.json` with the spec, the inventory, the outcome of each day or part, and the software version.

| Exit code | Meaning |
|---|---|
| 0 | Every part finished. |
| 3 | Finished, but some days failed: the manifest lists them. |
| 1 | Failed: the manifest's `error` says why. |
| 2 | The spec is not usable. |

## Image

`docker/Dockerfile.ingest` builds `ghcr.io/oceanstreamio/oceanstream-cli/ingest:sha-<commit>`, with the echodata pipeline, the ADCP and multibeam readers, tippecanoe and the pmtiles CLI. Its entrypoint is `oceanstream`.
