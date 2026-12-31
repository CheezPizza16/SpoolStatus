"""SpoolStatus: show your 3D print on Discord. Unofficial, works with Bambu Lab printers."""
import asyncio, html, json, ssl, threading, time, tkinter as tk
import urllib.request, webbrowser
from pathlib import Path

import certifi
import paho.mqtt.client as mqtt
from pypresence import ActivityType, Presence

VERSION = "0.7"
REPO = "CheezPizza16/SpoolStatus"
DISCORD_APP_ID = "1587127135246753965"
CONFIG = Path.home() / ".spool_status.json"
FIELDS = [("ip", "Printer IP"), ("code", "Access code"),
          ("serial", "Serial number"), ("link", "Model link (optional)")]
MODELS = ["X2D", "X1", "X1C", "X1E", "H2S", "H2D", "H2D Pro", "H2C", "H3C",
          "P1P", "P1S", "P2S", "P3C", "A1 mini", "A1", "A2L"]


def hints(model):
    """Where to find each value on this printer's screen."""
    net = "Settings → WLAN" if model in ("P1P", "P1S") else "Settings → LAN Only"
    if model in ("X1", "X1C", "X1E"):
        net += " (older firmware: General → Network)"
    device = "Device" if model in ("P1P", "P1S", "A1", "A1 mini", "A2L") else "Device and Serial Number"
    keep = "" if model in ("P1P", "P1S") else ". You don't need to turn LAN Only on"
    return {
        "ip": net + keep,
        "code": net + keep,
        "serial": "Settings → " + device,
        "link": "Paste the web address of the model you're printing",
    }


BG, BOX, TEXT, DIM, GREEN = "#1e1f26", "#2b2d37", "#f4f4f5", "#9ca3af", "#4ade80"
STAGES = {
    1: "Leveling the bed", 2: "Heating the bed", 3: "Vibration compensation",
    4: "Changing filament", 5: "Paused", 6: "Out of filament",
    7: "Heating the nozzle", 8: "Calibrating extrusion", 9: "Scanning the bed",
    10: "Inspecting first layer", 11: "Identifying build plate",
    12: "Calibrating micro lidar", 13: "Homing toolhead",
    14: "Cleaning the nozzle", 15: "Checking nozzle temperature",
    18: "Calibrating micro lidar", 19: "Calibrating flow",
    22: "Unloading filament", 24: "Loading filament",
    25: "Calibrating motor noise", 29: "Cooling the chamber",
    39: "Calibrating nozzle offset", 49: "Heating the chamber",
    54: "Waiting for bed temperature", 58: "Thermal preconditioning",
    64: "Preparing the nozzle", 66: "Purifying chamber air",
    76: "Priming the nozzle", 77: "Preparing AMS",
}


def activity(s, started, link):
    """Turn a printer report into what Discord should show."""
    state, stage = s.get("gcode_state"), int(s.get("stg_cur", -1))
    busy = state in ("PREPARE", "RUNNING", "PAUSE") or (state == "FINISH" and stage == 66)
    if not busy:
        return {"details": "Idle", "state": "Waiting for the next print"}
    phrase = STAGES.get(stage, "Printing")
    progress = f"{s.get('mc_percent', 0)}% done"
    if s.get("total_layer_num"):
        progress = f"Layer {s.get('layer_num', 0)}/{s['total_layer_num']} | {progress}"
    if state == "PAUSE" and phrase == "Printing":
        phrase = "Paused"
    name = html.unescape(s.get("subtask_name") or "Mystery print")
    out = {"details": f"Printing {name}"[:128], "state": f"{phrase} | {progress}"}
    if state == "RUNNING":
        left = max(int(s.get("mc_remaining_time") or 0), 1)
        out["start"] = int(started)
        out["end"] = int(time.time()) + left * 60
    if link.startswith("http"):
        out["buttons"] = [{"label": "View model", "url": link}]
    return out


def start_time(s):
    if s.get("gcode_start_time") and int(s["gcode_start_time"]):
        return int(s["gcode_start_time"])
    done = int(s.get("mc_percent") or 0)
    left = int(s.get("mc_remaining_time") or 0) * 60
    return time.time() - (left * done / (100 - done) if done < 100 else 0)


def run(cfg, stop, say):
    asyncio.set_event_loop(asyncio.new_event_loop())
    status = {}

    def on_connect(client, userdata, flags, reason, properties):
        if reason.is_failure:
            say(f"Printer refused the connection: {reason}")
            return
        say("Connected to printer")
        client.subscribe(f"device/{cfg['serial']}/report")
        client.publish(f"device/{cfg['serial']}/request", json.dumps(
            {"pushing": {"sequence_id": "0", "command": "pushall"}}))

    def on_message(client, userdata, msg):
        status.update(json.loads(msg.payload).get("print", {}))

    def on_disconnect(*args):
        status.clear()
        say("Lost the printer, retrying")

    printer = mqtt.Client(mqtt.CallbackAPIVersion.VERSION2)
    printer.username_pw_set("bblp", cfg["code"])
    printer.tls_set(cert_reqs=ssl.CERT_NONE)    # self-signed certificate
    printer.tls_insecure_set(True)
    printer.on_connect = on_connect
    printer.on_message = on_message
    printer.on_disconnect = on_disconnect
    printer.connect_async(cfg["ip"], 8883)
    printer.loop_start()

    discord, job, started = None, None, 0
    while not stop.wait(15):
        try:
            if discord is None:
                new = Presence(DISCORD_APP_ID)
                new.connect()
                discord = new
            if not status.get("gcode_state"):
                discord.clear()
                continue
            name = status.get("subtask_name")
            if status["gcode_state"] not in ("PREPARE", "RUNNING", "PAUSE"):
                job = None
            elif name != job:
                job, started = name, start_time(status)
            shown = f"Bambu {cfg['model']} on SpoolStatus"
            info = activity(status, started, cfg["link"])
            if cfg.get("hide") and info["details"].startswith("Printing"):
                info["details"] = "Printing"
            info["buttons"] = info.get("buttons", []) + [
                {"label": "Get SpoolStatus", "url": f"https://github.com/{REPO}"}]
            discord.update(activity_type=ActivityType.WATCHING, name=shown, **info)
            say("Showing on Discord")
        except Exception as e:
            say(f"Discord problem, retrying: {e}")
            discord = None
    printer.disconnect()
    printer.loop_stop()
    if discord:
        try:
            discord.close()
        except Exception:
            pass


LOGO = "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"


def newer_release():
    """Return (tag, page) if GitHub has a newer release, otherwise None."""
    url = f"https://api.github.com/repos/{REPO}/releases/latest"
    context = ssl.create_default_context(cafile=certifi.where())
    with urllib.request.urlopen(url, context=context, timeout=10) as reply:
        data = json.load(reply)

    def numbers(text):
        return tuple(int(n) for n in text.lstrip("vV").split("."))

    tag = data["tag_name"]
    return (tag, data["html_url"]) if numbers(tag) > numbers(VERSION) else None


def round_rect(canvas, w, h, r, **style):
    points = [r, 1, r, 1, w - r, 1, w - r, 1, w - 1, 1, w - 1, r, w - 1, r,
              w - 1, h - r, w - 1, h - r, w - 1, h - 1, w - r, h - 1, w - r, h - 1,
              r, h - 1, r, h - 1, 1, h - 1, 1, h - r, 1, h - r, 1, r, 1, r, 1, 1]
    return canvas.create_polygon(points, smooth=True, **style)


class RoundButton(tk.Canvas):
    def __init__(self, parent, text, w, h, fill, colour, command,
                 font=("Helvetica", 13)):
        super().__init__(parent, width=w, height=h, bg=BG, highlightthickness=0,
                         cursor="hand2")
        round_rect(self, w, h, 18, fill=fill)
        self.words = self.create_text(w // 2, h // 2, text=text, fill=colour, font=font)
        self.bind("<Button-1>", lambda event: command())

    def config(self, text):
        self.itemconfig(self.words, text=text)


def round_entry(parent, **options):
    """A text box sitting on a rounded background that lights up when in use."""
    frame = tk.Canvas(parent, width=300, height=34, bg=BG, highlightthickness=0)
    shape = round_rect(frame, 300, 34, 17, fill=BOX, outline=BOX)
    entry = tk.Entry(frame, bg=BOX, fg=TEXT, insertbackground=TEXT, relief="flat",
                     bd=0, highlightthickness=0, **options)
    frame.create_window(150, 17, window=entry, width=276)
    entry.bind("<FocusIn>", lambda e: frame.itemconfig(shape, outline=GREEN))
    entry.bind("<FocusOut>", lambda e: frame.itemconfig(shape, outline=BOX))
    return frame, entry


def add_hint(widget, get_text):
    tip = None

    def show(event):
        nonlocal tip
        hide()
        tip = tk.Toplevel(widget)
        tip.wm_overrideredirect(True)
        tip.wm_geometry(f"+{event.x_root + 14}+{event.y_root + 16}")
        tk.Label(tip, text=get_text(), bg="#f4f4f5", fg="#111111", padx=8, pady=4,
                 wraplength=260, justify="left").pack()

    def hide(event=None):
        nonlocal tip
        if tip:
            tip.destroy()
            tip = None

    widget.bind("<Enter>", show)
    widget.bind("<Leave>", hide)
    widget.bind("<Key>", hide)


def main():
    root = tk.Tk()
    root.title("SpoolStatus")
    root.resizable(False, False)
    root.configure(bg=BG, padx=22, pady=16)
    try:
        saved = json.loads(CONFIG.read_text())
    except (OSError, ValueError):
        saved = {}
    model = saved.get("model") if saved.get("model") in MODELS else None
    page = tk.Frame(root, bg=BG)
    picker = tk.Frame(root, bg=BG)
    logo = tk.PhotoImage(data=LOGO)
    title = tk.Label(page, text="  SpoolStatus", image=logo, compound="left",
                     bg=BG, fg=TEXT, font=("Helvetica", 22, "bold"))
    title.image = logo    # keep a reference so it isn't thrown away
    title.pack(anchor="w", pady=(0, 4))
    tk.Label(page, text="Your print, on Discord. Hover over a box for help.",
             bg=BG, fg=DIM, wraplength=300, justify="left").pack(anchor="w", pady=(0, 8))
    boxes = {}
    for key, label in FIELDS:
        tk.Label(page, text=label, bg=BG, fg=DIM).pack(anchor="w", pady=(6, 2))
        frame, boxes[key] = round_entry(page, show="" if key == "link" else "•")
        boxes[key].insert(0, saved.get(key, ""))
        frame.pack()
        add_hint(boxes[key], lambda k=key: hints(model)[k])
        if key != "link":    # dots unless the mouse is over the box
            boxes[key].bind("<Enter>", lambda e: e.widget.config(show=""), add="+")
            boxes[key].bind("<Leave>", lambda e: e.widget.config(show="•"), add="+")
    live = {}    # settings the running connection is using
    hide = tk.BooleanVar(value=bool(saved.get("hide")))

    def on_hide():
        saved["hide"] = live["hide"] = hide.get()
        CONFIG.write_text(json.dumps(saved))

    tk.Checkbutton(page, text="Hide file name on Discord", variable=hide, command=on_hide,
                   bg=BG, fg=TEXT, activebackground=BG, activeforeground=TEXT,
                   selectcolor=BOX, highlightthickness=0).pack(anchor="w", pady=(8, 0))
    message = ["Stopped"]
    stop = None

    def toggle():
        nonlocal stop, live
        if stop:
            stop.set()
            stop = None
            button.config(text="Start")
            message[0] = "Stopped"
            return
        cfg = {k: b.get().strip() for k, b in boxes.items()}
        cfg["model"] = model
        cfg["hide"] = hide.get()
        live = cfg
        saved.update(cfg)
        if not all(cfg[k] for k in ("ip", "code", "serial")):
            message[0] = "Fill in the IP, access code and serial"
            return
        CONFIG.write_text(json.dumps(cfg))
        stop = mine = threading.Event()
        button.config(text="Stop")
        message[0] = "Connecting..."

        def say(text):
            if not mine.is_set():
                message[0] = text

        threading.Thread(target=run, args=(cfg, mine, say), daemon=True).start()

    tk.Label(page, text="Keep this app open, or your Discord status will stop updating.",
             bg=BG, fg=DIM, wraplength=300).pack(pady=(14, 0))

    button = RoundButton(page, "Start", 300, 40, GREEN, "#111111", toggle,
                         font=("Helvetica", 14, "bold"))
    button.pack(pady=(6, 6))
    label = tk.Label(page, wraplength=300, bg=BG, fg=TEXT)
    label.pack()
    tk.Label(page, bg=BG, fg=DIM, wraplength=300, font=("Helvetica", 11),
             text="Your printer details stay on this computer. Only your print "
                  "status and model link are sent to Discord.").pack(pady=(10, 0))

    tk.Label(page, text=f"v{VERSION}", bg=BG, fg=DIM).pack()

    update = tk.Label(page, text="Check for updates", bg=BG, fg=GREEN, cursor="hand2")
    update.pack()
    found = {"text": "Check for updates", "url": None}

    def check():
        try:
            release = newer_release()
            if release:
                found.update(text=f"Download {release[0]}", url=release[1])
            else:
                found.update(text="You're up to date", url=None)
        except Exception:
            found.update(text="Couldn't check for updates", url=None)

    def on_update(event):
        if found["url"]:
            webbrowser.open(found["url"])
        else:
            found["text"] = "Checking..."
            threading.Thread(target=check, daemon=True).start()

    update.bind("<Button-1>", on_update)

    def choose(name):
        nonlocal model
        model = name
        saved.update({k: b.get().strip() for k, b in boxes.items()}, model=name)
        CONFIG.write_text(json.dumps(saved))
        change.config(text=f"Printer: {name}  (change)")
        picker.pack_forget()
        page.pack()

    def show_picker(event=None):
        if stop:
            toggle()    # stop before switching printers
        page.pack_forget()
        picker.pack()

    change = tk.Label(page, bg=BG, fg=GREEN, cursor="hand2")
    change.bind("<Button-1>", show_picker)
    change.pack(pady=(8, 0))
    tk.Label(picker, text="Which printer do you have?", bg=BG, fg=TEXT,
             font=("Helvetica", 16, "bold")).grid(row=0, column=0, columnspan=3, pady=(0, 10))
    for i, name in enumerate(MODELS):
        b = RoundButton(picker, name, 96, 40, BOX, TEXT, lambda n=name: choose(n))
        b.grid(row=1 + i // 3, column=i % 3, padx=3, pady=3)
    if model:
        choose(model)
    else:
        show_picker()

    def refresh():
        label.config(text=message[0])
        update.config(text=found["text"])
        root.after(500, refresh)

    refresh()
    root.mainloop()


if __name__ == "__main__":
    main()
