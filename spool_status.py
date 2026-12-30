"""SpoolStatus: show your 3D print on Discord. Unofficial, works with Bambu Lab printers."""
import asyncio, html, json, ssl, threading, time, tkinter as tk
from pathlib import Path

import paho.mqtt.client as mqtt
from pypresence import ActivityType, Presence

DISCORD_APP_ID = "1587127135246753965"   # fill in once, before building
CONFIG = Path.home() / ".spool_status.json"
FIELDS = [("ip", "Printer IP"), ("code", "Access code"),
          ("serial", "Serial number"), ("link", "Model link (optional)")]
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
            discord.update(activity_type=ActivityType.WATCHING,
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


def main():
    root = tk.Tk()
    root.title("SpoolStatus")
    root.resizable(False, False)
    try:
        saved = json.loads(CONFIG.read_text())
    except (OSError, ValueError):
        saved = {}
    boxes = {}
    for row, (key, label) in enumerate(FIELDS):
        tk.Label(root, text=label).grid(row=row, column=0, sticky="w", padx=10, pady=4)
        boxes[key] = tk.Entry(root, width=34, show="•" if key == "code" else "")
        boxes[key].insert(0, saved.get(key, ""))
        boxes[key].grid(row=row, column=1, padx=10, pady=4)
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

    button = tk.Button(root, text="Start", width=12, command=toggle)
    button.grid(row=len(FIELDS), column=0, columnspan=2, pady=6)
    label = tk.Label(root, wraplength=360)
    label.grid(row=len(FIELDS) + 1, column=0, columnspan=2, pady=(0, 8))

    def refresh():
        label.config(text=message[0])
        root.after(500, refresh)

    refresh()
    root.mainloop()


if __name__ == "__main__":
    main()
