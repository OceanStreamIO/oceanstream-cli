# Changelog

## 1.0.0rc3 (2026-12-02)

Fixes to 1.0.0rc2. Install it by naming the version: `pip install "oceanstream==1.0.0rc3"`. The `echodata` extra still installs oceanstream-echopype 0.11.1a3.

- `process geotrack report` and `generate_report` count the latitude and longitude partitions, and list `lat_bin` and `lon_bin` among the columns, with every PyArrow version. With PyArrow 25 or later, 1.0.0rc2 reported 0 partitions and left the two columns out.
- The sensor catalogue loads its definitions in sorted order: the sensors of a processing report and the `instruments` of a STAC collection come in the same order on every file system.
- `process geotrack convert` prints `has no spatial coordinates, will attempt interpolation` only for a file that has no positions once the provider has renamed its columns. 1.0.0rc2 printed it for a file with `lat` and `lon`, which the generic provider reads as positions.

## 1.0.0rc2 (2026-11-28)

Fixes to 1.0.0rc1. Install it by naming the version: `pip install "oceanstream==1.0.0rc2"`. The `echodata` extra still installs oceanstream-echopype 0.11.1a3.

- `process echodata convert --compute-sv` computes Sv after conversion, calibration and enrichment, writing `<name>_Sv.zarr` to `<output-dir>/sv` (`<output-dir>/<campaign>/echodata/sv` with `--campaign-id`). 1.0.0rc1 accepted the flag and ignored it.
- `detect_seabed(method="blackwell")` follows Blackwell et al. (2019) and echopy: squared averaged angles flag the seabed, and Sv patches above the median Sv of the flagged samples, and at least `tSv`, that touch them are seabed. Defaults are echopy's (`ttheta` 702, `tphi` 282, `wtheta` 28, `wphi` 52) except `tSv`, -55 dB. 1.0.0rc1 stopped with an IndexError on Sv stores as echopype writes them, ignored `tSv` and put the seabed at `r0`.
- The background noise filter removes samples at or below the noise estimate. 1.0.0rc1 put them only in its second mask, which `apply_denoising` ignores, and kept them.
- `compute_sv` lets echopype use the per-ping sound speed that `enrich_environment` writes. 1.0.0rc1 passed its mean.
- `load_env_from_geoparquet` filters `time_range` on time columns without a zone, reads single files missing a mapped column, uses `storage_options`, and reads `https://` files.
- `process echodata convert --enrich-environment` without `--geoparquet-dir` is a usage error. 1.0.0rc1 skipped the enrichment.
- `read_ad2cp_velocity` reads AD2CP Average records beam by beam, as Nortek stores them; it takes cells, beams, coordinate system and velocity scaling from each record, and reads files with 12-byte packet headers. On echopype's Signature test files its velocity, amplitude and correlation match echopype's. 1.0.0rc1 read the data cell by cell.
- The LCI-90i winch parser reads the RD record as the LCI-90 manual defines it: tension (lbf), speed (m/min, written as `wire_speed_mps` in m/s) and payout (`wire_out_m`, m), and skips records whose checksum fails. 1.0.0rc1 read tension ÷ 1000 as payout, speed as `turns`, payout as speed and the checksum as tension; the `turns` column is gone.
- `from oceanstream.echodata import save_sv_to_azure` and the package's other storage names import again; in 1.0.0rc1 they raised ImportError. The local storage backend (`use_local_storage`, `use_azure_storage`, `is_local_storage`), dropped from `oceanstream.echodata.storage` in July 2026, is restored. `list_campaign_data` lists `{container}/{campaign_id}`, where the save functions write; 1.0.0rc1 looked under `{container}/echodata/{campaign_id}`.
- `convert_raw_file(save_zarr=False)` returns the EchoData and writes nothing. 1.0.0rc1 returned the path of a store it had not written.
- NMEA logs: rows stamped on a whole second keep their time. 1.0.0rc1 wrote them without a fraction, and in a log with fractional stamps, such as a 10 Hz log, those rows or the others lost their time.
- NMEA logs of the same name in one run, such as `data/gnss.txt` in two archives, are converted to separate CSVs. 1.0.0rc1 wrote both to one CSV and lost the first log's rows.

## 1.0.0rc1 (2026-11-22)

Release candidate for 1.0.0. Changes since 0.1.1 (January 2026). Install it by naming the version: `pip install "oceanstream==1.0.0rc1"`.

### Installation

- Python 3.13 is supported (3.11 to 3.13).
- `pip install oceanstream` installs everything track and sensor processing needs: geopandas, shapely, pynmea2 and seabirdscientific are core dependencies. The `geotrack` and `geo` extras are removed. `pip install "oceanstream[geotrack]"` still installs the package, with a pip warning that the extra does not exist.
- seabirdscientific is held at 2.7.0 to 2.7.8. Later 2.7 and 2.8 releases pin NumPy 2.0 and SciPy 1.13, which have no Python 3.13 wheels, and 3.x changes the hex reader's return type.
- The `echodata` extra installs OceanStream's echopype fork, published as [oceanstream-echopype](https://pypi.org/project/oceanstream-echopype/) 0.11.1a3. It provides the `echopype` module, so uninstall upstream `echopype` first.
- The `adcp`, `multibeam` and `norsoop` extras install their readers. `multibeam` needs Python 3.12 or later.
- `oceanstream.__version__` reports the installed version.

### Tracks and sensors (`process geotrack`)

- New providers: CMEMS, EMODnet, EMSO, NorSOOP, OceanLab, OOI and PLOCAN. `oceanstream providers` lists them all.
- SeaBird CTD `.hex` files are converted with calibrated values.
- Output files carry a WKB point `geometry` column and GeoParquet 1.1 metadata (CRS84), so `geopandas.read_parquet` and GIS tools read the positions directly.
- PMTiles are written inside each campaign folder (`<campaign>/tiles/track.pmtiles`). Several campaigns in one output folder no longer share a file. `--pmtiles-maxzoom` and `tiles --output-dir` take effect; without a max zoom, tippecanoe chooses one from the track density.
- `--nmea-sentence-types GGA,RMC` keeps only the listed sentences.
- A conversion keeps the description, licence and other fields given to `campaign create`, and every later conversion updates `campaign.json`.
- `--force-reprocess` replaces a campaign's rows instead of appending duplicates. `--dry-run` leaves existing partitions in place.

### Echosounders (`process echodata`)

- EK60 files, EK80 complex and power data, and EK80 channels that ping in turn are converted and calibrated. Calibration comes from Saildrone `.xlsx` files, Echoview `.ecs` files (Python) or the raw files.
- `convert --enrich-environment --geoparquet-dir` adds per-ping temperature, salinity and sound speed from a geotrack campaign. Sound speed and absorption can also come from CTD casts.
- Denoising has a preset library (`process echodata presets`), Ryan et al.'s (2015) transient-noise detector and an experimental quantile background-noise estimator. `drop_noisy_pings(drop_threshold=0)` keeps pings with nothing removed.
- Seabed detection picks the leading edge of the seabed echo and masks every cell below the line.
- MVBS and NASC take their integration layer from the preset, count cells below the noise as zero, and export NASC as GeoParquet.
- Echograms close recording gaps and draw the seabed line.
- `EchodataProcessor.run()` runs the chain from raw files to echograms. Stores can be on local disk, S3 or Azure.

### Multibeam (`process multibeam`)

- New: Kongsberg `.all` files are gridded with themachinethatgoesping into per-day soundings (Parquet), bathymetry and backscatter grids (COG with VRT) and quick-looks. `--mosaic` combines the days, and `--tiles` renders the mosaic as PMTiles.

### ADCP (`process adcp`)

- New: Teledyne RDI `.raw` files become ensemble-averaged velocity profiles in NetCDF. In Python, Nortek AD2CP files are read and their echo amplitude converted to Sv.

### Campaigns

- `campaign argo` collects the Argo float profiles inside a campaign's extent into GeoParquet.
- `campaign create --from-catalogue` describes a cruise from a raw-data catalogue. `campaign metadata`, `days`, `gps` and `mirror` write its STAC and ingest metadata, list its days, build its GPS file and copy its raw files to a bucket.

### Slurm clusters (`oceanstream hpc`)

- New: runs the echosounder pipeline on a Slurm cluster over SSH. It stages raw data, submits days as job arrays or a whole cruise as one job, pushes the products to S3 and publishes STAC. See [docs/hpc.md](https://github.com/OceanStreamIO/oceanstream-cli/blob/main/docs/hpc.md).
