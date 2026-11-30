// Run Fatboy Run for Scriptable. Run once inside Scriptable to connect your planner.
const settingsKey = "run-fatboy-run.widget";
const refreshInterval = 30 * 60 * 1000;
const dateFormat = new Intl.DateTimeFormat("en-GB", {
  weekday: "short", day: "numeric", month: "short", timeZone: "UTC",
});
const formatDate = (date) => dateFormat.format(new Date(`${date}T00:00:00Z`));
const formatDistance = (metres) => `${Number((metres / 1000).toFixed(2))} km`;

async function configure(settings) {
  const dialog = new Alert();
  dialog.title = "Connect Run Fatboy Run";
  dialog.message = "Enter the planner’s Tailscale HTTPS address and widget token.";
  dialog.addTextField("https://your-pi.example.ts.net", settings?.origin ?? "");
  dialog.addSecureTextField("Widget token", settings?.token ?? "");
  dialog.addAction("Save");
  dialog.addCancelAction("Cancel");
  if (await dialog.presentAlert() < 0) return settings;

  const origin = dialog.textFieldValue(0).trim().replace(/\/$/, "");
  const token = dialog.textFieldValue(1).trim();
  if (!/^https:\/\/[a-z0-9.-]+(?::\d{1,5})?$/i.test(origin) || !/^[\x21-\x7e]+$/.test(token)) {
    const error = new Alert();
    error.title = "Check the address and token";
    error.message = "Use the HTTPS address without a page path, and paste the widget token from your Pi.";
    error.addAction("OK");
    await error.presentAlert();
    return settings;
  }
  const updated = {origin, token};
  Keychain.set(settingsKey, JSON.stringify(updated));
  return updated;
}

async function fetchToday(settings) {
  const request = new Request(`${settings.origin}/api/widget/today`);
  request.headers = {Authorization: `Bearer ${settings.token}`};
  request.timeoutInterval = 8;
  request.onRedirect = () => null;
  const body = await request.loadString();
  const code = request.response.statusCode;
  if (code === 401) return {title: "Check widget token", detail: "Update it in Scriptable."};
  if (code === 404) return {title: "Widget unavailable", detail: "Check the planner’s widget setup."};
  if (code !== 200) throw new Error("Planner unavailable");

  const data = JSON.parse(body);
  const date = formatDate(data.date);
  const midnight = Date.parse(data.nextMidnight);
  switch (data.status) {
    case "workout": {
      const {completed, kind, metres, actualMetres} = data.workout;
      const distance = formatDistance(metres);
      if (completed) {
        const planned = `Planned ${distance}`;
        const detail = Number.isFinite(actualMetres) ? `Ran ${formatDistance(actualMetres)}\n${planned}` : planned;
        return {date, midnight, completed, title: "✓ Run complete", detail};
      }
      return {date, midnight, title: kind, detail: distance};
    }
    case "rest": {
      const next = data.nextWorkout;
      return {date, midnight, title: "Rest day", detail: next
        ? `Next · ${formatDate(next.date)}\n${next.kind} · ${formatDistance(next.metres)}` : "No upcoming runs"};
    }
    case "no_plan":
      return {date, midnight, title: "No active plan", detail: "Open the planner to get started."};
    case "finished":
      return {date, midnight, title: "Plan finished", detail: "No upcoming runs"};
    default:
      throw new Error("Unexpected schedule state");
  }
}

function addLine(widget, value, font, colour, lines) {
  const line = widget.addText(value);
  line.font = font;
  line.textColor = new Color(colour);
  line.lineLimit = lines;
  line.minimumScaleFactor = 0.75;
}

function renderWidget(summary, settings) {
  const widget = new ListWidget();
  widget.backgroundColor = new Color(summary.completed ? "#101915" : "#111318");
  widget.setPadding(13, 13, 13, 13);
  const now = Date.now();
  const refresh = Number.isFinite(summary.midnight) ? Math.min(summary.midnight, now + refreshInterval) : now + refreshInterval;
  widget.refreshAfterDate = new Date(Math.max(now, refresh));
  if (settings) widget.url = `${settings.origin}/#today`;

  addLine(widget, summary.date || "Run Fatboy Run", Font.semiboldSystemFont(12), "#9ba6b4", 1);
  widget.addSpacer(7);
  addLine(widget, summary.title, Font.boldSystemFont(21), summary.completed ? "#a3c4ad" : "#f2f4f8", 2);
  if (summary.detail) {
    widget.addSpacer(5);
    addLine(widget, summary.detail, Font.systemFont(12), "#b9c0cb", 3);
  }
  return widget;
}

async function run() {
  let settings = Keychain.contains(settingsKey) ? JSON.parse(Keychain.get(settingsKey)) : null;
  if (config.runsInApp && settings) {
    const menu = new Alert();
    menu.title = "Run Fatboy Run";
    menu.addAction("Preview widget");
    menu.addAction("Change connection");
    menu.addCancelAction("Cancel");
    const action = await menu.presentSheet();
    if (action < 0) return;
    if (action === 1) settings = await configure(settings);
  } else if (config.runsInApp) {
    settings = await configure(settings);
  }

  let summary = {title: "Set up widget", detail: "Run this script inside Scriptable."};
  if (settings) {
    try {
      summary = await fetchToday(settings);
    } catch {
      summary = {title: "Planner offline", detail: "Check Tailscale and the Pi."};
    }
  }

  const widget = renderWidget(summary, settings);
  if (config.runsInWidget) Script.setWidget(widget);
  else if (config.runsInApp) await widget.presentSmall();
  Script.complete();
}

await run();
