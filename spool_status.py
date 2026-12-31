"""SpoolStatus: show your 3D print on Discord. Unofficial, works with Bambu Lab printers."""
import asyncio, html, json, ssl, threading, time, tkinter as tk
from pathlib import Path

import paho.mqtt.client as mqtt
from pypresence import ActivityType, Presence

VERSION = "0.3"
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
            shown = f"{cfg['model']} on SpoolStatus"
            discord.update(activity_type=ActivityType.WATCHING, name=shown,
                           **activity(status, started, cfg["link"]))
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
    tk.Label(page, text="SpoolStatus", bg=BG, fg=TEXT,
             font=("Helvetica", 22, "bold")).pack(anchor="w")
    tk.Label(page, text="Your print, on Discord. Hover over a box for help.",
             bg=BG, fg=DIM).pack(anchor="w", pady=(0, 8))
    boxes = {}
    for key, label in FIELDS:
        tk.Label(page, text=label, bg=BG, fg=DIM).pack(anchor="w", pady=(6, 2))
        boxes[key] = tk.Entry(page, width=34, show="•" if key == "code" else "",
                              bg=BOX, fg=TEXT, insertbackground=TEXT, relief="flat",
                              highlightthickness=1, highlightbackground=BOX,
                              highlightcolor=GREEN)
        boxes[key].insert(0, saved.get(key, ""))
        boxes[key].pack(fill="x", ipady=5)
        add_hint(boxes[key], lambda k=key: hints(model)[k])
    message = ["Stopped"]
    stop = None

    def toggle():
        nonlocal stop
        if stop:
            stop.set()
            stop = None
            button.config(text="Start")
            message[0] = "Stopped"
            return
        cfg = {k: b.get().strip() for k, b in boxes.items()}
        cfg["model"] = model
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

    button = tk.Label(page, text="Start", bg=GREEN, fg="#111111", pady=8,
                      cursor="hand2", font=("Helvetica", 14, "bold"))
    button.bind("<Button-1>", lambda event: toggle())
    button.pack(fill="x", pady=(16, 6))
    label = tk.Label(page, wraplength=300, bg=BG, fg=TEXT)
    label.pack()
    tk.Label(page, bg=BG, fg=DIM, wraplength=300, font=("Helvetica", 11),
             text="Your printer details stay on this computer. Only your print "
                  "status and model link are sent to Discord.").pack(pady=(10, 0))

    tk.Label(page, text=f"v{VERSION}", bg=BG, fg=DIM).pack()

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
        b = tk.Label(picker, text=name, bg=BOX, fg=TEXT, width=10, pady=10, cursor="hand2")
        b.bind("<Button-1>", lambda event, n=name: choose(n))
        b.grid(row=1 + i // 3, column=i % 3, padx=3, pady=3)
    if model:
        choose(model)
    else:
        show_picker()

    def refresh():
        label.config(text=message[0])
        root.after(500, refresh)

    refresh()
    root.mainloop()


if __name__ == "__main__":
    main()
