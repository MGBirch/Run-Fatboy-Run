# Personal race planner for iPhone and Garmin

Build an iPhone Home Screen app that generates an editable plan for one running event and automatically delivers scheduled workouts to a compatible Garmin watch after you publish. Start with your first road race as the reference case. Keep the planner single-user and run the Garmin sync test before building the full interface.

## What the first version does

1. Enter the race distance and date, recent weekly mileage and longest run, available running days, preferred long-run day, and an optional recent race result or goal time.
2. Review a week-by-week calendar and open any session to see its warm-up, work intervals, recoveries, cool-down, and effort or pace targets. Move or skip a session and preview the change.
3. Tap **Publish plan** to send future workouts to Intervals.icu. Intervals.icu forwards the upcoming sessions to Garmin Connect. The watch receives them on its next normal sync, even if the planner is closed. Edits to a published plan should update the affected sessions when saved. [Intervals.icu Garmin sync guide](https://forum.intervals.icu/t/upload-planned-workouts-to-garmin-connect/1521)

## App and hosting

Use one small TypeScript web app with a mobile-first interface, a server-side API, and SQLite on persistent storage. Serve the interface and API from the same HTTPS address. Add a web app manifest, icons, and a standalone display mode so the planner can open from the iPhone Home Screen. Test in Safari and from the Home Screen icon. [Apple’s web app installation guide](https://support.apple.com/guide/iphone/open-as-web-app-iphea86e5236/27/ios/27)

Run it locally during development. For daily use, deploy it behind a single-user login on a small host with persistent storage and backups. A Raspberry Pi can run the same app behind private remote access and HTTPS if you prefer to host it at home. Keep the Intervals.icu key in server configuration. Use Intervals.icu’s own Garmin authorization screen to link the accounts. [Intervals.icu personal API authentication](https://forum.intervals.icu/t/api-access-to-intervals-icu/609)

## Build order

### 1. Prove the watch sync

- In Intervals.icu, connect Garmin and enable planned workout upload. Confirm the target watch supports structured running workouts.
- Write a small local script that uses the Intervals.icu personal API key to publish a uniquely named test **Run** with a warm-up, repeated intervals, recoveries and a pace range. Use a date within the current Garmin sync window. Check the workout first in Intervals.icu, then in Garmin Connect, then in the watch’s native workout player.
- Publish the same session twice using the same `external_id`, move it to a new day, then remove the test session. Check that duplicate and stale entries disappear throughout the chain after syncing. Also check that a workout initially outside the sync window appears when its date comes into range. Use the observed sync behaviour to decide whether publishing the full calendar once is sufficient. [Intervals.icu planned workout API](https://forum.intervals.icu/t/uploading-planned-workouts-to-intervals-icu/63624)
- If delivery fails, identify which hop fails before expanding the app. If the relay is unsuitable, test a model-specific FIT workout fallback and label it as manual delivery until automatic sync is demonstrated. [Garmin FIT workout format](https://developer.garmin.com/fit/file-types/workout)

### 2. Build the plan generator and calendar

- Start with the distance of your first race. Extend to other road distances after the first template holds up through a full plan review.
- Use deterministic rules and a small workout library. Anchor the plan to the event date and training baseline. Include easy runs, long runs, appropriate quality sessions and a taper. Flag short timelines or input combinations that cannot support a reasonable plan. Use effort guidance when there is too little recent performance data for pace targets.
- Save the race, training preferences, plan version and sessions. Give each session a stable ID that survives date changes. Keep scheduled dates as local calendar dates in the athlete’s timezone. Store distances and pace in consistent internal units and convert for display and publishing.
- Build three views for iPhone use: race setup, weekly calendar, and workout details. Allow edits before publishing. For later moves, flag conflicts such as closely spaced hard sessions and leave skipped mileage out of the remaining schedule.

### 3. Connect publishing to the planner

- Convert the planner’s workout steps into Intervals.icu workout text or FIT, using the format that passed the watch test. Send the plan’s future workouts to the Intervals.icu calendar and let Intervals.icu forward its supported upcoming window.
- Upsert by stable `external_id`, track remote IDs and the last published revision, and limit removals to workouts created by the planner. Serialize publishing so a delayed retry cannot overwrite a newer edit. Keep failed changes pending with a retry action.
- Show when a workout is pending, published to Intervals.icu, or failed. A successful API response confirms publication to Intervals.icu. The first watch test confirms device delivery separately.

### 4. Install and use it for the first race

- Open the private HTTPS address on your iPhone, add it to the Home Screen and test sign-in, plan generation, edits and publishing from the installed app.
- Generate a first-race plan, review its starting volume and key sessions, and verify several workout types on your watch. Test duplicate publishing, a moved session, an intentionally failed publish, and an unrelated calendar workout that stays in place.
- The first version is ready when you can publish and edit your plan from the iPhone, launch the scheduled session on your Garmin, and receive later scheduled sessions without reopening the planner.

## Later additions

Add manual completion and effort feedback first. If completed-run import becomes useful, use Garmin’s Personal API for read access. Start with suggested plan changes you review on the iPhone. Add scheduled checks on the same host or Pi when you want the planner to process completed runs while it is closed. [Garmin Personal API endpoints](https://developer.garmin.com/gc-developer-program/personal/swagger-docs)
