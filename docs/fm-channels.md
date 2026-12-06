# FM channels

EK80 WBT transceivers can transmit FM (chirp) pulses, and a cruise can switch a channel between CW and FM from file to file, or keep FM on one transducer while the others run CW. Until December 2026 the pipeline set aside every file with an FM ping (pulse category `broadband`), which on EX1903 Leg 2 meant 390 of its 426 GB. With `--fm-channels include` the Sv stage computes band-averaged Sv for each FM channel as well, next to the CW channels of the same files.

## What it needs

- **The echopype fork's `oceanstream-integration` branch as rebuilt on upstream main in December 2026** (`oceanstream-echopype` 0.11.1a4 or later, Python 3.12+). It carries upstream echopype's handling of mixed files (#1508): conversion writes power, complex CW and complex FM samples into separate beam groups and labels each in `Sonar/waveform_encode_descr`. Converted stores from earlier versions have no labels; `--reuse-converted` does not use them for EK80 files, which are converted again.
- **`--sv-per-file`.** Files of one day can have different beam-group layouts (power only, or power and complex FM), and echopype cannot combine those, so Sv is computed per file and joined.
- **A range bin (`--sv-range-bin-m`, e.g. 0.18).** FM samples are about 16 times denser than CW ones; binning puts both on the same grid before the join.

`oceanstream campaign create --from-catalogue` sets these flags for cruises the catalogue lists with FM or mixed pulses. Without `--fm-channels`, or with `skip`, processing is unchanged: files with FM pings stay in the `broadband` category.

## What it writes

An FM channel becomes a channel of its own, named after the transducer's channel with ` FM` added, e.g. `WBT 746998-15 ES70-7C FM`. Every channel carries three coordinates: `waveform_mode` (`CW` or `FM`), `transmit_frequency_start` and `transmit_frequency_stop` (the sweep, e.g. 45 and 90 kHz; a CW channel's nominal frequency). `frequency_nominal` stays the transducer's, 70 kHz.

Sv is band-averaged over the sweep after pulse compression, with the gains of the FrequencyPar table in the raw file; there is no Sv(f). Case-XML calibration (`--cal-params-file`) is not applied to FM channels, and absorption from CTD casts or the globe is taken at the band centre.

Downstream:

- **Presets.** A frequency can have FM tables, `[echodata.denoise.frequency_params.<Hz>.FM]` (all four filters, written out in full) and `[echodata.integration.<Hz>.FM]`. An FM channel without them uses the CW tables of its frequency. A preset without FM tables keeps its `params_sha256`. See [denoise-presets.md](denoise-presets.md).
- **Echograms** label the channel with its sweep, e.g. `WBT 746998-15 ES70-7C FM (45-90 kHz)`.
- **NASC GeoParquet** rows carry `frequency_nominal` and `waveform_mode` for every channel.
- **STAC** day items list `oceanstream:waveforms` (frequency, waveform and FM band) when the day has an FM channel, and the collection summarises the waveforms; items of CW-only days are unchanged.
- **`oceanstream hpc compare --shared-channels`** compares two runs on the channels both have, for a run with FM channels against one without.

## Known limits

- **Pings with transmit type `FMD`** are dropped by echopype during conversion without a warning. Count them on a new cruise before trusting a day's coverage.
- **WBT power channels and `tau_effective`.** Upstream echopype (#1621) computes the effective pulse duration of WBT power channels from the transmit signal, validated against Matecho and pyEcholab; the earlier fork used the nominal duration. On EX1903's 70 kHz WBT at 2.048 ms this raises Sv by 0.44 dB. Upstream's value is kept (decided 2026-12-06), so WBT power Sv from this version is higher than in products made with oceanstream-echopype 0.11.1a3 or earlier. When a power beam group holds GPT and WBT channels together, the computation fails for the whole group and every channel falls back to the nominal duration, with a warning.
- **The Denoise Lab** does not show FM channels yet.

The status of the fork against upstream is in `UPSTREAM_STATUS.md` on its `oceanstream-integration` branch.
