import argparse
from datetime import datetime, timedelta
from getpass import getpass, GetPassWarning
import os
import warnings
from zoneinfo import ZoneInfo

from intervals import Intervals, PublishError
from planner import parse_date, step, workout


def main():
    parser = argparse.ArgumentParser(description="Publish, move or remove a disposable Garmin test workout.")
    parser.add_argument("action", choices=("publish", "remove"))
    parser.add_argument("--date", help="Workout date in YYYY-MM-DD. Defaults to tomorrow.")
    parser.add_argument("--test-id", default="garmin-check", help="Reuse the same identifier when moving or removing.")
    parser.add_argument("--prompt-key", action="store_true", help="Read the API key from a hidden terminal prompt.")
    args = parser.parse_args()
    key = os.environ.get("INTERVALS_API_KEY", "").strip()
    if args.prompt_key:
        try:
            with warnings.catch_warnings():
                warnings.simplefilter("error", GetPassWarning)
                key = getpass("Paste your Intervals.icu API key: ").strip()
        except (EOFError, GetPassWarning):
            parser.error("Use an interactive terminal to enter the key privately.")
    if not key:
        parser.error("Provide a key with --prompt-key or set INTERVALS_API_KEY in your local shell.")
    zone = ZoneInfo(os.environ.get("FITNESS_TIMEZONE", "Europe/London"))
    today = datetime.now(zone).date()
    client = Intervals(key)
    try:
        if args.action == "remove":
            client.remove([{"id": args.test_id}])
            print("Removal requested. Check the Garmin calendar and watch after the next sync.")
            return
        day = parse_date(args.date) if args.date else today + timedelta(days=1)
        if day < today:
            raise ValueError("Pick today or a future date within the Garmin sync window.")
        item = workout(day, "Run Fatboy Run Garmin test", [step("Warm up", 1200),
            *([step("Controlled tempo", 400, [300, 325]), step("Easy jog", 250)] * 3),
            step("Cool down", 1200)])
        item["id"] = args.test_id
        if client.send([item]).get(f"fitness-{args.test_id}") is None:
            raise PublishError("Intervals.icu did not confirm the test workout.")
        print(f"Published Run Fatboy Run Garmin test for {day}. Check Garmin Connect, then sync your watch.")
    except (ValueError, PublishError) as error:
        parser.exit(1, f"{error}\n")


if __name__ == "__main__":
    main()
