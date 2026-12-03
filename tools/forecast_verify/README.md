# Forecast verification

Checks how well each cloud model on the Clear Sky Chart (RDPS, ECMWF, HRRR) and SkyDisplay's GO / MAYBE / NO
did, against the cloud cover the [SkyConditions_90640](https://github.com/smartc/SkyConditions_90640) sensor
actually measured. The sensor's readings come from [CloudRoll](https://github.com/smartc/cloudroll). The results
show which models to trust, and what weights to set on the display's **Forecast** tab.

It runs on a Linux box beside CloudRoll, for example the OrangePi. Nothing on the display changes.

## How it works

- **`collect`** (every 20 minutes, from a systemd user timer):
  - Downloads `chart.gif` and keeps it if it changed. It decodes the same pixels the firmware does, for every
    hour, plus the column-0 time from the chart page.
  - Pulls the last three days of CloudRoll readings. For each hour, it stores the mean cloud cover from 30 minutes
    before to 30 minutes after, which is the time the chart's hourly forecast is valid for.
- **`report`** scores each night at each **lead time**, using the newest chart you would have seen then:

  | Lead time | Forecast used |
  |---|---|
  | day before | newest chart at 18:00 the day before |
  | morning of | newest chart at 06:00 that day |
  | evening of | newest chart at 18:00 that day |

  The times can be changed in `config.json`. Every chart is kept, so changing them later re-scores all past
  nights. `updates` shows when new charts actually appear, so the lead times can be lined up with the chart's
  real update times.

Only dark hours count (after astronomical twilight, from the chart's darkness row). The display scores the same
hours. A night is scored when the sensor saw at least 75% of its hours.

## Setup (on the CloudRoll machine)

Copy this folder to the machine, e.g. `scp -r tools/forecast_verify pi:~/projects/` (the rest of the repo isn't needed), then:

```sh
cd ~/projects/forecast_verify
cp config.example.json config.json
nano config.json          # chart ID, CloudRoll address, time zone, the display's scoring settings
~/projects/cloudroll/.venv/bin/python -I forecast_verify.py collect     # test once
sh install.sh             # systemd user timer, no sudo; uses CloudRoll's venv, or pass another python path
```

The script uses only the Python standard library and Pillow, so CloudRoll's virtual environment is enough. The
data goes into `forecast_verify.sqlite` next to the script, at about 30 KB per stored chart (a few MB a month).
The timer is a systemd user unit. It runs without you logged in if your account has lingering on (`loginctl show-user $USER -p Linger`). Each run's output is appended to `collect.log` next to the script.

### config.json

| Key | Meaning |
|---|---|
| `chart` | Chart ID or chart page URL, the same as on the display |
| `cloudroll_url` | CloudRoll's web address. `http://127.0.0.1:8090` on the same machine. |
| `timezone` | IANA zone. It sets the lead times and which night an hour belongs to: 00:00 to 11:59 counts as the night before. |
| `leads` | The lead times: `day` (0 = the night's own date, -1 = the day before) and a local `time` |
| `max_forecast_age_hours` | Skip a lead time if the newest chart then was older than this (for example, after an outage) |
| `min_samples_per_hour` | Sensor readings an hour needs before it counts (CloudRoll captures once a minute) |
| `scoring` | Copy of the display's Forecast tab: good-hour cloud and transparency, GO hours, one-model hours and weights. It is used to replay the display's verdicts. |

## Reading the results

```sh
python -I forecast_verify.py report             # last 60 nights
python -I forecast_verify.py nights --days 30   # night by night
python -I forecast_verify.py export pairs.csv   # every forecast hour beside the sensor's value
python -I forecast_verify.py updates --days 14  # when new charts appeared
```

`report` shows, for each lead time and model:

- **MAE**: the average gap between the forecast and the sensor, in cloud-cover percentage points.
- **Bias**: forecast minus sensor. A positive bias means the model forecasts more cloud than the sensor saw.
- **Clear hit**: of the hours the sensor saw clear, the share the model also called clear.
- **False clear**: of the hours the model called clear, the share that weren't clear.
- **Nights**: how often SkyDisplay's GO / MAYBE / NO, and each model on its own, matched the night the sensor
  recorded.
- **Suggested weights**: proportional to 1 / mean squared error, so a model with half the error gets four times
  the weight. The heaviest model is scaled to 10. Each lead time gets its own suggestion once every model has at
  least 30 hours. Treat these as a guide: weigh them against the night-level results and a few weeks of data.

`nights` lists each night's sensor verdict, its number of clear hours, and what each lead time said. Each lead
time also shows the longest clear run for each model (`R9 E0 H5` = RDPS 9 hours, ECMWF none, HRRR 5).

## Caveats

- **The sensor's cloud cover isn't the model's cloud cover.** The MLX90640 sees about 110° × 75° of sky around
  the zenith, and judges cloud by sky temperature. The models forecast total cloud for a grid cell several
  kilometres across, at every altitude. Thin high cloud that the sensor reads as nearly clear can be 100% in a
  model. Compare models with each other more than against the absolute numbers. The sensor's own calibration
  (its clear and overcast thresholds) shifts everything too.
- The sensor's verdict uses cloud only. The forecast verdicts also include the chart's transparency.
- The chart's own issue time isn't published. A chart's time is when `collect` first saw it, which is within
  20 minutes.
- Chart decoding is a copy of `firmware/SkyDisplay/forecast.cpp`. If Dark Dragons change the chart layout,
  `collect` stops with "chart layout changed", the same as the display does. Update both.
