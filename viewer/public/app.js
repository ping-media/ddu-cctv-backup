const $ = id => document.getElementById(id);
const video = $("video");
const USUAL = [9, 10, 11, 12, 13, 14, 15, 16, 17];
let cameras = [], hours = {}, first, days = {}, range = [], day, open, files = [], loading = 0, opening = 0;
const links = new Map();  // "camera/day" -> {files, at}: video links, which stop working after 6 hours

const make = (tag, props = {}, ...children) => {
  const e = Object.assign(document.createElement(tag), props);
  e.append(...children);
  return e;
};
const two = n => String(Math.floor(n)).padStart(2, "0");
const seconds = t => t.split(":").reduce((n, x, i) => n + x * 3600 / 60 ** i, 0);
const clock = s => [s / 3600, s / 60 % 60, s % 60].map(two).join(":");
const hourName = h => `${h % 12 || 12} ${h < 12 ? "am" : "pm"}`;
const hourOf = f => Math.floor((seconds(f.start) + seconds(f.end)) / 2 / 3600);
const size = bytes => bytes < 1e9 ? `${Math.round(bytes / 1e6)} MB` : `${(bytes / 1e9).toFixed(1)} GB`;
const count = (n, word) => `${n} ${word}${n === 1 ? "" : "s"}`;

// Days are "2026-12-25" text, always counted in the office's time zone, wherever this page is opened
const today = () => new Intl.DateTimeFormat("en-CA", {timeZone: "Asia/Kolkata"}).format();
const addDays = (d, n) => { const x = new Date(d + "T00:00Z"); x.setUTCDate(x.getUTCDate() + n); return x.toISOString().slice(0, 10); };
const month = (d, n) => { const x = new Date(d.slice(0, 7) + "-01T00:00Z"); x.setUTCMonth(x.getUTCMonth() + n); return x.toISOString().slice(0, 10); };
const show = (d, options) => new Date(d + "T00:00Z").toLocaleDateString("en-GB", {timeZone: "UTC", ...options});
const weekday = d => (new Date(d + "T00:00Z").getUTCDay() + 6) % 7;  // Monday = 0

async function api(query = "", body) {
  const r = await fetch("/api" + query, body && {
    method: "POST", headers: {"Content-Type": "application/json"}, body: JSON.stringify(body)});
  const data = await r.json().catch(() => ({}));
  if (r.ok) return data;
  if (r.status === 401 && !body) showLogin();
  throw new Error(data.error || "The server did not answer. Try again.");
}

function showLogin() {
  closeVideo();
  $("app").hidden = true;
  $("login").hidden = false;
  $("password").focus();
}

// ---- Dates shown

function chosenRange() {
  const now = today(), kind = $("range").value;
  if (kind === "today") return [now, now];
  if (kind === "yesterday") return [addDays(now, -1), addDays(now, -1)];
  if (kind === "month") return [month(now, 0), addDays(month(now, 1), -1)];
  if (kind === "last-month") return [month(now, -1), addDays(month(now, 0), -1)];
  if (kind === "custom") return [$("from").value, $("to").value].sort();
  return [addDays(now, 1 - kind), now];
}

function setCustom(from, to) {
  $("range").value = "custom";
  $("custom").hidden = false;
  [$("from").value, $("to").value] = [from, to];
}

const wholeMonth = ([a, b]) => a.endsWith("-01") && b === addDays(month(a, 1), -1);

function shift(n) {
  const [a, b] = range;
  if (wholeMonth(range) || $("range").value === "30") {
    const m = month(b, n);
    setCustom(m, addDays(month(m, 1), -1));
  } else {
    const length = (Date.parse(b) - Date.parse(a)) / 864e5 + 1;
    setCustom(addDays(a, n * length), addDays(b, n * length));
  }
  load();
}

async function load(alsoWait) {
  const [from, to] = chosenRange(), mine = ++loading;
  if (!from || !to) return;
  range = [from, to];
  $("summary").textContent = "Checking the backups…";
  try {
    const [r] = await Promise.all([api(`?from=${from}&to=${to}`), alsoWait]);
    if (mine !== loading) return;  // a newer choice was made meanwhile
    days = r.days;
  } catch (e) {
    if (mine === loading) $("summary").textContent = e.message;
    return;
  }
  const inRange = d => d && d >= from && d <= to;
  if (!inRange(day)) {
    day = Object.keys(days).sort().at(-1) ?? (from === to ? from : undefined);
    closeVideo();
  }
  draw();
}

// ---- Calendar

const wanted = c => hours[c] ?? USUAL;  // the hours .env asks for; other stored hours can still be opened
const columns = ds => [...new Set(shownCameras().flatMap(c =>
  [...wanted(c), ...ds.flatMap(d => [...days[d]?.[c]?.mp4 ?? [], ...days[d]?.[c]?.cpv ?? []])]))].sort((a, b) => a - b);
const shownCameras = () => $("camera").value ? [Number($("camera").value)] : cameras;

// "waiting": today, still being recorded and uploaded. "before": earlier than the first stored recording.
function check(d) {
  const cams = shownCameras(), stored = cams.map(c => days[d]?.[c] ?? {mp4: [], cpv: [], size: 0});
  const want = cams.reduce((n, c) => n + wanted(c).length, 0);
  const have = stored.reduce((n, s, i) => n + wanted(cams[i]).filter(h => s.mp4.includes(h) || s.cpv.includes(h)).length, 0);
  const state = d > today() ? "future" : have >= want ? "complete" : d === today() ? "waiting" : !first || d < first ? "before" : "incomplete";
  return {state, have, want, size: stored.reduce((n, s) => n + s.size, 0)};
}

const squareKind = (d, c, h, state) =>
  days[d]?.[c]?.mp4.includes(h) ? "has" : days[d]?.[c]?.cpv.includes(h) ? "old" : !wanted(c).includes(h) ? "none" : state === "incomplete" ? "gone" : "idle";

function picture(d, state, hs) {
  const cams = shownCameras(), svg = document.createElementNS("http://www.w3.org/2000/svg", "svg"), paths = {};
  const tall = 90 / cams.length, wide = 90 / hs.length;
  svg.setAttribute("viewBox", "0 0 89 89");
  svg.setAttribute("preserveAspectRatio", "none");
  svg.setAttribute("aria-hidden", "true");
  cams.forEach((c, y) => hs.forEach((h, x) => {
    const kind = squareKind(d, c, h, state);
    if (kind === "none") return;
    paths[kind] = (paths[kind] ?? "") + `M${x * wide} ${y * tall}h${wide - 1}v${tall - 1}h${1 - wide}z`;
  }));
  for (const [kind, path] of Object.entries(paths)) {
    const p = document.createElementNS("http://www.w3.org/2000/svg", "path");
    p.setAttribute("class", kind);
    p.setAttribute("d", path);
    svg.append(p);
  }
  return svg;
}

const LABEL = {complete: "Complete", future: "", before: ""};

function draw() {
  const [from, to] = range, weeks = to >= addDays(from, 7), only = $("only").value;
  const list = [], hs = columns(Object.keys(days));
  for (let d = from; d <= to; d = addDays(d, 1)) list.push({d, ...check(d)});

  $("period").textContent = wholeMonth(range) ? show(from, {month: "long", year: "numeric"})
    : from === to ? show(from, {day: "numeric", month: "long", year: "numeric"})
    : `${show(from, {day: "numeric", month: "short"})} to ${show(to, {day: "numeric", month: "short", year: "numeric"})}`;
  $("later").disabled = to >= today();

  const calendar = $("calendar");
  calendar.className = weeks ? "weeks" : "days";
  calendar.replaceChildren();
  if (weeks) {
    for (let n = 0; n < 7; n++) calendar.append(make("div", {className: "weekday", textContent: show(addDays("2026-12-21", n), {weekday: "short"})}));
    for (let n = weekday(from); n > 0; n--) calendar.append(make("div"));
  }
  for (const {d, state, have, want} of list) {
    const label = LABEL[state] ?? `${have} of ${want}`;
    const number = weeks ? show(d, d.endsWith("-01") && !wholeMonth(range) ? {day: "numeric", month: "short"} : {day: "numeric"})
      : show(d, {weekday: "short", day: "numeric"});
    const b = make("button", {className: `day ${state}`, disabled: state === "future", onclick: () => { day = d; closeVideo(); draw(); }},
      make("span", {}, make("b", {textContent: number}), make("small", {textContent: weeks && state === "complete" ? "" : label})), picture(d, state, hs));
    b.classList.toggle("off", only !== "all" && only !== state);
    b.setAttribute("aria-pressed", d === day);
    b.setAttribute("aria-label", `${show(d, {weekday: "long", day: "numeric", month: "long"})}, ${{before: "before backups began", waiting: `today, ${have} of ${want} hours so far`, complete: "complete", future: "not yet"}[state] ?? `incomplete, ${have} of ${want} hours`}`);
    calendar.append(b);
  }
  drawSummary(list);
  drawDay();
}

function drawSummary(list) {
  const complete = list.filter(x => x.state === "complete"), bad = list.filter(x => x.state === "incomplete");
  const missing = bad.reduce((n, x) => n + x.want - x.have, 0), stored = list.reduce((n, x) => n + x.size, 0);
  const names = bad.length <= 3 ? bad.map(x => show(x.d, {day: "numeric", month: "long"})).join(" and ") : "";
  $("summary").textContent = !complete.length && !bad.length
    ? list.some(x => x.state === "waiting") ? "Today’s recordings are added during the day." : "No backups in these dates."
    : !bad.length ? `${complete.length === 1 ? "1 day is" : `All ${complete.length} days are`} fully backed up, ${size(stored)} in total.`
    : `${complete.length ? `${count(complete.length, "day")} complete. ` : ""}${count(missing, "hour")} missing ${names ? `on ${names}` : `across ${bad.length} days`}.`;
}

// ---- One day

function drawDay() {
  $("day").hidden = !day;
  if (!day) return;
  const {state, have, want, size: stored} = check(day), cams = shownCameras(), hs = columns([day]);
  $("day-title").textContent = show(day, {weekday: "long", day: "numeric", month: "long"});
  $("day-status").className = state;
  const gone = cams.filter(c => wanted(c).every(h => squareKind(day, c, h, state) === "gone"));
  $("day-status").textContent = {
    complete: `All ${want} hours are backed up, ${size(stored)}.`,
    waiting: `${have} of ${want} hours backed up so far. Finished hours are added during the day.`,
    before: "Backups had not started yet.",
  }[state] ?? (!have ? "Nothing was backed up." : `${count(want - have, "hour")} missing.${gone.length ? ` Nothing from ${gone.length === 1 ? "camera" : "cameras"} ${gone.join(", ")}.` : ""}`);

  const head = make("tr", {}, make("th", {textContent: "Cam"}), ...hs.map(h => make("th", {scope: "col", textContent: h % 12 || 12, title: hourName(h)})));
  const rows = cams.map(c => make("tr", {}, make("th", {scope: "row", textContent: c}), ...hs.map(h => {
    const kind = squareKind(day, c, h, state), name = `Camera ${c}, ${hourName(h)}`;
    if (kind === "none") return make("td");
    if (kind === "gone" || kind === "idle") return make("td", {}, make("i", {className: kind, title: `${name}: ${kind === "gone" ? "missing" : "not backed up yet"}`}));
    const b = make("button", {className: kind, title: name, onclick: () => choose(c, h)});
    b.setAttribute("aria-label", name);
    b.setAttribute("aria-pressed", open?.camera === c && hourOf(open.file) === h);
    return make("td", {}, b);
  })));
  $("hours").replaceChildren(make("thead", {}, head), make("tbody", {}, ...rows));
}

// ---- Player. Nothing is downloaded until play is pressed: video traffic costs money.

function closeVideo() {
  opening++;  // forget a recording that is still being looked up
  open = undefined;
  video.removeAttribute("src");
  video.load();
  $("viewer").hidden = true;
}

async function linksFor(c, d) {
  const key = `${c}/${d}`, known = links.get(key);
  if (known && Date.now() - known.at < 5 * 3600e3) return known.files;
  const r = await api(`?camera=${c}&date=${d}`);
  links.set(key, {files: r.files, at: Date.now()});
  return r.files;
}

const position = () => video.readyState ? video.currentTime : open?.offset ?? 0;

// at: the time of day to open, in seconds. Without it, keeps the same moment when only the camera changes, so an event
// can be followed. An hour can be split into several recordings, so the time decides which one, then the hour.
async function choose(c, h, at) {
  const d = day, mine = ++opening;
  if (at === undefined && open && open.camera !== c && hourOf(open.file) === h) at = seconds(open.file.start) + position();
  try {
    const list = await linksFor(c, d);
    if (mine !== opening) return;
    const exact = list.findLast(f => at >= seconds(f.start) && at < seconds(f.end)), f = exact ?? list.find(f => hourOf(f) === h);
    if (!f) throw new Error("This recording is no longer stored. Press Refresh.");
    files = list;
    openFile(c, f, exact ? at - seconds(f.start) : 0);
  } catch (e) {
    if (mine !== opening || $("app").hidden) return;
    $("viewer").hidden = false;
    $("message").textContent = e.message;
  }
}

function openFile(c, f, offset) {
  open = {camera: c, file: f, offset};
  $("viewer").hidden = false;
  const parts = files.filter(x => hourOf(x) === hourOf(f));
  $("title").textContent = `Camera ${c}, ${show(day, {day: "numeric", month: "long"})}, ${
    parts.length > 1 ? `${f.start.slice(0, 5)} to ${f.end.slice(0, 5)}` : hourName(hourOf(f))}`;
  $("clock").textContent = clock(seconds(f.start) + offset);
  $("download").href = f.download;
  $("download").textContent = `Download ${size(f.size)}`;
  $("message").textContent = f.play ? (parts.length > 1 ? `Part ${parts.indexOf(f) + 1} of ${parts.length} of this hour. ` : "") + "Press play to start. No video is downloaded before that."
    : "This recording is not converted to MP4, so it cannot be played here. You can download the original .cpv file.";
  video.hidden = !f.play;
  video.defaultPlaybackRate = Number($("speed").value);
  // Calling load() here would make Chrome download at once, even with preload="none"
  if (f.play) video.src = f.play;
  else { video.removeAttribute("src"); video.load(); }
  const i = files.indexOf(f);
  $("prev").disabled = i <= 0;
  $("next").disabled = i === files.length - 1;
  drawDay();
  $("viewer").scrollIntoView({block: "nearest", behavior: matchMedia("(prefers-reduced-motion: reduce)").matches ? "auto" : "smooth"});
}

function unsupported() {
  $("message").textContent = "This browser cannot show this video (H.265). Try Chrome, Edge or Safari on another device, or download it and open it in VLC.";
}

video.onloadedmetadata = () => {
  if (open?.offset) video.currentTime = open.offset;
  if (!video.videoWidth) unsupported();
};
video.onplay = () => { $("message").textContent = ""; };
video.ontimeupdate = () => { if (open && video.readyState) $("clock").textContent = clock(seconds(open.file.start) + video.currentTime); };
video.onerror = () => {
  if (!open) return;
  if (video.error?.code === MediaError.MEDIA_ERR_NETWORK) $("message").textContent = "The connection was lost. Choose the hour again to continue.";
  else unsupported();
};

const step = n => { const f = files[files.indexOf(open.file) + n]; if (f) choose(open.camera, hourOf(f), seconds(f.start)); };
$("prev").onclick = () => step(-1);
$("next").onclick = () => step(1);
$("speed").onchange = () => { video.defaultPlaybackRate = video.playbackRate = Number($("speed").value); };
$("jump").onsubmit = e => {
  e.preventDefault();
  const t = seconds($("time").value), f = files.find(f => t >= seconds(f.start) && t < seconds(f.end));
  if (!f) { $("message").textContent = `No recording at ${clock(t)}.`; return; }
  const offset = t - seconds(f.start);
  if (f === open.file && video.readyState) video.currentTime = offset;
  else choose(open.camera, hourOf(f), t);
};

// ---- Page

$("range").onchange = () => {
  if ($("range").value === "custom") setCustom(...range); else $("custom").hidden = true;
  load();
};
$("from").onchange = $("to").onchange = () => load();
$("only").onchange = draw;
$("camera").onchange = draw;
$("refresh").onclick = start;
$("filters").onsubmit = e => e.preventDefault();
$("earlier").onclick = () => shift(-1);
$("later").onclick = () => shift(1);

async function showLast() {
  try {
    const {latest: x} = await api("?latest=1");
    const at = x && new Date(x.at).toLocaleString("en-GB", {timeZone: "Asia/Kolkata", day: "numeric", month: "long", hour: "numeric", minute: "2-digit", hour12: true});
    $("last").textContent = x ? `Last upload: ${at}. It was camera ${x.camera}, recorded ${show(x.date, {day: "numeric", month: "long"})} at ${x.start}.` : "Nothing uploaded yet.";
  } catch (e) {
    $("last").textContent = "Could not check the last upload.";
  }
}

async function start() {
  links.clear();
  $("login").hidden = true;
  $("app").hidden = false;
  showLast();  // not awaited: the calendar need not wait for it
  await load(api().then(showCameras));
}

function showCameras(r) {
  ({cameras, first, hours} = r);
  const chosen = $("camera").value;
  $("camera").replaceChildren(make("option", {value: "", textContent: "All cameras"}), ...cameras.map(c => make("option", {value: c, textContent: `Camera ${c}`})));
  $("camera").value = cameras.includes(Number(chosen)) ? chosen : "";
}

$("login").onsubmit = async e => {
  e.preventDefault();
  $("login-error").textContent = "";
  try {
    await api("", {password: $("password").value});
    $("password").value = "";
    start();
  } catch (e) { $("login-error").textContent = e.message; }
};
$("logout").onclick = () => api("", {logout: true}).then(showLogin, e => { $("summary").textContent = e.message; });
start();
