# Changelog

## 1.0.0 (2026-12-15)

- public release

## 1.0.0rc4 (2026-12-08)

EK80 FM channels, and the echopype fork rebuilt on upstream echopype. Install it by naming the version: `pip install "oceanstream==1.0.0rc4"`.

### Installation

- The `echodata` extra installs oceanstream-echopype 0.11.1a5, the fork's `oceanstream-integration` branch rebuilt on upstream echopype main in December 2026, which writes power, complex CW and complex FM samples into separate beam groups. It needs Python 3.12 or later, numpy 2.3, xarray 2026.1 and zarr 3; on Python 3.11 the extra installs without it. 1.0.0rc3 installed 0.11.1a3.
- pandas is held below 3: the pipeline has not been checked against pandas 3's copy-on-write and string dtype. 1.0.0rc3 accepted any pandas from 2.1.

### Echosounders (`process echodata`)

- Sv of EK80 WBT channels recorded as power is higher than with 1.0.0rc3. echopype now calibrates them with the effective pulse duration computed from the transmit signal (upstream echopype #1621), as it always did for complex samples; 0.11.1a3 used the nominal duration. The step is constant per channel, 10·log10(nominal / effective): about +4.1 dB where the ramp slope is 0.5, +0.9 dB at 0.10 and +0.4 to +0.5 dB at the usual small slopes. Complex channels move by +0.003 dB, and a power beam group holding GPT and WBT channels together keeps the nominal duration. Fixed dB levels in presets and in seabed detection (`background_noise_max`, the −40 and −25 dB seabed levels, the −10 dB clip) now meet a higher Sv on those channels, so denoising keeps more cells there.
- New, opt-in: FM channels. With `--fm-channels include`, `--sv-per-file` and a range bin (`--sv-range-bin-m`), the batch pipeline (`scripts/batch_processing/process_from_raw.py`, which `oceanstream hpc` runs) computes band-averaged Sv for the FM pings of EK80 files as a separate channel named `<channel> FM`, with `waveform_mode` and `transmit_frequency_start`/`transmit_frequency_stop` coordinates. The default, `skip`, leaves FM pings out as before. Presets can give FM channels their own `[echodata.denoise.frequency_params.<Hz>.FM]` and `[echodata.integration.<Hz>.FM]` tables; FM channels without them use the CW tables, and presets without them keep their hash. Echograms label the sweep, NASC GeoParquet rows carry `frequency_nominal` and `waveform_mode`, STAC day Items list `oceanstream:waveforms`, and `hpc compare --shared-channels` compares a run with FM channels against one without. `campaign create --from-catalogue` sets the flags for cruises the catalogue lists with FM pulses. See [docs/fm-channels.md](https://github.com/OceanStreamIO/oceanstream-cli/blob/main/docs/fm-channels.md).
- Joining per-file Sv no longer sorts and deduplicates the whole day when the files are in time order: each file only loses the ping it repeats from the one before. In 1.0.0rc3 a day of 160 FM files became a 3-million-task write.
- Joining per-file Sv takes the variables along `channel` alone, such as `frequency_nominal`, from every file. 1.0.0rc3 took them from the first file, so a channel missing from it lost them.
- NASC is computed one channel at a time, with the same results. For five channels of a 61,000-ping day, echopype's float64 intermediates passed 96 GiB.
- A beam group left empty by dropping passive channels is removed before the range crop, which failed on it. EX1903L2's first files hold a passive WBT 38 kHz alone in a complex group.
- CTD casts files are read one at a time. A day's pulse categories compute Sv in threads, and two HDF5 opens at once crashed the process on MareNostrum 5.

### Campaigns and STAC

- A campaign Collection links the Collections one folder below it, such as its ancillary data, as children on every rebuild.
- `metadata-overrides.json` in a campaign folder corrects catalogue fields (`catalogue`) and adds to the STAC Collection and ingest files (`stac`, `ingest`) whenever `campaign metadata` rewrites them.
- STAC day Items carry the Sv stores' note on sound speed and absorption as `processing:lineage`. A CTD file's note gives its title, its source and how many of its casts lie among the pings.

### Slurm clusters (`oceanstream hpc`)

- `publish-stac --no-items` rewrites only the Collection.
- `hpc-run.toml` takes `pipeline.ctd_file` and `pipeline.preset_file`, which are copied to the cluster, and `job.days_per_job`, which splits a node-mode cruise into several jobs. A globe casts file given as `--ctd-file` is named as the globe in the Sv note.
- Products are pushed to S3 as tar streams. 1.0.0rc3 opened an SSH channel per file, which moved TPOS 2023's full-resolution stores (about 4,800 files a day) at 6 MB/s.
- A transfer no longer fails when a file disappears while a folder is listed, as day markers do when the next job adds and removes them.
- A job counts as finished only when `sacct` gives a final state. While the login node cannot be reached or Slurm cannot say, the driver keeps waiting; 1.0.0rc3 could take the job as finished and free its raw files.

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
