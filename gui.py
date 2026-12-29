#!/usr/bin/env python3
"""The CCTV Backup window: start or stop an upload, see its progress, and see what is already in Backblaze.

It only starts backup.py and shows what that reports, so an upload goes on when this window is closed,
and the automatic backup shows up here too.
"""
import csv, datetime as dt, json, os, queue, re, subprocess, sys, threading, time, tkinter as tk
from collections import Counter
from tkinter import messagebox, ttk

import backup

HERE = os.path.dirname(os.path.abspath(__file__))
CONFIG, STATUS, LOG, QUEUE = (os.path.join(HERE, n) for n in (".env", "status.json", "backup.log", "queue"))
DAYS = 7
HIDDEN = {"creationflags": subprocess.CREATE_NO_WINDOW} if os.name == "nt" else {}


def read_status(path=STATUS, now=None):
    """What backup.py last reported. 'alive' is False once it has been silent for 15 seconds."""
    try:
        with open(path) as f:
            s = json.load(f)
    except (OSError, ValueError):
        return {"state": "none", "alive": False}
    ended = s["state"] in ("complete", "problems", "stopped")
    s["alive"] = not ended and (now or time.time()) - s["updated"] < 15
    return s


def nice(key):
    """cam18/2026-12-26/09.00.08-10.00.08.mp4 -> Camera 18, 26 Dec, 09:00"""
    m = re.match(r"cam(\d+)/([\d-]+)/(\d\d)\.(\d\d)", key)
    return f"Camera {int(m[1])}, {dt.date.fromisoformat(m[2]):%d %b}, {m[3]}:{m[4]}" if m else key


def describe(s):
    """(headline, detail, percent) for the status area."""
    state = s["state"]
    if state == "none":
        return "Nothing has run yet", "", 0
    when = dt.datetime.fromtimestamp(s["updated"]).strftime("%d %b, %H:%M")
    if state == "complete":
        return "Backup complete", f"Finished {when}. Everything asked for is in Backblaze.", 100
    if state == "problems":
        return "Finished with problems", f"{when}: {s['problems']} problem(s). See the lines marked PROBLEM in the log below.", 0
    if state == "stopped":
        return "Stopped", f"{when}. Start again to continue; files already in Backblaze are skipped.", 0
    if not s["alive"]:
        return "Interrupted", f"The last upload ended unexpectedly on {when}. Start again to continue.", 0
    if state == "stopping":
        return "Stopping...", "This can take up to a minute.", 0
    if state != "running":
        return "Checking the recorder and Backblaze", s.get("checking", "").capitalize() or s.get("job", ""), 0
    up, down = s.get("upload"), s.get("download")
    done = s["file"] - 1 + (up["done"] / up["size"] if up else 0)
    lines = [f"{verb} {nice(x['name'])}: {x['done'] / 1e6:.0f} of {x['size'] / 1e6:.0f} MB, {x['mbps']:.0f} Mbps"
             for verb, x in (("Uploading", up), ("Getting from recorder", down)) if x]
    return f"Uploading file {s['file']} of {s['files']}", "\n".join(([s["job"].capitalize()] if s.get("job") else []) + (lines or ["Converting to MP4"])), 100 * done / s["files"]


def count_files(keys):
    """{(camera, day): (mp4 count, hours stored only as .cpv)}"""
    hours = {"mp4": set(), "cpv": set()}
    for k in keys:
        if m := re.fullmatch(r"cam(\d+)/([\d-]{10})/([\d.]+-[\d.]+)\.(mp4|cpv)", k):
            hours[m[4]].add((int(m[1]), m[2], m[3]))
    mp4 = Counter(h[:2] for h in hours["mp4"])
    old = Counter(h[:2] for h in hours["cpv"] - hours["mp4"])
    return {k: (mp4[k], old[k]) for k in mp4 | old}


def cell(counts, expected):
    mp4, old = counts
    if mp4 >= expected:
        return "OK"
    if old and not mp4:
        return f"{old} old"
    return f"{mp4} of {expected}" + (f" ({old} old)" if old else "") if mp4 or old else "-"


def tail(path, size=20_000):
    try:
        with open(path, "rb") as f:
            f.seek(max(0, os.path.getsize(path) - size))
            text = f.read().decode("utf-8", "replace")
        return text if len(text) < size else text.partition("\n")[2]
    except OSError:
        return ""


def next_check():
    try:
        out = subprocess.run(["schtasks", "/query", "/tn", "CCTV Backup", "/fo", "csv", "/nh"], stdin=subprocess.DEVNULL,
                             capture_output=True, text=True, timeout=20, **HIDDEN)
        row = next(csv.reader(out.stdout.strip().splitlines()), None)
    except (OSError, subprocess.TimeoutExpired):
        return ""
    return f"Checks for new recordings every 30 minutes. Next check: {row[1]}" if out.returncode == 0 and row else "The automatic backup is not set up. Run Setup.bat."


class App:
    def __init__(self, root):
        self.root, self.cfg = root, backup.load_config(CONFIG)
        self.process, self.started, self.log_seen, self.results, self.was_alive = None, 0, None, queue.Queue(), False
        self.waiting, self.kicked = [], None
        root.title("CCTV Backup")
        root.minsize(760, 640)
        page = ttk.Frame(root, padding=14)
        page.pack(fill="both", expand=True)
        page.columnconfigure(0, weight=1)
        page.rowconfigure(3, weight=1)

        box = ttk.LabelFrame(page, text="Status", padding=10)
        box.grid(sticky="ew")
        box.columnconfigure(0, weight=1)
        self.headline = ttk.Label(box, font=("TkDefaultFont", 15, "bold"))
        self.headline.grid(sticky="w")
        self.detail = ttk.Label(box, justify="left")
        self.detail.grid(sticky="w", pady=4)
        self.bar = ttk.Progressbar(box, maximum=100)
        self.bar.grid(sticky="ew", pady=4)
        self.automatic = ttk.Label(box)
        self.automatic.grid(sticky="w")
        self.stop_button = ttk.Button(box, text="Stop", command=self.stop)
        self.stop_button.grid(row=0, column=1, rowspan=2, padx=(10, 0))

        box = ttk.LabelFrame(page, text="Upload now", padding=10)
        box.grid(sticky="ew", pady=12)
        row = ttk.Frame(box)
        row.pack(fill="x")
        ttk.Label(row, text="Date").pack(side="left")
        today = dt.date.today()
        self.date = ttk.Combobox(row, width=14, values=[str(today - dt.timedelta(days=n)) for n in range(15)])
        self.date.set(str(today - dt.timedelta(days=1)))
        self.date.pack(side="left", padx=8)
        self.start_button = ttk.Button(row, text="Start upload", command=self.start)
        self.start_button.pack(side="right")
        ttk.Label(row, text="Files already in Backblaze are skipped.").pack(side="left")
        row = ttk.Frame(box)
        row.pack(fill="x", pady=(8, 0))
        ttk.Label(row, text="Cameras").pack(side="left", padx=(0, 8))
        self.cameras = {c: tk.BooleanVar(value=True) for c in self.cfg["CAMERAS"]}
        for c, v in self.cameras.items():
            ttk.Checkbutton(row, text=str(c), variable=v).pack(side="left", padx=3)
        ttk.Button(row, text="All", width=5, command=lambda: self.tick(True)).pack(side="left", padx=(8, 2))
        ttk.Button(row, text="None", width=5, command=lambda: self.tick(False)).pack(side="left")

        self.queue_box = ttk.Frame(box)
        ttk.Label(self.queue_box, text="Waiting").pack(side="left", anchor="n", padx=(0, 8))
        self.queue_list = tk.Listbox(self.queue_box, height=3, exportselection=False)
        self.queue_list.pack(side="left", fill="x", expand=True)
        ttk.Button(self.queue_box, text="Remove", command=self.remove_waiting).pack(side="left", anchor="n", padx=(8, 0))

        box = ttk.LabelFrame(page, text=f"In Backblaze, last {DAYS} days", padding=10)
        box.grid(sticky="ew")
        box.columnconfigure(0, weight=1)
        self.table = ttk.Treeview(box, show="headings", height=len(self.cameras), selectmode="none",
                                  columns=["camera"] + [str(n) for n in range(DAYS)])
        self.table.grid(columnspan=2, sticky="ew")
        self.table.heading("camera", text="Camera")
        self.table.column("camera", width=70, anchor="center")
        for n in range(DAYS):
            self.table.column(str(n), width=90, anchor="center")
        self.note = ttk.Label(box)
        self.note.grid(row=1, column=0, sticky="w", pady=(6, 0))
        self.refresh_button = ttk.Button(box, text="Refresh", command=self.refresh)
        self.refresh_button.grid(row=1, column=1, sticky="e", pady=(6, 0))

        box = ttk.LabelFrame(page, text="Log", padding=10)
        box.grid(sticky="nsew", pady=(12, 0))
        self.log = tk.Text(box, height=8, wrap="none", state="disabled", font="TkFixedFont")
        scroll = ttk.Scrollbar(box, command=self.log.yview)
        self.log.configure(yscrollcommand=scroll.set)
        scroll.pack(side="right", fill="y")
        self.log.pack(fill="both", expand=True)

        self.refresh()
        self.tick_clock()

    def start_worker(self):
        self.started = time.time()
        with open(LOG, "ab") as log:
            self.process = subprocess.Popen(
                [sys.executable.replace("pythonw.exe", "python.exe"), os.path.join(HERE, "backup.py"), "--config", CONFIG,
                 "--status", STATUS, "--queue", QUEUE],
                cwd=HERE, stdin=subprocess.DEVNULL, stdout=log, stderr=log, env={**os.environ, "PYTHONUTF8": "1"}, **HIDDEN)

    def remove_waiting(self):
        for i in self.queue_list.curselection():
            backup.remove(self.waiting[i][0])
        self.show()

    def show_waiting(self, s, busy):
        jobs = backup.jobs(QUEUE)
        if jobs != self.waiting:
            self.waiting = jobs
            self.queue_list.delete(0, "end")
            for _, day, cams in jobs:
                self.queue_list.insert("end", f"{day:%d %b %Y}, cameras {', '.join(map(str, cams))}")
        if jobs:
            self.queue_box.pack(fill="x", pady=(8, 0))
        else:
            self.queue_box.pack_forget()
        # Added in the very moment the last run was ending: start it, but only once per ended run,
        # and not after problems: a wrong password must not be tried again and again
        if jobs and not busy and s["state"] == "complete" and self.kicked != s["updated"]:
            self.kicked = s["updated"]
            self.start_worker()

    def tick(self, on):
        for v in self.cameras.values():
            v.set(on)

    def start(self):
        try:
            day = backup.parse_day(self.date.get().strip(), dt.date.today())
        except SystemExit as e:
            return messagebox.showerror("CCTV Backup", str(e))
        cams = [c for c, v in self.cameras.items() if v.get()]
        if not cams:
            return messagebox.showerror("CCTV Backup", "Choose at least one camera.")
        backup.add_job(QUEUE, day, cams)
        if not read_status()["alive"] and (self.process is None or self.process.poll() is not None):
            self.start_worker()  # otherwise the running backup takes it when it gets there
        self.show()

    def stop(self):
        if messagebox.askyesno("CCTV Backup", "Stop the upload and clear the waiting list? Finished files are kept.\n\nThe automatic backup starts again at its next check, within 30 minutes."):
            for path, _, _ in backup.jobs(QUEUE):
                backup.remove(path)
            open(STATUS + ".stop", "w").close()

    def refresh(self):
        """Ask Backblaze in the background, so the window never freezes."""
        self.refresh_button.state(["disabled"])
        self.note["text"] = "Checking Backblaze..."
        today = dt.date.today()
        days = [today - dt.timedelta(days=n) for n in range(DAYS)]

        def work():
            try:
                s3 = backup.storage(self.cfg)
                keys = []
                for c in self.cameras:  # a week is ~130 files, far below the 1000 returned by one call
                    r = s3.list_objects_v2(Bucket=self.cfg["B2_BUCKET"], Prefix=f"cam{c:02d}/", StartAfter=f"cam{c:02d}/{days[-1]}")
                    keys += [o["Key"] for o in r.get("Contents", [])]
                self.results.put((days, count_files(keys), None))
            except (Exception, SystemExit) as e:  # SystemExit: a setting is missing
                self.results.put((days, {}, str(e)))
            self.results.put(next_check())
        threading.Thread(target=work, daemon=True).start()

    def show_table(self, days, counts, error):
        self.refresh_button.state(["!disabled"])
        if error:
            self.note["text"] = f"Could not read Backblaze: {error[:100]}"
            return
        expected = int(self.cfg["END"][:2]) - int(self.cfg["START"][:2])
        for n, d in enumerate(days):
            self.table.heading(str(n), text=f"{d:%d %b}")
        self.table.delete(*self.table.get_children())
        for c in self.cameras:
            self.table.insert("", "end", values=[c] + [cell(counts.get((c, str(d)), (0, 0)), expected) for d in days])
        self.note["text"] = f"OK = all {expected} hours. \"old\" = still .cpv, not MP4. Checked {dt.datetime.now():%H:%M}."

    def show(self):
        s = read_status()
        starting = self.process is not None and self.process.poll() is None and not s["alive"]
        headline, detail, percent = ("Starting...", "", 0) if starting else describe(s)
        if self.process is not None and self.process.poll():  # it may have ended before it could report anything
            if s.get("updated", 0) < self.started:
                headline, detail, percent = "The upload did not start", (tail(LOG).strip().splitlines() or [""])[-1], 0
        self.headline["text"], self.detail["text"], self.bar["value"] = headline, detail, percent
        busy = s["alive"] or starting
        self.start_button["text"] = "Add to queue" if busy else "Start upload"
        self.show_waiting(s, busy)
        self.stop_button.state(["!disabled" if s["alive"] and s["state"] != "stopping" else "disabled"])
        if self.was_alive and not s["alive"]:
            self.refresh()
        self.was_alive = s["alive"]
        text = tail(LOG)
        if text != self.log_seen:
            self.log_seen = text
            self.log.configure(state="normal")
            self.log.delete("1.0", "end")
            self.log.insert("1.0", text)
            self.log.configure(state="disabled")
            self.log.see("end")

    def tick_clock(self):
        while not self.results.empty():
            r = self.results.get()
            if isinstance(r, str):
                self.automatic["text"] = r
            else:
                self.show_table(*r)
        self.show()
        self.root.after(1000, self.tick_clock)


def main():
    if os.name == "nt":
        import ctypes
        ctypes.windll.shcore.SetProcessDpiAwareness(1)  # sharp text on high-resolution screens
    root = tk.Tk()
    try:
        App(root)
    except (SystemExit, OSError) as e:  # bad or missing .env
        root.withdraw()
        messagebox.showerror("CCTV Backup", f"{e}\n\nRun windows\\Setup.bat, or fix the .env file.")
        return
    root.mainloop()


if __name__ == "__main__":
    main()
