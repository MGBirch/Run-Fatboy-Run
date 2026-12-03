# Run Fatboy Run

Generate a private training plan, edit the weekly schedule, and publish structured running workouts to Intervals.icu for delivery to Garmin Connect. The app supports road races from 5K to marathon. Training plans use your recent mileage and baseline race result to build toward a finish-time goal. Garmin splits can inform adjustments as you train.

## Start your own installation

Download the source ZIP or clone the repository, then open the directory containing `compose.yaml`. Each runner uses a separate checkout with its own database and configuration. Docker Compose builds the app from source.

```bash
install -d -m 700 data
cp .env.example .env
chmod 600 .env
```

Set `FITNESS_PASSWORD` to at least 12 characters in `.env` for the `runner` login, and set `FITNESS_TIMEZONE` for your training calendar. On Linux, set `FITNESS_UID` and `FITNESS_GID` to the owner of the data directory if they differ from 1000. Use a different `FITNESS_PORT` for each installation sharing a machine.

```bash
docker compose up -d --build
curl --fail http://127.0.0.1:8080/healthz
```

Open `http://127.0.0.1:8080` and sign in with your password. Use your configured port if you changed it. Enter your race and recent running manually to get started. Garmin activity import and Intervals.icu publishing are optional and use your own connections. Keep `.env`, `data/` and database backups private when sharing the source.

## Set up the same race as in Runna

Open your active Runna plan and check its race date and **Manage Plan** settings. Enter the same race distance, date, running days, long-run day and recent race result in Run Fatboy Run. If you’re already partway through the plan, enter the weekly mileage and longest run you can comfortably repeat now. The planner builds from your current baseline to race day. The volume and difficulty options adjust the progression and tempo work. [Runna’s training preferences guide](https://support.runna.com/en/articles/18483233-runna-labs-how-to-use-training-preferences)

## Run locally

From `Fitness`, run `python3 server.py` using Python 3.10+ and open `http://127.0.0.1:8080`. The planner works with or without an Intervals.icu connection. Data is saved in `data/fitness.sqlite`. Set `FITNESS_TIMEZONE` if your training calendar uses a timezone other than `Europe/London`. For interval-by-interval reviews on a local install, install the Garmin FIT SDK in a virtual environment and run the planner from there. Docker Compose installs it automatically.

```bash
python3 -m venv .venv
.venv/bin/python -m pip install -r requirements.txt
.venv/bin/python server.py
```

## How plans are generated

Plans start with conversational easy runs and a long run within your recent longest distance. Build weeks add controlled work and raise the weekly target by 2.5%, 3.5%, or 5% for Gradual, Steady, and Progressive, within the race's mileage cap. Every fourth build or race-specific week is an easy week at 80% of the preceding normal target. Long runs grow within the weekly budget and their own distance limits. [England Athletics on training paces](https://www.englandathletics.org/news/simplifying-the-running-jargon-training-pace-2/) · [Study on single-run distance increases](https://bjsm.bmj.com/content/59/17/1203)

For a marathon, **Use Garmin history** fills the baseline from the last 28 days of mileage and the longest run in the last 30 days. Edit either figure to include training Garmin missed. Use **Manage plan → Rebuild marathon mileage** to confirm a new baseline and rebuild the remaining full weeks. To use the new progression on a saved plan, open **Preview workout refresh**. It shows changes to weekly mileage, long runs, and workout steps. The refresh uses your saved mileage and long runs as ceilings and applies your choices to the same calendar entries.

The 5K and 10K plans rotate two tempo sessions with a faster interval session during the build. A 5K plan can develop from 5 × 400 m into 4 × 600 m and 4 × 800 m at race effort. A 10K progresses from 600 m to 1 km reps, and a half marathon from 1.5 km to 3 km reps. A marathon can progress from 2 km to 4 km of supported marathon-pace work inside selected long runs. Easy base and cutback weeks maintain mileage at conversational effort. [BAA 5K](https://www.baa.org/races/boston-5k/info-for-athletes/boston-5k-training/) · [BAA 10K](https://www.baa.org/races/boston-10k/info-for-athletes/b-a-a-10k-training/) · [BAA half marathon](https://www.baa.org/races/boston-half/info-for-athletes/boston-half-training/) · [BAA marathon](https://www.baa.org/races/boston-marathon/info-for-athletes/boston-marathon-training/)

Regular tempo and interval sessions have a 1.5 km warm-up and a 1.2 km cool-down. The taper includes race week and lasts one week for 5K, two weeks for 10K and half marathon, and three weeks for marathon. Its first week can include a 2 × 400 m race-effort tune-up with a 1.2 km warm-up and 1 km cool-down when there is enough time and mileage. [Endurance taper meta-analysis](https://journals.plos.org/plosone/article?id=10.1371%2Fjournal.pone.0282838) · [Recreational marathon taper study](https://pubmed.ncbi.nlm.nih.gov/34651125/)

## Connect your watch

In [Intervals.icu settings](https://intervals.icu/settings), connect Garmin, enable planned workout uploads for running, and create a personal API key in Developer Settings. Set `INTERVALS_API_KEY` in the server’s environment. In Bash you can enter the key without echoing it or saving it in shell history.

```bash
read -r -s -p 'Intervals.icu API key: ' INTERVALS_API_KEY
export INTERVALS_API_KEY
python3 garmin_check.py publish
```

The test publishes a disposable workout for tomorrow. Check Garmin Connect and then sync the watch. Confirm that the warm-up, three intervals, recoveries, pace ranges and cool-down appear. Use `python3 garmin_check.py publish --date YYYY-MM-DD` with another upcoming date to move it. Run `python3 garmin_check.py remove` when finished. Publishing again with the same test ID updates the existing event. [Garmin sync guide](https://forum.intervals.icu/t/upload-planned-workouts-to-garmin-connect/1521)

On the fēnix 7 Pro Solar, select **Run**, hold **MENU**, then open **Training → Training Calendar** to find the scheduled session. Keep Runna connected during the disposable test. If you switch to Run Fatboy Run after testing, pause Runna’s Garmin sync before publishing a full plan to avoid two schedules on the watch. [Garmin fēnix 7 series manual](https://www8.garmin.com/manuals/webhelp/GUID-C001C335-A8EC-4A41-AB0E-BAC434259F92/EN-GB/fenix_7_Series_OM_EN-US.pdf)

Start or restart `python3 server.py` in the same shell. Generate and review your plan, then tap **Publish plan**. Saved edits to a published plan also go to Intervals.icu. If an update fails, use the retry button. The planner reports confirmation from Intervals.icu. Check Garmin Connect and the watch for delivery.

Use **Cancel plan** to return to setup and remove the plan’s upcoming published workouts from Intervals.icu. Recorded activities and unrelated calendar events stay in place. If the cleanup request fails, use **Retry calendar cleanup**. Garmin Connect and the watch reflect the removal after they sync.

## Import completed runs and review pace

Create a Garmin Personal API key and set `GARMIN_PERSONAL_API_KEY` alongside your Intervals.icu key. Restart Run Fatboy Run after setting it. The app checks Garmin when you open it and reuses results synced within the past five minutes. **Sync Garmin** requests a fresh check. [Garmin Personal API FAQ](https://developer.garmin.com/gc-developer-program/personal/personal-faq/)

**Today** shows the scheduled workout or the next run on a rest day. **Schedule** shows the Monday-to-Sunday calendar and planned and completed distance. Tap a workout to see its steps and publishing status, preview a move or skip, or correct a Garmin match. Completed distance counts Garmin runs on the day you ran them. Choose **No match** to unlink a run. An automatic match requires an unambiguous run of roughly the planned distance on the scheduled date. Find Garmin sync and training reviews in **Insights**, and race forecasts, benchmarks, and publishing in **Plan**.

Use **Schedule → Adjust week** to mark unavailable days, request a reshuffle, or swap workouts. Preview the changes and mileage before saving. For a published plan, any unconfirmed updates or removals appear under **Pending Intervals.icu changes** in Schedule, where you can retry each one.

Matched runs get an automatic **Run review** with planned and actual distance, recorded time, and average pace. Start your scheduled interval workout on the watch to record its laps and steps. When those steps line up with the plan, the review compares each rep against its pace range and identifies short or missing reps. It shows the whole-run summary if the splits are unavailable. With the Garmin key configured, the server checks every 15 minutes while it is running, including when the app is closed. Set `GARMIN_SYNC_MINUTES=0` to use only app-open and manual sync.

Record your perceived effort and how you felt on Garmin when you save the run. Garmin sync adds both ratings to the matched workout’s **Run review** and uses them as your check-in. If Garmin has no effort score for the run, you can enter it in **Run review**.

**Pace Insights** looks for a pattern across three comparable tempo workouts with the current target range, complete Garmin splits and an effort check-in. Review and approve a suggested change to apply it. **Review tempo pace** also accepts a continuous race or time-trial result or a manual pace target. If the plan is already published, the app sends approved targets for future tempo reps to Intervals.icu under the existing workout IDs. Use **Retry Garmin update** if a change is pending. Easy runs and the easy portions of long runs use effort cues.

**Weekly review** compares the last completed Monday–Sunday marathon training week with your Garmin mileage. Use **This week’s schedule** to see your current training. Record how you recovered and whether scheduling caused you to miss runs, then preview the recommendation for the date range shown on the button.

Weekly review shows recorded splits from the previous week’s tempo, intervals or marathon-pace block.

Open **Easy pace** to enter a comfortable starting pace or confirm three recent easy runs and use the suggested range. Log how easy runs felt to get an updated suggestion in **Weekly review**. The range appears in the app, and the Garmin workout uses conversational effort.

## Race forecast and workout adjustments

Enter goal times and race or time-trial results as `m:ss` or `h:mm:ss`, such as `25:30` or `1:45:30`.

The plan preview shows your original finish-time goal, the working target, the benchmark estimate and a week-by-week progression. Enter a continuous race or time trial from the past 12 weeks when setting up the plan, or add an eligible Garmin activity or manual result under **Race forecast**. A recent result at your goal distance gets priority. For a marathon, the estimate can also use a 10K or half marathon and your recent weekly training distance. Conditional milestones depend on your training and future benchmark results. [Race-time prediction study](https://pmc.ncbi.nlm.nih.gov/articles/PMC5000509/#Sec24)

After a structured run syncs, **Latest workout review** considers its work splits, effort rating and comparable sessions. Two successful sessions can support a longer workout or a pace change of up to five seconds per kilometre within the current benchmark. Hard effort or repeated misses can support easing the next session. Use **Preview workout change** to review the dates and targets before approving. Published updates use the original Intervals.icu workout IDs.

If the evidence and remaining race-specific sessions suggest your goal is out of reach, the app shows a suggested pace and finish time. Choose **Keep goal** or preview and adopt the suggestion as your working target. Your original goal remains visible in the forecast.

## Deploy from GitHub to a Raspberry Pi

Download the source to the Pi or clone the repository using your GitHub access. Keep credentials, the database and backups in the private installation directory.

Use 64-bit Raspberry Pi OS, Docker Engine 28 or newer, and the Docker Compose plugin. `dpkg --print-architecture` should report `arm64`, and `docker compose version` should succeed. Sign the Pi and iPhone in to the same Tailscale network. [Docker installation for Debian and 64-bit Raspberry Pi OS](https://docs.docker.com/engine/install/debian/) · [Tailscale on iPhone](https://tailscale.com/docs/install/ios)

From the checkout on the Pi:

```bash
cd Fitness
mkdir -p data
chmod 700 data
cp .env.example .env
chmod 600 .env
```

Edit `.env` on the Pi. Set a strong `FITNESS_PASSWORD` of at least 12 characters for the `runner` login. Set `FITNESS_TIMEZONE` for your training calendar and add API keys for the services you use. If `id -u` or `id -g` differs from `1000`, set `FITNESS_UID` and `FITNESS_GID` to the numbers reported. Keep the data directory owned by that user.

```bash
docker compose config --quiet
docker compose up -d --build
docker compose ps
curl --fail http://127.0.0.1:8080/healthz
tailscale ip -4
```

Compose publishes the app on the Pi’s IPv4 addresses, including its LAN and Tailscale addresses. With Tailscale connected on your iPhone, open `http://<Pi-Tailscale-IP>:8080` in Safari using the IP from `tailscale ip -4` and the port from `FITNESS_PORT` if you changed it. Sign in as `runner`. The Pi needs to be online while you use Run Fatboy Run. Previously published workouts can still sync when it is offline. [Connecting to Tailscale devices](https://tailscale.com/docs/how-to/connect-to-devices)

For updates, run `git pull --ff-only` and `docker compose up -d --build` from the Pi checkout. The `data/` directory persists across rebuilds. To back up the database, stop the app with `docker compose stop`, copy `data/fitness.sqlite` to a private backup location, then run `docker compose start`. To restore, stop the service, save a copy of the current database, place the backup at `data/fitness.sqlite` with the configured ownership, then start the service. To move an existing desktop plan, stop the desktop server and transfer its database privately into the Pi’s `data/` directory before first startup.

## Add Run Fatboy Run to your iPhone Home Screen

Open the planner’s base address in Safari and sign in. Use **Share → Add to Home Screen → Open as Web App**, then tap **Add**. The icon opens the planner on **Today**. [Apple’s web app guide](https://support.apple.com/en-gb/guide/iphone/iphea86e5236/ios)

To see your run or rest day on the Home Screen itself, set up the small Scriptable widget.

1. Generate a widget token on the Pi with `python3 -c 'import secrets; print(secrets.token_hex(32))'`. Set `FITNESS_WIDGET_TOKEN` in `Fitness/.env` to that value and run `docker compose up -d --build` from `Fitness`. This token only reads the widget summary.
2. Use the Pi’s private Tailscale HTTPS address. If you use the Pi’s HTTP address now, run `tailscale serve --bg http://127.0.0.1:8080` on the Pi. Substitute your `FITNESS_PORT` if it differs. Follow the HTTPS enablement prompt if it appears, then use the `https://…ts.net` address printed by Serve. [Tailscale Serve](https://tailscale.com/docs/features/tailscale-serve)
3. Install Scriptable on the iPhone. In Safari, open the planner and go to **Plan → iPhone Home Screen → Scriptable widget script**. Copy the script into a new Scriptable script named **Run Fatboy Run**. The script is also available at `/iphone-widget.js` on your planner. [Scriptable for iPhone](https://apps.apple.com/gb/app/scriptable/id1405459188)
4. Run the script inside Scriptable and enter the HTTPS address and the widget token. Confirm the preview shows today’s schedule. Run the script again and choose **Change connection** to update either value.
5. On the Home Screen, add a small **Scriptable** widget. Edit it and select the **Run Fatboy Run** script. Tap the widget to open **Today** in your browser.

Keep Tailscale connected on the iPhone so the widget can reach the Pi. The widget requests updates every 30 minutes and at midnight in `FITNESS_TIMEZONE`. iOS schedules the actual refresh, so check the date shown on the tile if the schedule has changed. [Scriptable refresh behavior](https://scriptable.app/docs/reference/listwidget/#refreshafterdate)
