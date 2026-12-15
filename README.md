# Street Speed Camera

A home-built speed camera that watches the road in front of the house, measures the speed of every passing vehicle, and shows it all on a Home Assistant dashboard. Everything runs locally: no cloud, no subscriptions, no license plate reading.

It started as "how many cars drive past each day?" and turned into a full speed camera. Built with [Home Assistant](https://www.home-assistant.io/), [Frigate](https://frigate.video/) and a small Python service, with the help of Claude AI.

> Screenshots go here (dashboard, fastest-car photos, detection page).

## What it measures

- Every vehicle on the street: cars, SUVs, pickups, trucks, buses, motorcycles
- Speed (mph), direction (eastbound / westbound), estimated length and size class
- How many drivers are over the limit, 5+ over and 10+ over
- Traffic by hour, by day and over 30 days
- How well detection works by day vs at night, and why cars get missed

For each measured vehicle it stores: time, speed, direction, length, size class, vehicle type (optional model), the Frigate event (snapshot + clip) and a sub label on the event such as `34 mph east medium`.

## How it works

```
 4K camera ──> Frigate (AI object tracking, 25 fps) ──> speed.py ──> Home Assistant
                 finds and tracks each car              computes mph     REST sensors + dashboard
```

1. **Frigate** detects and tracks each vehicle and records its path through the picture.
2. **`speed.py`** polls Frigate every 15 s for finished car events. For each one it takes the path points that fall between two landmarks on the near curb (here a utility pole and a pine tree, **65 ft apart**, measured on a satellite map) and fits a straight line of position over time (least squares). Slope = feet per second = mph.
3. Quality rules throw out bad tracks: too few points, too short a span, too long a time, points outside the road band, implausible speeds. Night uses slightly looser rules because headlight glare makes boxes jumpy, and "night" comes from the sun's position, not the clock.
4. Each lane gets its own correction factor, because the far lane looks smaller and slower than the near lane.
5. Results go into SQLite (`data/speeds.db`) and CSV (`data/speeds.csv`). A small built-in web server answers `GET /stats` (all the summaries) and `GET /cars?hours=N` (raw list).
6. **Home Assistant** polls `/stats` every 15 s with the REST integration and shows it on the dashboard.

Frigate's own built-in speed estimate didn't work for this view (the street is a thin strip far from the camera, so a 1-pixel wobble is several feet), which is why the speed maths lives in `speed.py`. It uses only left-right travel along the road and ignores up/down jitter.

## Hardware and software

| Part | What was used |
|---|---|
| Camera | Reolink 4K camera, through a Reolink NVR |
| Server | Small NAS with an Intel N100, running Docker |
| Object detection | Frigate 0.18, OpenVINO on the Intel iGPU, SSDLite MobileNet v2 |
| Speed calculator | `speed/speed.py`: Python 3.12, standard library only (no pip installs) |
| Dashboard | Home Assistant 2026.12 (REST sensors, tile, gauge, markdown, statistics and history cards) |

## Accuracy (on the original camera)

Calibrated with GPS test drives (a GPS logger app on a phone, matched to camera events by time):

| Pass | GPS | Camera |
|---|---|---|
| Eastbound | 28.4 mph | 28.3 mph |
| Westbound | 27.9 mph | 28.0 mph |
| Eastbound | 30.6 mph | 30.6 mph |

Vehicle length was calibrated with a compact SUV of known length (15.2 ft), which now reads 15.2–15.3 ft in both lanes.

**These results belong to one specific camera view.** Every value that depends on where the camera is, how far away the road is and the viewing angle has been left **blank** in this repo. You fill them in for your own view (below). Until you do, the speed service starts but measures nothing, and its log tells you which values are missing.

## Files

```
docker-compose.yaml                        Frigate + the speed service
.env.example                               camera password + time zone (copy to .env)
frigate/config.example.yml                 Frigate template (fill in the >>> FILL IN parts)
speed/speed.py                             the speed calculator + /stats web server
speed/settings.example.json                YOUR camera's numbers (copy to speed/data/settings.json)
home-assistant/packages/speed_camera.yaml  all the REST sensors
home-assistant/dashboard/speed-camera-dashboard.json  the dashboard (2 views)
```

## What you need

### Hardware

- **A camera that sees the street from the side**, so cars cross the picture left to right. It must offer an **RTSP stream** (most security cameras do; some need it switched on in the camera's own app or web page). 4K helps a lot if the road is far away; 25+ frames per second helps too.
- **A computer that stays on 24/7** to run Docker: a NAS that supports Docker (Synology, UGREEN, QNAP, Unraid...), a mini PC, or a Linux server. Frigate needs some help for object detection: an Intel processor with built-in graphics (like the N100 used here), a Google Coral, or an Nvidia graphics card. See [Frigate's hardware guide](https://docs.frigate.video/frigate/hardware).
- **A phone** for the calibration test drive.

### Software

Everything is free.

| Software | Needed? | What it's for | Where to get it |
|---|---|---|---|
| **Docker** with **Docker Compose** | Required | Runs Frigate and the speed calculator in containers | Built into most NAS systems (Synology "Container Manager", UGREEN "Docker", Unraid). On Linux: [Docker Engine](https://docs.docker.com/engine/install/). On Windows/Mac: [Docker Desktop](https://www.docker.com/products/docker-desktop/) works for testing, but a Linux machine or NAS is better for 24/7 use and graphics acceleration. |
| **Frigate** (0.14 or newer; written for 0.18) | Required, **installed automatically** | Finds and tracks the cars | Docker downloads it from `docker-compose.yaml`. Nothing to install by hand. |
| **Python** | Required, **installed automatically** | Runs `speed.py` | Docker downloads the official `python:3.12-alpine` image. `speed.py` uses only Python's built-in libraries, so there's nothing to `pip install`. |
| **Home Assistant** (2024.10 or newer) | Required | Sensors and dashboard | Any install type (Home Assistant OS, Container, Supervised). [Installation guide](https://www.home-assistant.io/installation/). The dashboard uses only built-in cards: **no HACS or custom cards needed**. |
| **A text editor** | Required | Editing the config files | Anything that saves plain text: [VS Code](https://code.visualstudio.com/), Notepad++, or Home Assistant's "File editor" / "Studio Code Server" add-ons. Avoid Word. |
| **A web browser** | Required | Frigate's and Home Assistant's web pages | Any modern browser. |
| **Your camera's own app** | Usually | Switching on RTSP and finding the stream address | From the camera maker. |
| **A satellite map** | Required once | Measuring the distance between your two landmarks | [Google Maps](https://maps.google.com) satellite view: right-click → *Measure distance*. |
| **An image viewer that shows pixel positions** | Required once | Reading `x_a`, `x_b`, `y_min`, `y_max` from a snapshot | Windows Paint (position shows in the bottom bar), GIMP, Photoshop, or Preview on Mac (Tools → Show Inspector). |
| **A GPS logger app** | Recommended | Calibration test drive | Any app that records speed with timestamps, e.g. "GPS Logger" (Android) or "GPS Tracks" (iPhone). |
| MQTT broker | **Not needed** | | Home Assistant reads the speed service directly over HTTP. |

### Skills and time

About an hour for setup, plus a test drive for calibration. You should be comfortable copying files to a server, editing YAML/JSON files, and running `docker compose up -d`. No programming is needed.

## Setup checklist

Work through these in order. Everything you must enter yourself is listed in the table in step 3.

1. **Get the files onto your server** (for example `/docker/frigate/`), keeping the folder layout. Create `speed/data/` and `frigate/config/`.
2. **Frigate.**
   - Copy `.env.example` to `.env` and enter your camera password and time zone.
   - Copy `frigate/config.example.yml` to `frigate/config/config.yml` and fill in every `>>> FILL IN`: your detector and your camera's stream addresses.
   - Run `docker compose up -d`, open Frigate (`http://<server>:8971`) and check that passing cars get a box and are tracked across the street.
   - Optional, once it works: draw motion masks and object masks in Frigate's UI so trees, your yard and parked cars are ignored.
3. **Your camera's numbers.** Copy `speed/settings.example.json` to `speed/data/settings.json` and fill in:

   | Setting | What to enter | How to find it |
   |---|---|---|
   | `x_a` | x position (0–1) of landmark A, on the near curb at the **left** | Pick something fixed you can see: a pole, tree, mailbox, driveway edge. Open a Frigate snapshot and divide the landmark's pixel x by the picture width. |
   | `x_b` | x position (0–1) of landmark B, on the near curb at the **right** | Same way. Choose landmarks as far apart as you can while the road between them is fully visible. |
   | `len_ft` | real distance from A to B along the road, in feet | Google Maps: right-click > *Measure distance*, on satellite view. Or a tape measure. |
   | `y_min` | top of the road band (0–1): where the **bottom** of a car's box sits in the **far** lane | Look at a few car snapshots in Frigate: pixel y of the box bottom divided by picture height. Go a little above the highest one. |
   | `y_max` | bottom of the road band: where the bottom of a car's box sits in the **near** lane | Same, a little below the lowest one. |
   | `speed_limit` | your street's limit in mph | The sign on your street. |
   | `moving_right_is_eastbound` | `true` if cars moving right in the picture head east, `false` if west | Check a map. The two directions are always called eastbound / westbound. |
   | `latitude`, `longitude` | optional, rough (1 decimal) | Used only for sunrise/sunset; leave 0 to use fixed night hours (5 PM–7 AM). |

   The service checks the file every 15 s and starts measuring as soon as everything is filled in. No restart is needed. Watch `speed/data/speed.log`, or `docker logs frigate-speed`.

   Everything else (minimum points, night rules, size classes...) has a sensible default and only needs changing if you're tuning.
4. **Check it.** Open `http://<server>:8090/stats` and `http://<server>:8090/cars?hours=1`. After a few cars you should see speeds. In Frigate, measured events get a sub label like `27 mph east medium`.
5. **Home Assistant sensors.** Copy `home-assistant/packages/speed_camera.yaml` into your `packages` folder (needs `homeassistant: packages: !include_dir_named packages` in `configuration.yaml`). Replace `YOUR_SERVER_IP`, check the configuration and restart.
6. **Dashboard.** Create a new dashboard, open the raw configuration editor and paste in `speed-camera-dashboard.json` (JSON is valid YAML). Change the "30 mph" wording in the headings to your limit.
7. **"Fastest car" photos and the live snapshot.** These five photo cards are Generic Camera entities (`camera.street_fastest_car`, `_2` … `_5`). Add each one via *Settings → Devices & services → Add integration → Generic Camera* with this still image URL (change `[0]` to `[1]` … `[4]` for the others, and `YOUR_SERVER_IP`):

   ```
   {% set t = state_attr('sensor.street_traffic_details', 'top5_6h') %}{% if t %}http://YOUR_SERVER_IP:5000/api/events/{{ t[0].event_id }}/snapshot.jpg?bbox=1&timestamp=1{% else %}http://YOUR_SERVER_IP:5000/api/driveway/latest.jpg{% endif %}
   ```

   The "Driveway" picture card uses `camera.driveway_snapshot`. Point it at any camera entity that shows your street, or add one more Generic Camera with `http://YOUR_SERVER_IP:5000/api/driveway/latest.jpg`.
8. **Calibrate** (next section). Until you do, expect speeds to be off by up to ~20%, especially in the far lane.

### Calibrating

All corrections go in `speed/data/settings.json`. When you change it, every stored car is recalculated.

- **Speed:** drive past at a steady speed with a GPS logger app running, a few times in each direction. For each direction: factor = GPS speed ÷ camera speed. Set `eastbound_factor` / `westbound_factor` (start: 1.0). The far lane usually reads slow, because cars there look smaller and move fewer pixels.
- **Size:** drive a car of known length past. Factor = real length ÷ length shown (in `/cars?hours=1`, field `length_ft`, after the speed factor). Set `eastbound_length_factor` / `westbound_length_factor` (0 = use the speed factor).
- Size classes (from the detection box length): small (up to 15 ft), medium (15–21 ft, sedans/SUVs/minivans), large (21–27 ft, pickups and full-size vans), very large (27 ft+, trucks); motorcycles and buses keep Frigate's label. The thresholds are `size_*_max_ft` in `speed.py`.

### Troubleshooting

| Symptom | Likely cause |
|---|---|
| Log says "Waiting for settings" | A required value in `speed/data/settings.json` is still `null`. |
| Cars are tracked in Frigate but never get a speed | Check the Detection tab of the dashboard. "Outside the zone" = `x_a` / `x_b` / `y_min` / `y_max` don't match where cars really are. "Lost the car" = Frigate gives too few positions: raise fps, use a bigger detect size, improve night lighting. |
| Parked cars get counted | Add object masks in Frigate (above the far curb, below the near curb). |
| Directions are swapped | Flip `moving_right_is_eastbound`. |
| Speeds consistently high or low | Check `len_ft`, then calibrate the lane factors with a GPS drive. |
| Nothing in Home Assistant | Open `http://<server>:8090/stats` from another device. If it loads, check `YOUR_SERVER_IP` in `speed_camera.yaml`. |

## The dashboard

**Street view**
- **Right now:** last vehicle passed, last speed measured, speed gauge, direction, size, type, driveway snapshot (every 30 s)
- **Today:** vehicles counted, cars with a speed, average, median, 85th percentile, 10 mph pace
- **Over the limit:** over 30, 35+, 40+, fastest today, fastest in the last 24 hours
- **Last hour:** vehicles counted, cars with a speed, average
- **Last 30 days:** vehicles seen, cars measured, average, 85th percentile, over 30 / 35+ / 40+
- **Speed spread:** how many cars fall in each speed range
- **By direction:** eastbound vs westbound average, hour-by-hour table
- **Fastest 5, last 6 hours:** ranked table plus a photo of each car
- **Vehicles:** trucks & buses (27 ft+), pickup-size (21–27 ft), vehicle mix
- **Trends:** speeds over 24 h, speed by hour (7 days), vehicles per hour and per day, share over the limit (7 days)
- **Detection:** day and night measurement rate, calculator health

**Detection view**
- Share of cars that got a speed, day and night, 24 h and 7 days
- Where cars are lost: Frigate lost the car, outside the zone, or rejected by the quality rules
- Day vs night breakdown, day-by-day and hour-by-hour tables

## Privacy

It does not read license plates or identify people. It only measures speed, direction and size. Everything stays on the local server; Frigate keeps video for 7 days and snapshots for 14. Check your local laws before pointing a camera at a public road, and keep the dashboard private.

## Credits

Built in Home Assistant with the help of Claude AI, which wrote the speed calculator, the dashboard and the sensors, and helped calibrate everything along the way. Uses the excellent open-source [Frigate](https://github.com/blakeblackshear/frigate) and [Home Assistant](https://github.com/home-assistant/core).

## License

MIT, see [LICENSE](LICENSE).
