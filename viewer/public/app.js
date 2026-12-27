const $ = id => document.getElementById(id);
const video = $("video");
const HOURS = [9, 10, 11, 12, 13, 14, 15, 16, 17];
let cameras = [], camera, files = [], current, request = 0, loadedAt = 0;

const seconds = t => t.split(":").reduce((n, x) => n * 60 + Number(x), 0) * (t.split(":").length === 2 ? 60 : 1);
const clock = s => [s / 3600, s / 60 % 60, s % 60].map(n => String(Math.floor(n)).padStart(2, "0")).join(":");
const hourName = h => `${h % 12 || 12} ${h < 12 ? "am" : "pm"}`;
const localDate = d => `${d.getFullYear()}-${String(d.getMonth() + 1).padStart(2, "0")}-${String(d.getDate()).padStart(2, "0")}`;
// Files can start a few seconds before or after the hour, so go by the middle of the recording
const hourOf = f => Math.floor((seconds(f.start) + seconds(f.end)) / 2 / 3600);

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

function button(text, pressed, onclick, disabled = false) {
  const b = document.createElement("button");
  b.textContent = text;
  b.disabled = disabled;
  b.setAttribute("aria-pressed", pressed);
  b.onclick = onclick;
  return b;
}

function draw() {
  $("cameras").replaceChildren(...cameras.map(c => button(`Camera ${c}`, c === camera, () => { camera = c; load(); })));
  $("hours").replaceChildren(...HOURS.map(h => {
    const f = files.find(f => hourOf(f) === h);
    return button(hourName(h), !!f && f === current, () => play(f), !f);
  }));
  const i = files.indexOf(current);
  $("prev").disabled = i <= 0;
  $("next").disabled = i < 0 || i === files.length - 1;
}

function closeVideo() {
  current = undefined;
  video.removeAttribute("src");
  video.load();
  $("viewer").hidden = true;
}

async function start() {
  try {
    ({cameras} = await api());
  } catch (e) {
    if ($("login").hidden) { $("app").hidden = false; $("message").textContent = e.message; }
    return;
  }
  $("login").hidden = true;
  $("app").hidden = false;
  if (!$("date").value) {
    const d = new Date();
    $("date").max = localDate(d);
    d.setDate(d.getDate() - 1);
    $("date").value = localDate(d);
  }
  camera ??= cameras[0];
  if (camera === undefined) { $("message").textContent = "The bucket has no recordings yet."; return; }
  load();
}

// Keeps the same time of day when switching camera or date, so an event can be followed
async function load() {
  const at = current && seconds(current.start) + video.currentTime;
  const mine = ++request;
  closeVideo();
  files = [];
  draw();
  if (!$("date").value) return;
  $("message").textContent = "Loading…";
  try {
    const r = await api(`?camera=${camera}&date=${$("date").value}`);
    if (mine !== request) return;  // a newer choice was made meanwhile
    files = r.files;
    loadedAt = Date.now();
    const waiting = files.filter(f => !f.play).length;
    $("message").textContent = !files.length ? "No recordings for this camera and date."
      : waiting ? `${waiting} of ${files.length} recordings are not converted to MP4 yet. They can be downloaded but not played here.` : "";
  } catch (e) {
    if (mine === request) $("message").textContent = e.message;
    return;
  }
  draw();
  if (at !== undefined && files.length) goTo(at);
}

async function play(f, offset = 0) {
  if (Date.now() - loadedAt > 5 * 3600e3) {  // links stop working after 6 hours: get new ones first
    const start = f.start;
    await load();
    f = files.find(f => f.start === start);
    if (!f) return;
  }
  current = f;
  $("message").textContent = f.play ? "" : "This recording is not converted to MP4 yet, so it cannot be played here. You can download the original .cpv file.";
  $("viewer").hidden = false;
  video.hidden = !f.play;
  $("title").textContent = `Camera ${camera}, ${$("date").value}`;
  $("download").href = f.download;
  $("download").textContent = `Download (${Math.round(f.size / 1e6)} MB)`;
  $("clock").textContent = clock(seconds(f.start) + offset);
  video.defaultPlaybackRate = Number($("speed").value);
  if (!f.play) {
    video.removeAttribute("src");
    video.load();
    draw();
    return;
  }
  video.src = f.play;
  video.onloadedmetadata = () => {
    if (offset) video.currentTime = offset;
    if (!video.videoWidth) unsupported();
  };
  video.play().catch(() => {});  // the browser may want a tap on the play button first
  draw();
}

function goTo(t) {
  const f = files.find(f => t >= seconds(f.start) && t < seconds(f.end));
  if (!f) { $("message").textContent = `No recording at ${clock(t)}.`; return; }
  if (f === current && video.readyState) { video.currentTime = t - seconds(f.start); $("message").textContent = ""; }
  else play(f, t - seconds(f.start));
}

function unsupported() {
  $("message").textContent = "This browser cannot show this video (H.265). Try Chrome, Edge or Safari on another device, or download it and open it in VLC.";
}

video.onerror = () => {
  if (!current) return;
  if (video.error?.code === MediaError.MEDIA_ERR_NETWORK)
    $("message").textContent = "The connection was lost. Press the hour again to continue.";
  else unsupported();
};
video.ontimeupdate = () => { if (current) $("clock").textContent = clock(seconds(current.start) + video.currentTime); };
const step = n => { const f = files[files.indexOf(current) + n]; if (f) play(f); };
video.onended = () => step(1);
$("prev").onclick = () => step(-1);
$("next").onclick = () => step(1);
$("speed").onchange = () => { video.defaultPlaybackRate = video.playbackRate = Number($("speed").value); };
$("jump").onsubmit = e => { e.preventDefault(); goTo(seconds($("time").value)); };
$("date").onchange = load;
const day = n => {
  if (!$("date").value) return;
  const [y, m, d] = $("date").value.split("-").map(Number);
  const next = localDate(new Date(y, m - 1, d + n));
  if (next <= $("date").max) { $("date").value = next; load(); }
};
$("day-back").onclick = () => day(-1);
$("day-next").onclick = () => day(1);

$("login").onsubmit = async e => {
  e.preventDefault();
  $("login-error").textContent = "";
  try {
    await api("", {password: $("password").value});
    $("password").value = "";
    start();
  } catch (e) { $("login-error").textContent = e.message; }
};
$("logout").onclick = () => api("", {logout: true}).then(showLogin, e => { $("message").textContent = e.message; });
start();
