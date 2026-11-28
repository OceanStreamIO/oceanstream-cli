# LCI-90i Winch Monitoring System

The LCI-90i is a line control instrument made by Measurement Technology Northwest (MTNW). It displays the tension, speed and payout of a winch's wire, and is used on US academic research vessels. R2R archives log its Remote Data (`RD`) records.

## Variables

| Variable | Unit | Description |
|----------|------|-------------|
| `tension_lbs` | lbf | Wire tension |
| `wire_speed_mps` | m/s | Wire speed: the record's m/min divided by 60, with the sign of the payout's rate of change |
| `wire_out_m` | m | Wire payout; the sign of wire paid out depends on the display's setup |

The units are those set on the display. The R2R winch logs of R/V Roger Revelle carry lbf, m/min and m: on RR2205, the speed divided by 60 follows the rate of change of the payout.

## R2R Data Format

Each line holds the logger's timestamp and one `RD` record, protocol 1 of the LCI-90 manual (section 6.6.4):

```
<timestamp_logged> <RS><SOH><LAN ID>RD,<display time>,<tension>,<speed>,<payout>,<checksum>
```

Example:
```
2022-06-14T06:25:23.876888Z 03RD,2022-05-14T16:17:36.502,-0000168,00000000,-00004.8,2839
```

Tension -168 lbf, speed 0 m/min, payout -4.8 m. Each value field is 8 characters, zero-filled, with an optional leading minus sign and as many decimals as fit. The checksum is the sum of the ASCII values of every character from the LAN ID up to and including the comma before it; records that fail it, and lines cut short, are skipped. The display's clock can be off by hours or more; `time` is the logger's.

**Note**: The RS (Record Separator, 0x1E) and SOH (Start of Header, 0x01) control characters appear between the logged timestamp and the LAN ID. Lines are typically terminated with `\r\n\n`.

## Processing

The `oceanstream.sensors.processors.lci90i` module provides:

- `parse_winch_line(line)` - Parse one logged `RD` record, or return None
- `parse_winch_file(file_path)` - Parse a single winch data file into records
- `winch_raw_processor(data_dir, ...)` - Convert winch files to CSV format

## Usage Example

```python
from pathlib import Path
from oceanstream.sensors.processors.lci90i import parse_winch_file

records = parse_winch_file(Path("winch_lci90i_rr_trawl-2022-07-01"))

for r in records[:5]:
    print(f"Time: {r['time']}, Payout: {r['wire_out_m']:.1f} m, Tension: {r['tension_lbs']:.0f} lbf")
```

## R2R Archives

Winch data archives from R2R are identified by:
- Filename pattern: `*_winch.tar.gz`
- `R2R-DeviceType: winch` in bag-info.txt
- `R2R-DeviceModel: Markey DUTW-9-11` (or similar model), the winch the LCI-90i monitors
