# Fitness race planner

Generate a private training plan, edit the weekly schedule, and publish structured running workouts to Intervals.icu for delivery to Garmin Connect. The app supports road races from 5K to marathon. It uses a rules-based template and an optional recent race result for tempo targets. A goal time is displayed on the plan as a reference.

## Set up the same race as in Runna

Open your active Runna plan and check its race date and **Manage Plan** settings. Enter the same race distance, date, running days, long-run day and recent race result in Fitness. If you’re already partway through the plan, enter the weekly mileage and longest run you can comfortably repeat now. Fitness builds from your current baseline to race day. The volume and difficulty options adjust the local generator’s progression and tempo work. [Runna’s training preferences guide](https://support.runna.com/en/articles/18483233-runna-labs-how-to-use-training-preferences)

## Run locally

From `Fitness`, run `python3 server.py` using Python 3.10+ and open `http://127.0.0.1:8080`. The planner works with or without an Intervals.icu connection. Data is saved in `data/fitness.sqlite`. Set `FITNESS_TIMEZONE` if your training calendar uses a timezone other than `Europe/London`. For interval-by-interval reviews on a local install, install the Garmin FIT SDK in a virtual environment and run the planner from there. Docker Compose installs it automatically.

```bash
python3 -m venv .venv
.venv/bin/python -m pip install -r requirements.txt
.venv/bin/python server.py
```

## How plans are generated

Recent weekly mileage sets the starting weekly target, within the cap for the chosen race distance. The volume setting controls how quickly it builds. The planner schedules lighter weeks during the build and cuts mileage near race day. It caps the first long run using your longest recent run and grows it on your preferred day.

The planner gives the remaining mileage to the other running days. Easy runs closer after a demanding day get less distance. An eligible tempo session gets a larger share and includes a warm-up, 400 m efforts, 250 m jog recoveries and a cool-down. The planner spaces tempo work from the long run and uses the difficulty setting to set its frequency or limit the number of reps. A recent race result supplies an estimated tempo pace range. Without one, the sessions use effort cues.

The calendar shows each run’s total distance, including the easy sections of an interval workout. Open a run to see the individual steps. Restart the server and generate a new plan to use changes to the generator on a plan you already saved. Review the replacement before publishing it.

## Connect your watch

In [Intervals.icu settings](https://intervals.icu/settings), connect Garmin, enable planned workout uploads for running, and create a personal API key in Developer Settings. Set `INTERVALS_API_KEY` in the server’s environment. In Bash you can enter the key without echoing it or saving it in shell history.

```bash
read -r -s -p 'Intervals.icu API key: ' INTERVALS_API_KEY
export INTERVALS_API_KEY
python3 garmin_check.py publish
```

The test publishes a disposable workout for tomorrow. Check Garmin Connect and then sync the watch. Confirm that the warm-up, three intervals, recoveries, pace ranges and cool-down appear. Use `python3 garmin_check.py publish --date YYYY-MM-DD` with another upcoming date to move it. Run `python3 garmin_check.py remove` when finished. Publishing again with the same test ID updates the existing event. [Garmin sync guide](https://forum.intervals.icu/t/upload-planned-workouts-to-garmin-connect/1521)

On the fēnix 7 Pro Solar, select **Run**, hold **MENU**, then open **Training → Training Calendar** to find the scheduled session. Keep Runna connected during the disposable test. If you switch to Fitness after testing, pause Runna’s Garmin sync before publishing a full plan to avoid two schedules on the watch. [Garmin fēnix 7 series manual](https://www8.garmin.com/manuals/webhelp/GUID-C001C335-A8EC-4A41-AB0E-BAC434259F92/EN-GB/fenix_7_Series_OM_EN-US.pdf)

Start or restart `python3 server.py` in the same shell. Generate and review your plan, then tap **Publish plan**. Saved edits to a published plan also go to Intervals.icu. If an update fails, use the retry button. The planner reports confirmation from Intervals.icu. Check Garmin Connect and the watch for delivery.

Use **Cancel plan** to return to setup and remove the plan’s upcoming published workouts from Intervals.icu. Recorded activities and unrelated calendar events stay in place. If the cleanup request fails, use **Retry calendar cleanup**. Garmin Connect and the watch reflect the removal after they sync.

## Import completed runs and review pace

Create a [Garmin Personal API key](https://developer.garmin.com/gc-developer-program/personal/personal-faq/) and set `GARMIN_PERSONAL_API_KEY` alongside your Intervals.icu key. Restart Fitness after setting it. The two keys are for separate services. Fitness checks Garmin when you open the app, reusing results synced within the past five minutes. **Sync Garmin** requests a fresh check.

**This Week** shows the full Monday-to-Sunday calendar and totals for planned and completed distance. Completed distance counts Garmin runs on the day you actually ran them. Tap a scheduled workout to review its steps, confirm a match, or correct it. Choose **No match** to unlink a run. An automatic match requires an unambiguous run of roughly the planned distance on the scheduled date.

Matched runs get an automatic **Run review** with planned and actual distance, recorded time, and average pace. Start your scheduled interval workout on the watch to record its laps and steps. When those steps line up with the plan, the review compares each rep against its pace range and identifies short or missing reps. It shows the whole-run summary if the splits are unavailable. With the Garmin key configured, the server checks every 15 minutes while it is running, including when the app is closed. Set `GARMIN_SYNC_MINUTES=0` to use only app-open and manual sync.

After a continuous race or time trial, open **Review tempo pace** and choose the imported run, or enter the race distance and finish time directly. Use only the result for the uninterrupted effort. Fitness excludes known interval workouts and checks Garmin workout details before using an imported run. Interval performance is shown in the separate **Run review**. Applying the pace suggestion updates future tempo efforts. If your plan is already published, Fitness sends the new targets to Intervals.icu under the existing workout IDs. Use **Retry or update sync** if a publish is pending. Easy and long runs continue to use effort cues.

## Deploy from GitHub to a Raspberry Pi

Keep `Fitness/` inside your private GitHub repository. Review staged files with `git status --short` before publishing. The `.env` file, database, and backups stay on your machine. Clone the repository on the Pi using your normal GitHub SSH access or a read-only deploy key.

Use 64-bit Raspberry Pi OS, Docker Engine 28 or newer, and the Docker Compose plugin. `dpkg --print-architecture` should report `arm64`, and `docker compose version` should succeed. Sign the Pi and iPhone in to the same Tailscale network. [Docker installation for Debian and 64-bit Raspberry Pi OS](https://docs.docker.com/engine/install/debian/) · [Tailscale on iPhone](https://tailscale.com/docs/install/ios)

From the checkout on the Pi:

```bash
cd Fitness
mkdir -p data
chmod 700 data
cp .env.example .env
chmod 600 .env
```

Edit `.env` on the Pi. Set a strong `FITNESS_PASSWORD` of at least 12 characters for the `runner` login. Enter your two API keys and keep `FITNESS_TIMEZONE=Europe/London` for a UK training calendar. If `id -u` or `id -g` differs from `1000`, set `FITNESS_UID` and `FITNESS_GID` to the numbers reported. Keep the data directory owned by that user.

```bash
docker compose config --quiet
docker compose up -d --build
docker compose ps
curl --fail http://127.0.0.1:8080/healthz
sudo tailscale serve --bg http://127.0.0.1:8080
```

Follow any Tailscale prompts to enable HTTPS. Open the private address printed by Serve in iPhone Safari, sign in as `runner`, and choose **Add to Home Screen → Open as Web App**. Test on mobile data with Tailscale connected. The Pi needs to be online while you use Fitness. Previously published workouts can still sync when it is offline. [Tailscale Serve](https://tailscale.com/docs/reference/tailscale-cli/serve) · [Apple’s web app guide](https://support.apple.com/guide/iphone/open-as-web-app-iphea86e5236/27/ios/27)

For updates, run `git pull --ff-only` and `docker compose up -d --build` from the Pi checkout. The `data/` directory persists across rebuilds. To back up the database, stop Fitness with `docker compose stop`, copy `data/fitness.sqlite` to a private backup location, then run `docker compose start`. To restore, stop the service, save a copy of the current database, place the backup at `data/fitness.sqlite` with the configured ownership, then start the service. To move an existing desktop plan, stop the desktop server and transfer its database privately into the Pi’s `data/` directory before first startup.
