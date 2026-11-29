const byId = (id) => document.getElementById(id);
const days = ["Mon", "Tue", "Wed", "Thu", "Fri", "Sat", "Sun"];
const distances = {"5k": "5K", "10k": "10K", half: "Half marathon", marathon: "Marathon"};
const dateFormat = new Intl.DateTimeFormat("en-GB", {day: "numeric", month: "short", timeZone: "UTC"});
const fullDate = new Intl.DateTimeFormat("en-GB", {dateStyle: "full", timeZone: "UTC"});
const toDate = (value) => new Date(`${value}T00:00:00Z`);
const isoDate = (value) => value.toISOString().slice(0, 10);
const kilometres = (metres) => `${(metres / 1000).toLocaleString("en-GB", {maximumFractionDigits: 2})} km`;
const pace = (seconds) => `${Math.floor(seconds / 60)}:${String(seconds % 60).padStart(2, "0")}`;
const paceRange = (range) => !range ? "By effort"
  : range[0] === range[1] ? `${pace(range[0])}/km` : `${pace(range[0])}–${pace(range[1])}/km`;
const duration = (seconds) => seconds >= 3600
  ? `${Math.floor(seconds / 3600)}:${pace(seconds % 3600).padStart(5, "0")}` : pace(seconds);

let state;
let weekStart;
let editingId;
let reviewActivityId;
let setupOpen = false;
let busy = false;
let suggestion;
let syncError = "";

function shiftDate(value, count) {
  const date = toDate(value);
  date.setUTCDate(date.getUTCDate() + count);
  return isoDate(date);
}

function monday(value) {
  return shiftDate(value, -((toDate(value).getUTCDay() + 6) % 7));
}

function announce(message, error = false) {
  const notice = byId("feedback");
  notice.textContent = message;
  notice.classList.toggle("error", error);
}

async function api(path, values) {
  const options = values ? {
    method: "POST",
    headers: {"Content-Type": "application/json", "X-Fitness-Request": "1"},
    body: JSON.stringify(values),
  } : {};
  const response = await fetch(`/api/${path}`, options);
  if (!response.headers.get("content-type")?.includes("application/json")) {
    throw new Error("Could not reach the planner. Check your connection and reload.");
  }
  const result = await response.json();
  if (response.ok || result.today) {
    if (state && state.today !== result.today && weekStart === monday(state.today)) weekStart = monday(result.today);
    state = result;
  }
  if (!response.ok) throw new Error(result.error || "The request could not be completed.");
  return result;
}

function labelFor(workout) {
  if (workout.skipped) return workout.attempted ? "Skipped · sync pending" : "Skipped";
  if (state.matches[workout.id]) return "Completed";
  if (workout.date < state.today) return "No run matched";
  if (!state.pendingWorkouts.includes(workout.id)) return "Planned · published";
  return workout.attempted ? "Planned · sync pending" : "Planned · unpublished";
}

function appendText(parent, tag, value, className) {
  const node = document.createElement(tag);
  node.textContent = value;
  if (className) node.className = className;
  parent.append(node);
  return node;
}

function runDetails(run) {
  return `${kilometres(run.metres)} · ${duration(run.seconds)} · ${pace(Math.round(run.seconds * 1000 / run.metres))}/km`;
}

function repSummary(reps) {
  const scored = reps.filter((rep) => ["in_range", "fast", "slow"].includes(rep.status));
  if (!scored.length) return "";
  const hits = scored.filter((rep) => rep.status === "in_range").length;
  return `${hits} of ${scored.length} ${scored.length === reps.length ? "reps" : "scored reps"} in range`;
}

function repResult(rep) {
  if (rep.status === "fast") return `${rep.target[0] - rep.pace} sec/km faster than target`;
  if (rep.status === "slow") return `${rep.pace - rep.target[1]} sec/km slower than target`;
  return {in_range: "In range", recorded: "Recorded", short: "Short rep (unscored)", missing: "No matching split"}[rep.status];
}

function renderReview(review, kind) {
  byId("run-review").hidden = !review;
  if (!review) return;
  byId("effort-form").hidden = kind !== "Easy run" && kind !== "Long run";
  byId("run-effort").value = review.effort || "";
  const metrics = byId("review-metrics");
  metrics.replaceChildren();
  for (const [label, value] of [
    ["Planned distance", kilometres(review.plannedMetres)], ["Actual distance", kilometres(review.actualMetres)],
    ["Recorded time", duration(review.seconds)], ["Average pace", `${pace(review.averagePace)}/km`],
  ]) {
    const item = appendText(metrics, "div", "");
    appendText(item, "dt", label);
    appendText(item, "dd", value);
  }
  const note = byId("review-interval-summary");
  const rows = byId("review-rep-rows");
  rows.replaceChildren();
  byId("review-reps").hidden = !review.reps;
  if (review.reps) {
    const common = review.reps[0].target;
    const shared = common && review.reps.every((rep) => rep.target?.[0] === common[0] && rep.target?.[1] === common[1]);
    const summary = repSummary(review.reps) || "Garmin interval splits";
    note.textContent = shared ? `${summary} · Target ${paceRange(common)}` : summary;
    for (const [index, rep] of review.reps.entries()) {
      const row = appendText(rows, "tr", "");
      const label = appendText(row, "th", String(index + 1));
      label.scope = "row";
      if (rep.metres !== undefined) appendText(label, "small", `${rep.metres} m`);
      const actual = appendText(row, "td", rep.pace === undefined ? "—" : `${pace(rep.pace)}/km`);
      if (!shared && rep.target) {
        appendText(actual, "small", `Target ${paceRange(rep.target)}`);
      }
      appendText(row, "td", repResult(rep), rep.status === "in_range" ? "in-range" : "");
    }
  } else {
    note.textContent = review.plannedReps ? "Interval splits could not be matched. Start the scheduled workout on your Garmin to capture them." : "";
  }
  note.hidden = !note.textContent;
}

function chooseRuns(select, runs, emptyLabel, selected = select.value) {
  select.replaceChildren(new Option(emptyLabel, ""));
  for (const run of runs) {
    select.add(new Option(`${dateFormat.format(toDate(run.date))} · ${run.name} · ${kilometres(run.metres)}`, run.id));
  }
  if (runs.some((run) => run.id === selected)) select.value = selected;
}

function renderGarmin() {
  const last = state.lastGarminSync;
  const syncDate = last ? last.slice(0, 10) : null;
  const lastLabel = last ? `Last synced ${dateFormat.format(toDate(syncDate))} at ${last.slice(11, 16)}.` : "Garmin runs haven’t synced yet.";
  const status = byId("garmin-status");
  status.textContent = !state.garminConfigured ? "Set the Garmin Personal API key on the server to import runs."
    : syncError ? `${syncError} ${lastLabel}` : lastLabel;
  status.classList.toggle("error", Boolean(syncError));
  byId("garmin-sync").disabled = !state.garminConfigured || busy;
  byId("pace-review").hidden = false;
  const activities = state.activities.filter((run) => !state.intervalActivities.includes(run.id));
  const source = byId("pace-source");
  source.options[0].disabled = !activities.length;
  if (!activities.length && source.value === "garmin") source.value = "manual";
  chooseRuns(byId("pace-activity"), activities, "Choose a Garmin run");
  byId("pace-filter").textContent = state.intervalActivities.length ? "Known interval workouts are excluded." : "";
  for (const mode of ["garmin", "manual", "target"]) {
    const fields = byId(`pace-${mode}`);
    fields.hidden = source.value !== mode;
    for (const input of fields.querySelectorAll("input, select")) input.disabled = fields.hidden;
  }
  byId("pace-accept").hidden = !suggestion;
  if (suggestion) {
    byId("pace-suggestion").textContent = suggestion.changed
      ? `Current: ${paceRange(suggestion.current)}. ${suggestion.manualFast ? "New target" : "Suggested"}: ${paceRange(suggestion.proposed)}.`
      : `Your upcoming tempo efforts already use ${paceRange(suggestion.proposed)}.`;
    const activity = state.activities.find((run) => run.id === suggestion.activityId);
    const benchmark = activity
      ? `${activity.name} · ${dateFormat.format(toDate(activity.date))} · ${kilometres(activity.metres)} in ${duration(activity.elapsedSeconds)}`
      : `${kilometres(suggestion.benchmarkKm * 1000)} in ${duration(Math.round(suggestion.benchmarkMinutes * 60))} · Entered result`;
    byId("pace-benchmark-summary").textContent = suggestion.manualFast ? "Manually entered tempo target." : `Based on ${benchmark}`;
    byId("pace-accept").querySelector("button").hidden = !suggestion.changed;
  }
}

function renderWeek(plan) {
  const current = monday(state.today);
  const first = [monday(plan.workouts[0].date), current].sort()[0];
  const last = [monday(plan.date), current].sort().at(-1);
  if (!weekStart) weekStart = current;
  if (weekStart > last) weekStart = last;
  if (weekStart < first) weekStart = first;
  const end = shiftDate(weekStart, 6);
  byId("week-label").textContent = weekStart === current ? "This Week" : "Training Week";
  byId("week-dates").textContent = `${dateFormat.format(toDate(weekStart))} – ${dateFormat.format(toDate(end))}`;
  byId("previous").disabled = weekStart <= first;
  byId("next").disabled = weekStart >= last;
  byId("this-week").disabled = weekStart === current;

  const inWeek = ({date}) => date >= weekStart && date <= end;
  const sessions = plan.workouts.filter(inWeek);
  const runs = state.activities.filter(inWeek);
  const sumDistance = (items) => kilometres(items.reduce((total, item) => total + item.metres, 0));
  byId("week-planned").textContent = sumDistance(sessions.filter((item) => !item.skipped));
  byId("week-completed").textContent = sumDistance(runs);
  const list = byId("workouts");
  list.replaceChildren();
  for (const [index, name] of days.entries()) {
    const date = shiftDate(weekStart, index);
    const today = date === state.today;
    const row = appendText(list, "li", "", today ? "day-card today" : "day-card");
    if (today) row.setAttribute("aria-current", "date");
    const stamp = appendText(row, "div", "", "day-stamp");
    appendText(stamp, "strong", today ? `${name} · Today` : name);
    appendText(stamp, "span", dateFormat.format(toDate(date)));
    const body = appendText(row, "div", "", "day-sessions");
    const scheduled = sessions.filter((item) => item.date === date);
    const shown = new Set(scheduled.map((item) => state.matches[item.id]));
    const otherRuns = runs.filter((run) => run.date === date && !shown.has(run.id));
    for (const item of scheduled) {
      const completed = state.activities.find((run) => run.id === state.matches[item.id]);
      const button = appendText(body, "button", "", completed ? "workout completed" : "workout");
      button.type = "button";
      const title = appendText(button, "span", "");
      appendText(title, "strong", item.kind);
      const reps = state.reviews[item.id]?.reps;
      const result = (reps && repSummary(reps)) || (completed && `${kilometres(completed.metres)} on Garmin`);
      appendText(title, "small", completed ? `Completed · ${result}` : labelFor(item));
      appendText(button, "span", kilometres(item.metres), "distance");
      button.addEventListener("click", () => showWorkout(item));
    }
    for (const run of otherRuns) {
      appendText(body, "p", `${run.name} · ${runDetails(run)} · Garmin Connect`, "hint rest unmatched-run");
    }
    if (!scheduled.length && !otherRuns.length) appendText(body, "p", "Rest day", "hint rest");
  }
}

function render() {
  const plan = state.plan;
  const cleanup = byId("cleanup-form");
  cleanup.hidden = !state.cleanupPending;
  cleanup.querySelector("button").disabled = !state.connected || busy;
  if (state.cleanupPending) {
    const noun = state.cleanupPending === 1 ? "workout" : "workouts";
    byId("cleanup-status").textContent = `${state.cleanupPending} old ${noun} to remove from Intervals.icu.`
      + (state.connected ? "" : " Set the Intervals.icu key on the server to finish cleanup.");
  }
  byId("setup").hidden = Boolean(plan) && !setupOpen;
  byId("setup-toggle").hidden = !plan;
  byId("setup-toggle").textContent = setupOpen ? "Back to plan" : "New plan";
  byId("calendar").hidden = !plan || setupOpen;
  if (!plan || setupOpen) return;

  byId("race-title").textContent = plan.name;
  byId("race-meta").textContent = `${distances[plan.event]} · ${fullDate.format(toDate(plan.date))}`;
  byId("race-goal").textContent = plan.goal ? `Goal: ${plan.goal} min` : "";
  byId("race-goal").hidden = !plan.goal;
  byId("publish-status").textContent = !state.connected ? "Intervals.icu key required on the server."
    : state.cleanupPending ? "Publishing replaces pending workouts from the previous plan."
    : plan.published ? "Garmin receives upcoming sessions at its next sync." : "Send your future sessions to Intervals.icu.";
  const publishButton = byId("publish-form").querySelector("button");
  publishButton.textContent = plan.published ? "Retry or update sync" : "Publish plan";
  publishButton.disabled = !state.connected || busy;

  renderWeek(plan);
  renderGarmin();
}

function showWorkout(workout) {
  editingId = workout.id;
  byId("workout-title").textContent = workout.kind;
  byId("workout-date").textContent = `${fullDate.format(toDate(workout.date))} · ${kilometres(workout.metres)}`;
  const steps = byId("steps");
  steps.replaceChildren();
  for (const step of workout.steps) {
    const target = step.pace ? ` · ${paceRange(step.pace)}` : "";
    appendText(steps, "li", `${step.label} · ${step.metres < 1000 ? `${step.metres} m` : kilometres(step.metres)}${target}`);
  }
  const form = byId("edit-form");
  const matched = state.matches[workout.id];
  reviewActivityId = matched;
  const run = state.activities.find((item) => item.id === matched);
  form.hidden = workout.kind === "Race day" || workout.date < state.today || Boolean(run);
  form.elements.date.min = state.today;
  form.elements.date.max = shiftDate(state.plan.date, -1);
  form.elements.date.value = workout.date;
  form.elements.skipped.checked = workout.skipped;
  byId("edit-error").textContent = "";
  const canLink = !workout.skipped && workout.date <= state.today && state.activities.length;
  byId("workout-activity").hidden = !canLink;
  byId("link-form").hidden = !canLink;
  byId("link-error").textContent = "";
  byId("activity-detail").textContent = run
    ? `${run.name} · ${dateFormat.format(toDate(run.date))} · ${runDetails(run)} · Garmin Connect`
    : "No run matched to this workout.";
  const review = state.reviews[workout.id];
  byId("workout-steps").open = !review;
  byId("effort-status").textContent = "";
  renderReview(review, workout.kind);
  const linked = new Set(Object.values(state.matches));
  chooseRuns(byId("activity-choice"), state.activities.filter((item) => item.id === matched || !linked.has(item.id)), "No match", matched || "");
  byId("workout-dialog").showModal();
}

function submit(form, task, handleError = (error) => announce(error.message, true)) {
  form.addEventListener("submit", async (event) => {
    event.preventDefault();
    if (busy) return;
    busy = true;
    const button = event.submitter || form.querySelector("button[type=submit], button");
    button.disabled = true;
    announce("");
    try {
      await task();
    } catch (error) {
      handleError(error);
    } finally {
      busy = false;
      button.disabled = false;
      render();
    }
  });
}

const choiceList = byId("running-days");
const longDay = byId("long-day");
for (const [index, name] of days.entries()) {
  const label = document.createElement("label");
  const check = document.createElement("input");
  check.type = "checkbox";
  check.name = "days";
  check.value = index;
  check.checked = [1, 3, 6].includes(index);
  label.append(check, name);
  choiceList.append(label);
}
function showLongDayChoices() {
  const previous = longDay.value || "6";
  longDay.replaceChildren(...Array.from(choiceList.querySelectorAll("input:checked"), (check) => new Option(days[check.value], check.value)));
  if (Array.from(longDay.options).some((option) => option.value === previous)) longDay.value = previous;
}
choiceList.addEventListener("change", showLongDayChoices);
showLongDayChoices();

const planForm = byId("plan-form");
submit(planForm, async () => {
  const values = new FormData(planForm);
  const data = Object.fromEntries(values);
  for (const key of ["weekly", "longest", "goal", "recentKm", "recentMinutes", "longDay"]) {
    data[key] = data[key] === "" || data[key] === undefined ? null : Number(data[key]);
  }
  data.days = values.getAll("days").map(Number);
  if (state.plan) {
    if (!window.confirm("Replace your current plan? Publishing the replacement will remove its predecessor’s upcoming workouts from Intervals.icu.")) return;
    data.replaceId = state.plan.id;
  }
  await api("plan", data);
  setupOpen = false;
  weekStart = null;
  suggestion = null;
});

submit(byId("publish-form"), async () => {
  await api("publish", {planId: state.plan.id});
  announce("Plan published to Intervals.icu. Check Garmin Connect after its next sync.");
});

submit(byId("cancel-form"), async () => {
  if (!window.confirm("Cancel this plan and remove its upcoming calendar workouts? Your recorded runs will stay in Garmin Connect.")) return;
  try {
    await api("plan/cancel", {planId: state.plan.id});
    announce("Plan cancelled. You can create a new plan.");
  } finally {
    if (!state.plan) {
      setupOpen = false;
      weekStart = null;
      suggestion = null;
    }
  }
});

submit(byId("cleanup-form"), async () => {
  await api("calendar/cleanup", {});
  announce("Old workouts removed from Intervals.icu.");
});

const editForm = byId("edit-form");
submit(editForm, async () => {
  byId("edit-error").textContent = "";
  const date = editForm.elements.date.value;
  await api("edit", {planId: state.plan.id, id: editingId, date, skipped: editForm.elements.skipped.checked});
  weekStart = monday(date);
  byId("workout-dialog").close();
}, (error) => { byId("edit-error").textContent = error.message; });

submit(byId("link-form"), async () => {
  await api("activities/link", {planId: state.plan.id, id: editingId, activityId: byId("activity-choice").value || null});
  byId("workout-dialog").close();
  if (state.garminConfigured) {
    try {
      await api("activities/sync", {automatic: true});
      syncError = "";
    } catch (error) {
      syncError = error.message;
    }
  }
}, (error) => { byId("link-error").textContent = error.message; });

submit(byId("effort-form"), async () => {
  const effort = byId("run-effort").value || null;
  await api("activities/effort", {planId: state.plan.id, id: editingId, activityId: reviewActivityId, effort});
  byId("effort-status").textContent = effort ? "Effort saved." : "Effort cleared.";
}, (error) => { byId("effort-status").textContent = error.message; });

submit(byId("pace-form"), async () => {
  suggestion = null;
  const source = byId("pace-source").value;
  let benchmark;
  if (source === "target") benchmark = {manualFast: byId("tempo-fast").value, manualSlow: byId("tempo-slow").value};
  else if (source === "manual") benchmark = {benchmarkKm: Number(byId("benchmark-km").value), benchmarkMinutes: Number(byId("benchmark-minutes").value)};
  else benchmark = {activityId: byId("pace-activity").value, continuous: byId("pace-continuous").checked};
  const result = await api("pace", {planId: state.plan.id, ...benchmark, action: "preview"});
  suggestion = result.suggestion;
});

submit(byId("pace-accept"), async () => {
  await api("pace", {...suggestion, planId: state.plan.id, action: "accept"});
  suggestion = null;
  announce("Future tempo targets updated.");
}, (error) => {
  suggestion = null;
  announce(error.message, true);
});

byId("pace-activity").addEventListener("change", () => { byId("pace-continuous").checked = false; });
for (const id of ["pace-source", "pace-activity", "pace-continuous", "benchmark-km", "benchmark-minutes", "tempo-fast", "tempo-slow"]) {
  byId(id).addEventListener(byId(id).type === "checkbox" || byId(id).tagName === "SELECT" ? "change" : "input", () => {
    suggestion = null;
    renderGarmin();
  });
}

async function syncGarmin(automatic) {
  if (!state?.garminConfigured || busy) return;
  busy = true;
  byId("garmin-sync").disabled = true;
  byId("garmin-sync").textContent = "Syncing…";
  try {
    await api("activities/sync", {automatic});
    syncError = "";
  } catch (error) {
    syncError = error.message;
  } finally {
    busy = false;
    byId("garmin-sync").textContent = "Sync Garmin";
    render();
  }
}

byId("garmin-sync").addEventListener("click", () => syncGarmin(false));
byId("setup-toggle").addEventListener("click", () => { setupOpen = !setupOpen; render(); });
byId("previous").addEventListener("click", () => { weekStart = shiftDate(weekStart, -7); render(); });
byId("next").addEventListener("click", () => { weekStart = shiftDate(weekStart, 7); render(); });
byId("this-week").addEventListener("click", () => { weekStart = monday(state.today); render(); });
document.addEventListener("visibilitychange", () => {
  if (document.visibilityState === "visible") syncGarmin(true);
});

api("state").then(() => {
  planForm.elements.date.min = state.today;
  render();
  return syncGarmin(true);
}).catch((error) => announce(error.message, true));
