"""SpoolStatus: show your 3D print on Discord. Unofficial, works with Bambu Lab printers."""
import asyncio, copy, html, json, ssl, threading, time, tkinter as tk
import sys, urllib.request, webbrowser
from pathlib import Path

import certifi
import paho.mqtt.client as mqtt
from pypresence import ActivityType, Presence

# "hand2" looks like a Windows cursor on a Mac, which has its own pointing hand
HAND = "pointinghand" if sys.platform == "darwin" else "hand2"
VERSION = "0.9"
REPO = "CheezPizza16/SpoolStatus"
DISCORD_APP_ID = "1587127135246753965"
# Printer photos live in the printers/ folder of this repo, named after the model in
# lowercase with no spaces (p1s.png, h2dpro.png, a1mini.png ...). To use Discord Art
# Assets instead, upload the images under those same names and set this to "".
IMAGE_BASE = f"https://raw.githubusercontent.com/{REPO}/main/printers/"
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
# Rough colour names for the AMS spool colour (matched to the nearest one).
COLOURS = {
    "Black": (20, 20, 20), "White": (245, 245, 245), "Grey": (130, 130, 130),
    "Red": (220, 30, 30), "Orange": (255, 140, 0), "Yellow": (250, 220, 0),
    "Green": (30, 160, 60), "Cyan": (0, 190, 210), "Blue": (30, 70, 220),
    "Purple": (130, 50, 190), "Pink": (255, 120, 180), "Brown": (110, 70, 40),
}


def is_busy(s):
    state, stage = s.get("gcode_state"), int(s.get("stg_cur", -1))
    return state in ("PREPARE", "RUNNING", "PAUSE") or (state == "FINISH" and stage == 66)


def activity(s, started, link):
    """Turn a printer report into what Discord should show."""
    state, stage = s.get("gcode_state"), int(s.get("stg_cur", -1))
    if not is_busy(s):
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


def merge(old, new):
    """Fold a partial printer report into what we already know.

    Printers (the P1 and A1 series especially) only send what changed, and the AMS
    data is nested, so a plain dict.update would throw away the spool list whenever
    a report carried only, say, a new "tray_now". Dicts are merged key by key, and
    lists of things with an "id" (AMS units, their trays, extruders) item by item.
    """
    for key, value in new.items():
        before = old.get(key)
        if isinstance(value, dict) and isinstance(before, dict):
            merge(before, value)
        elif (isinstance(value, list) and isinstance(before, list) and value and before
              and all(isinstance(i, dict) and "id" in i for i in value + before)):
            known = {str(i["id"]): i for i in before}
            for item in value:
                if str(item["id"]) in known:
                    merge(known[str(item["id"])], item)
                else:
                    before.append(item)
        else:
            old[key] = value
    return old


def current_spool(s):
    """Which spool is feeding the printer: "ext", (ams unit, slot) or None."""
    try:
        extruder = (s.get("device") or {}).get("extruder") or {}
        if extruder.get("info"):    # dual nozzle printers report the spool per extruder
            active = (int(extruder.get("state", 0)) >> 4) & 0xF
            for item in extruder["info"]:
                if int(item["id"]) == active:
                    now = int(item["snow"])
                    if now == 0xFFFF:
                        return None
                    unit, slot = now >> 8, now & 0xFF
                    return "ext" if unit == 254 else (unit, slot)
        now = int((s.get("ams") or {}).get("tray_now", 255))
    except (TypeError, ValueError, KeyError):
        return None
    if now == 254:
        return "ext"
    if now >= 255:
        return None
    return divmod(now, 4) if now < 128 else (now, 0)    # AMS HT units count from 128


def colour_name(code):
    try:
        rgb = tuple(int(code[i:i + 2], 16) for i in (0, 2, 4))
    except (TypeError, ValueError):
        return ""
    return min(COLOURS, key=lambda n: sum((a - b) ** 2 for a, b in zip(COLOURS[n], rgb)))


def filament_text(s):
    """Describe the spool in use, like "PLA Basic | Blue | 85% left | AMS A3"."""
    spot = current_spool(s)
    if spot is None:
        return ""
    try:
        if spot == "ext":
            tray = s.get("vt_tray") or {}
            if isinstance(tray, list):
                tray = tray[0] if tray else {}
            where = "External spool"
        else:
            unit, slot = spot
            tray = next((t for u in (s.get("ams") or {}).get("ams", [])
                         if int(u["id"]) == unit for t in u.get("tray", [])
                         if int(t["id"]) == slot), {})
            letter = chr(65 + unit) if unit < 128 else f"HT-{chr(65 + unit - 128)}"
            where = f"AMS {letter}{slot + 1}" if unit < 128 else f"AMS {letter}"
        material = tray.get("tray_sub_brands") or tray.get("tray_type")
        if not material:
            return ""    # empty slot
        parts = [material, colour_name(tray.get("tray_color")), where]
        if int(tray.get("remain", -1)) >= 0:
            parts.insert(2, f"{int(tray['remain'])}% left")
        return " | ".join(p for p in parts if p)
    except (TypeError, ValueError, KeyError, AttributeError):
        return ""


_images = {}    # picture name -> (link or None, when it was checked)


def printer_image(model):
    """The picture Discord should show for this printer, or None if there isn't one."""
    name = model.lower().replace(" ", "")
    if not IMAGE_BASE:
        return name    # a Discord Art Asset with the same name
    cached = _images.get(name)
    if cached and (cached[0] or time.time() - cached[1] < 300):
        return cached[0]
    url, found = f"{IMAGE_BASE}{name}.png", None
    try:
        context = ssl.create_default_context(cafile=certifi.where())
        urllib.request.urlopen(urllib.request.Request(url, method="HEAD"),
                               context=context, timeout=5).close()
        found = url
    except Exception:
        pass    # no picture uploaded for this model yet, so Discord just shows none
    _images[name] = (found, time.time())
    return found


class Link:
    """One printer's connection, and the latest picture of what it's doing."""

    def __init__(self, cfg, label, say):
        self.cfg, self.label, self.say = cfg, label, say
        self.status, self.lock = {}, threading.Lock()
        self.job, self.started = None, 0
        self.client = mqtt.Client(mqtt.CallbackAPIVersion.VERSION2)
        self.client.username_pw_set("bblp", cfg["code"])
        self.client.tls_set(cert_reqs=ssl.CERT_NONE)    # self-signed certificate
        self.client.tls_insecure_set(True)
        self.client.on_connect = self.on_connect
        self.client.on_message = self.on_message
        self.client.on_disconnect = self.on_disconnect
        self.client.connect_async(cfg["ip"], 8883)
        self.client.loop_start()

    def tell(self, text):
        self.say(f"{self.label}: {text}" if self.label else text)

    def on_connect(self, client, userdata, flags, reason, properties):
        if reason.is_failure:
            self.tell(f"Printer refused the connection: {reason}")
            return
        self.tell("Connected to printer")
        client.subscribe(f"device/{self.cfg['serial']}/report")
        client.publish(f"device/{self.cfg['serial']}/request", json.dumps(
            {"pushing": {"sequence_id": "0", "command": "pushall"}}))

    def on_message(self, client, userdata, msg):
        report = json.loads(msg.payload).get("print", {})
        with self.lock:
            merge(self.status, report)

    def on_disconnect(self, *args):
        with self.lock:
            self.status.clear()
        self.tell("Lost the printer, retrying")

    def snapshot(self):
        with self.lock:
            return copy.deepcopy(self.status)

    def track(self, s):
        """Remember when the current print started."""
        name = s.get("subtask_name")
        if s["gcode_state"] not in ("PREPARE", "RUNNING", "PAUSE"):
            self.job = None
        elif name != self.job:
            self.job, self.started = name, start_time(s)

    def close(self):
        self.client.disconnect()
        self.client.loop_stop()


def labels(printers):
    """Names for the printers: just the model, numbered if there are two of a kind."""
    if len(printers) == 1:
        return [""]
    count = {}
    for p in printers:
        count[p["model"]] = count.get(p["model"], 0) + 1
    seen, out = {}, []
    for p in printers:
        seen[p["model"]] = seen.get(p["model"], 0) + 1
        out.append(p["model"] if count[p["model"]] == 1 else f"{p['model']} #{seen[p['model']]}")
    return out


def run(cfg, stop, say):
    asyncio.set_event_loop(asyncio.new_event_loop())
    links = [Link(p, name, say) for p, name in zip(cfg["printers"], labels(cfg["printers"]))]
    discord, last = None, None
    while not stop.wait(15):
        try:
            if discord is None:
                new = Presence(DISCORD_APP_ID)
                new.connect()
                discord = new
            live = []
            for link in links:
                s = link.snapshot()
                if s.get("gcode_state"):
                    link.track(s)
                    live.append((link, s))
            if not live:
                discord.clear()
                continue
            busy = [x for x in live if is_busy(x[1])]
            if busy:    # whichever printer started printing most recently
                link, status = max(busy, key=lambda x: x[0].started)
            else:       # nothing printing: stay on the printer we last showed
                link, status = next((x for x in live if x[0] is last), live[0])
            last = link
            model = link.cfg["model"]
            shown = f"Bambu {model} on SpoolStatus"
            info = activity(status, link.started, link.cfg["link"])
            if cfg.get("hide") and info["details"].startswith("Printing"):
                info["details"] = "Printing"
            hover = [f"Bambu {model}"]
            if cfg.get("ams", True) and is_busy(status):
                hover.append(filament_text(status))
            info["large_text"] = " | ".join(h for h in hover if h)[:128]
            info["large_image"] = printer_image(model)
            info["buttons"] = info.get("buttons", []) + [
                {"label": "Get SpoolStatus", "url": f"https://github.com/{REPO}"}]
            discord.update(activity_type=ActivityType.WATCHING, name=shown, **info)
            say("Showing on Discord")
        except Exception as e:
            say(f"Discord problem, retrying: {e}")
            discord = None
    for link in links:
        link.close()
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
                         cursor=HAND)
        round_rect(self, w, h, 18, fill=fill)
        self.words = self.create_text(w // 2, h // 2, text=text, fill=colour, font=font)
        self.bind("<Button-1>", lambda event: command())

    def config(self, text):
        self.itemconfig(self.words, text=text)


THUMBS = {
    "x1": "iVBORw0KGgoAAAANSUhEUgAAAEwAAABMCAIAAABI9cZ8AAAKI0lEQVR4nO1a328bxxH+ZnbvSFGq7Da169itXw0EbRqgaP///6DtU9EGDWDHdQwbjmVFokjezkwf5m65PFIUxZMU28g8SMe74+18N7++mSU9ffoUlwgRATCzy24YKP58l9tbBUAEDDAAvgoRAAJuF57LbT8/SywQllBp67c+MeEt14jobtDetkmje2bnpS50N2tnIaI91trdALHA9omJme2IM96ZuW5DdlR+W0x+NvILyM9FfgH5ucinnV13lHiDz9r6vswZ1A0ut7vcGEgzCyGUMPKx00MDFvN5e3y37jMIZIZhZoeHh8fHRzHGGCLHwMQgwIiYGMYcYow/vj958eIFMwMIIQDwYyJS1RK5vwu/amaq2rvhjkCaWdM0ZsbMqnr8q+N4MD46OhoRq5rBRIRDlJQkJa45QR8+eHB6+hOA2ewipRRCyCABOIyMJOMsT94pSDMbjUZff/11CGE2m7keH05PJc4XVaXjKCIVhS9+/Zvp2dlP52ci0jTN737/6NGXX568fw/Y+fk5My9ddy1czUxE/AUMDOZ9QBKRiIxGo7/89W+Hk8l3//2OmD98OHn79u2sCjUwqoIlnV3MTsPo6dM//Ps//2IQ1DgGVXn58vvJZOLumvGgMxd14l7KZm7tuwaZNUspmVmS1Mya+Xzu5gohLs4v6lgLUaziweFhUomRCZCUxqNxjDHGDevmaYvjJWrPuMH31hN710lXREWYOcYokppF48lBVRaNJpEQwnR69s9//L1TG5JkPB6XcZhD2lFiqYwBBBjMiFqv3qjqLvgHZVfv6FRV1GIVY4gqOl8sAocQgqmlpiEOzCxJmAKzK0wpJbcPgQztQ1RETWFuvRYV83q09nW4EuqeIL3uuRmZWVJi5sdPHotIzrroPC3fdnZ2dnh0NJlMRHVU1yEEYoYBgKikJokkf0KxEEIIzOEyTTLULTgHxKQqEdV1rao/vPphPp+JJGZOKVVVVS6cs0hdV6r65MkTEanrOsZYDNDMDKrSNI2Huogw83R6wUwppSspxJarw92VF03z/csX0jQhxrqum6Y5PDx0G3olNLOqqo6OjkTk1atXIYR79+4tFouTk5NWdYKpqYpXSnRZjZmPj+8lSfP5wn1nv/wzKLsCAIGJYgyHk4kbMBdxZg4h1HUtSb747RfPnj17/vy5W+nx48dVVX377bdtITGISkoJgIiICABmFhG/oSWMnnPvEiQAVVNRIlaxwFzXtYgQiJhcLTcjMV1cXCwWC1VdLBYAVHU2m+X0AwIzV1WVuZuX4qZpODAIIVxRKnu+2ovPYe4KExFVASFWlVvPLemOms+klM7Pzx89euTnHzx48Pr16xBCjLGd7hJM2zj0iuIvInCAgTlscdUrq+CgOmktbwYB0+l0Pp/7VQdZVVVVVdmer1+/ruvaIb18+XI6narobDYrHwggpeTu6imaCAYDeRHdVdVesh3mrmaq5imhlGxAYMla3rx50zRNeQ8RBWIQSNl5nd+fm4+Dg4N6NJ7PT/cIxBLnsFYLMFPilppkLcsDt7ejqqoq108zUxMVZSIxQed1quqWVFUiiiECGNaEIKLw6etSRGuhkn/ZAwwEJlbVpmnybornIRFxwO7PBAagRujMmK/6V87Pz800BO6W2hdk6ei7D95dFSbviwkKVfWSzcxiUvpqLnqeVwCoqEbz75YKOMjypYewLeXsCrL3+Vo4HSkAc8bZdfHl7m0JI2cXg5kJEWWAmQO4Av6c/BHYaWJymUtuiMndcZqpF3+DgchbChgMbeCVeruv5iEAMbjd7V3OULLTWhZY2YKVq/eUvBVa1/YfIvmMmkG1h629pNoSg2xk85ysZtSmsMLgpdJ0STt5pTHyDZtBXukbjkFEUmq8VHoG1C55+ugpDziyB6LIugCZwUzz7mi+J7uriObstbuevUgZSutERE3LtXLZKFHlYUd2QxFxkotuM7/wUIARApupmcLaknNd9a6w5K5P8R9VmDNsZQ7OS9yM2YZuUjdvtira963FK2vZXFVVf/7mm9HoIDC/+/Hdu9lbYh6SY4cNl63IB2bdzKIdavRSRTvjWPWlnn2sY3bPn78IITapgZn3zdlht1T1/OSbBNk5l5lDXF0+D93ctjkhoaM1pTZlClXVV6/+pyLz+fzBw4f3ju/Rpp/c9BJPmbfyeT8e0E8Czpud72DVRGVeNbMQQgYAWsZfTiolDSCiKkZlNrPRaBRicPK0TZnLI9bMBliy7eLZQGYC4+43JJnntdS8r4GtGHmDogZVFZUcw8QbEJbm2q7p/q2WzytEkmmXRTzl0JJ/5gMVBSHTOh8ClEt7fvLjdh9ludhy4rwzS1kJziHjD6iKqKgKQAYcTiaTycS7DQBEDFjJFqi3t9FxIwCq6v20qr579y43ZaZOepbxfB0NB5QQa/9aSik1IqIwVWmbKWbOzXGvnDj4nhI5Pn2sbh0HzDGsmn/9dy1evZS9LNnVDBFpUiOS1DQgfPjw4fT01FlO2TTlg2zV5XmQ5yF/Ke7GmSd58jbrNu32rZQDGY+qpJSSGdSUja3oQrBWslTVzZVzqU/Qe3d6dWlpuubR7P4yCKSPD1U7DgDgktq13ny1Z2C9O9c/UnHbFumlsfLS1dl1SxiIapO82XdyZ8tOarXQZx63JKirr2CN7uWr3saRH17XY21Hgr4l3FVEpBFNpjBS2Mp21fr962CsI7cb1zUzVZNNV9eRbJGd3HX9Ka6BqEpSFbXiJfdSzvq3yjOZAOZLvRehbZAvvWD96xsXKi8NTTzdJtTSNBstuXvq73kyAFPVteTUu3/j+RsgA0TkM28R9YBEB++y/iAflEF72f3LCtJ1pxuR7KLqoO143zhVU9DS8TaS0rKH7l3NnplZW+ZDfqimbauzrwxxV1Iz1WQqMEqSAHJetvKzjk7aMC4Gx70X0bO2n+gYz6BKOQAktawcRDFWKc1jbHcjndZtWzXGEuQ6PGSPhRFAvNPYaanaauDs14WQR0sITETj8fiPf/oqMlP3i4cyZ5beWILJkuMtf/R85lt359MpGGXDvaLHVd3WrnVyA8TOSKNxPR6PFouD8aiOzFbEZM+S6zTIlvM4KQetDjKllJoUQmhSqqt6+095bqZObnyoiATiOlaT8YiZgWVnuzEgex/zGSamQD1jBpcUiMg3Z6+r4Qrlevjw4bVRdg+6f//+/fv3iQiwlal3WQMK8X6y3Z8lJm533bHqeGYmSZIkEfHtysVicXp6epm7brFkGzh7g0Q3v1kOPHaT9R5lnb4D+UT7r/TY9RyzXQYxnnJkfK3BxMaTa5faR145wrpy6aEjyY3HP7tkZdph2s+qzFKGvKOrs+vHY4F1Prj9ZqyxiMvkY7HkrcovID9u2cWx96d1tyTXyg7rN28snh9Xdr1VGTSt+3jk88+uW1zXa9JOI8mb1+uGZL3dyZKZMD51S+5ogE8b5I7yfx02mXvnSquxAAAAAElFTkSuQmCC",
    "a1": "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",
    "a1mini": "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",
    "a2l": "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",
    "h2c": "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",
    "h2d": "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",
    "h2dpro": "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",
    "h2s": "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",
    "h3c": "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",
    "p1p": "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",
    "p1s": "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",
    "p2s": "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",
    "p3c": "iVBORw0KGgoAAAANSUhEUgAAAEwAAABMCAIAAABI9cZ8AAAKrUlEQVR42u1bW28cRRauW1df5oI9jqNAgJAEEMLwsEgE5RmJ38X+BR75B7zs7h/gHYldiewlWqHFASlOSHyZW/dMd1334bMrzXg8HnvaTgKph9G4p2e6vjrfOec7p8r07bffJicMSikhxHtPLmbg9zEu7imEEEGIJ8QTQvAUSgkhlBB60Q++hN+fAQmEdaiU/I4GW0yny0F70SYVYOYRSw/RXTKdKKXneNbyBhA1bC/Z8N4viVNcmrmeI88Z+QOMVyBfgXyJhriE9BBi4PFgiMjhjwbuYYyFP5sBeRHRNQBzzimljDF1GOGJuIdSGkVRHMdCCGuttXYymURRFEVRU3MTjcMjhCillFKEkFardf369V6vF8dxmqZZluE1SZJ2u93pdLrdbqfTYYxNJpM8z4fD4ebmptb6q6++2t3dlVI2gpO++eabDSI0xjDGrl69+t57721tbb377rvXrl3LskwIwTlnjFFKOecwNed8Op3+/PPPe3t7zjkhhFJqZ2dHa00I+eabb6qqYoy9QCAppUqpzc3Nra2tW7duZVlmrS2KoigK7721FjAIIdZaQkiaplrrhw8f3nznnWuvv14UxWAwUEpNJpPd3d3bt28fHBx8++23WZY5514IulJKq6r67LPPPv30U845IYRz3u1219fXvfetVptxliZJr9dLkkRrnSQJpfTrr78ej8f/297efvBgbW3Ne885xxLsPHq00eu1Wi1jzOpFQgMg4VF3797985dfxkkCL7LWjscjZ12lVFmWVTm11j19+pRSVoyHnvhHj5/89z//NKpSk0w5NhgMsDT9ft9akySpVlWv13v8+PHqEagBkNbadru99eGHf/3bX6pKw9+qqpxOCqNVqUyn3SHOEkooj9rtNvVOcPbd938vlUnibDIteZwWRTGZTCilzrk0TaWU02mZJAnnfPXYI1Ynqtb6+vXrf/rkk97GBqOUc84Z10aDeJRSIYQxJsReYy1j9Lvv/zEYjrJWyxjDlfHeO+e89+vr64yxPM8Hg0Ecx40UtKvmSUqptXZjY6Oqql8fP8avVVU1GAzyorDGWGsppWVZIvbAe7XWDx484Jyrqjpst1DKORdC5HmOdUFAxldWrCoboKv3Psuy+/fvj0ajsiwHg8FkMgES7z3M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",
    "x1c": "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",
    "x1e": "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",
    "x2d": "iVBORw0KGgoAAAANSUhEUgAAAEwAAABMCAIAAABI9cZ8AAAMRklEQVR42u1byW5bRxat6c0cJVkiJVmdwE46MRIDMQxn4XxBttlkk11+Jh/R/Q1ZeJFtNmmgEcBIQ4YRK3JTkiVFEymSj2+osRfXrrymJIomKSuDa0E8Uo/FOnXPvffcW094bW0NXTAwxgghYwy6mgHzw7i6X0EIMYQMQgYhBL+CMUIII4Sv+offwPxDIAFhESpGf6JBRtPpzaC9apMyYOYrlr5E94bphDGe4LfGNwArYPuDDWPMmDjZGzPXNfKcoL/AeAvyLci3IKdKJxhjQma5sKuKrsXgPjrQa62LcdIYo5RSSvm+P1n+PDdPXglCrbUQoggDIaSNMVpTSjFGGBNjjDHG8zxCCKMUE4IQcl03iqJSqbSxsYEQYmwGZmBXgTDP8yiKGo0GpZQQ4nkeY8xxmOd5QRBKKQkhlLIojMIoPD1tU+ZorUtRVKtWM87vfvzx2trazz///M033+R5TimdEietVCqzdHFCsiz78MMPv/jii3q9vrS0dO/ePd/3wyhiThSW6svN5vHxIWKG44QExijT+u+2iHv6151kdzvX+sbNv5WjaHtn586dO0tLS99//73neVOCZLO1Ied8cXHxq6++evToUavVYozBJg64x5XneenO1qbn46BOgoqDkWg93a5E0eLgJHQwd71weSX0fSElIWR9ff3hw4ePHj3a2NjwfX8anGzmRP3888/7/f7x8XGj0fB9P/C9TDLGK5iwWpmg3ESL/tw7AcaYZgE/OFoJ2U3hcaXZwlLaaCJjsiyTUnLOuRAPHz588uRJGIZKqd8FSKVUuVx+8ODB5ubmJ598EkURmFHiEmZVSmk1Ukbcml+rVeZDxhg/RXduxs2AVpBO0tSUq49bL4xSQRTmWZ5lWbvd/uCDD1zXtaHrmkFijLMsu3Xr1traWrvdrlQqGGPGWJKmmSph6jJKup1fB/GJCOPjAcYYb/3n6Gi3fZukkcjbvX6ysMyWVpuNxX/98ENjqVEul9snJ83mcrlczrJsmvAzszwJUbTZbD579uyf//wHIRQhzBjN8jxT1Xq99vdbN3a2Wnv7O9XlwPVdgkj311SkYpuaShhq5qbJXj3O4l63e9pllDHH6fV6d+7cKZfLcRxfBHKcaguvrKzMJN7cvn17bm4uSRKtdbvTcV1PK4kQEkIQ4jgOSzNOiDFGLS0tGYMMlpS4WshSGMRp5jLKhcSEKiUppQghz/PCMFxcXNzY2FhfXx+tgUZDZTMhqlKqUqmUSqVffvmlVCqtrizzpP/s+b4xeH5+bmlpMR+0X+x2KDE3bswtzJdPjw+3Do4oYqWw6jFFZUpYjRDiuI4xTEqpteacc8673e7CwoLjOFLKEUhGF9Az80lKKaWUYByVKyg71Wk3SRLX9biQ/GRzkOs07ZWiUj+O9578+zQnLw465VKpc9LDQeLWGjSYM0grpUAGgXwlhPi+77ruOD414p7ZWNLaUxtzdHBAWL+daS6kMUiKzAlppx8rKQeDfq1a8kvzSf+EYJqm+XKj7pYXeikPjUbISCmtWZRSIA+njxpkJplDCAGOFMdxtVKWtXdi5bkOk1JUq/U2qSvse56DEArC0okMFPEd5mCEXT/oSUcilguplFZKSSnhVWutlNJaT1+RsCltqLUGb2SMCSEqlQqhlGdZFEWDwcAYpJQiRjPGGHMYQ5QSrBSjmBBCKaWEKCWMVpxz0OIw7PxA2tfl6pB/siltSAi5e/eu4zgnJydZltXr9SzL0jQNgkApxRjTWrfbp71ej3NOKd3f35dS5nkObw8PD7XWGGPX9VzXtfWkbflmWTYYDKZsZ02YJ2EFlNJGo8kYSdPEGJPlGc+51lobbYyhlN6/f/+jjz7a3d09OjoKw5BSCgqBEOK5nkFma2srjuMgCBhlXHAhBNSTkHtc1/3ss88WFhZ+/PHHwWAwvh4YCrZsYqImSfLgwYNPP/30p59+klKkacJzLqXIsxwTEgRBtVqNoogxdv/+fcdxEEIHBwe+72dZFsfxjRs3CCFgpWq1yhgr0gxIyxhjjAVBsLKy8uTJE3D7CbqybMq0cXx8PBjESqleL9Za1WqVXq+HMe10TqUUcRx3u11CiOu6hBDHcYDD9XpdKTUYDAQXSikpJCUUYQTuB68A+/Hjx+vr62i64xlW5PT4E8E+QYJ2XU8pVSpFaZp2uzHGFCHc6bTL5bLWWkkFK4ZFF2Ug59ygl/u9u7crhHBeDUopfAUaBVMeyfyfT47feLeF1XvvvXfz5s39/f3Nzc0sy5RSRhsuRLlcDsMwz/PDo8NB8tKdjDHQE4Hr1dVVCDBc8MPDQ2MMxNIoioQQkJaklO+//77jOLOsJ8fHCWva2dn57rvvOOdaawgtucwpJQihPM93d3d3d3ellJRS13XzPGeMdbtdzrkQ4ssvv4RWldYa7AyoADm0TowxSZKMeb52ESXZNAcpxpg0TTudzvz8PEKo2WzmeR7HcZ7nhJBGo5Gm6f7+PkKoVCqVSiVjjOM4jDFIM7YZB/sFWVEIAfE2CAJjTJZlWmtLhKI9hxZ5hbLOGBNF0erqKmiUJEnyPActlmUZJENKqVIqTdN6vX5wcCClzPIcvmur4TzPrVVBOcVxjDFO0xQaXxMYw97AJj4tsguCtmKtVgNDtVotrXWtVguCIAxDCD+UUs55v9+vVCpxvxd47PC4A/sC9pmbq1PKer1ev9+3su5S7XrRn+Bzy5RpLQkAWq3W8vJys9n0fb9arcIWQi59+vQpKLh3333Xdd00TYUQjcW5g6MO1Bywmt3dPbAYIQScEKwH8nVilo2y5OtOpJTa39/vdrsg9AA8NESEENCnfP78OaUUIdPvx1vbLzzP1a8GY2x1dTVJEmsE636u61YqlTzPr0eg2wdgwGha65OTEyGEejWgjAABADihkqKUuq5DCAFOwiSNRgMVnlLAGGOECSEGmSAIWq1WUQxdlNUtL2YfeEBtUUo9z/N9H9KDlBKSgQ08YBb4EAoOS1fInxYhRFqMsUEGGaS0Kmq9iwJP8TSluCMY4xn4pJUynPMwDGEpNmBAgLW09H0frG39zS7dLq64XGSQ0ebSWDg6OM0ApF2c1jrPcymlEMKWvEBdQghcQ50BWR6QF1d5vnEMGt2nu6pSy5LHmgLitf3EvhYzgb1hMBgopTjndh6YwfYBbJvHGKO0sp4//tqKuzCtJW3rCSxpDVjECT4GN4Ak+Prrr7XWnU7n8ePHQ8K9uD5r3uJevOkUAhjsKYW9hqACb8+uTAjx/Plzzvne3l4cx/V63d5z9tR1Amyzl3XF4AGWHNr44hKhDh4Mkm+//TbP83v37lUqFUgzZ2WKvSi6/TWAtBaDdUAtwjkv9tqUUpQSgrF51bZECFXKZREEkOWHBI11b+B5kbHXIwYsXaWUvu+trq44DpNSCs7TLFNSvjpLB4sYDVmLsTzP0yyVUg4lt6EUZ6XC6zaXh0utS79/6WMNkPcZK0mppFTGGK0RIQwxYkNlkcOEEMSllGpE5igGnmnO7cYV6KP9AdKgEKLb7UIBYUNuERUQdcg5beY4l64W56WWvDxPjr8f54ZWsCQkvZdWQgigWrLBRbHmONdE5yqBYio+i/ai3Z9NS7JIV1j9UPQvWvI3zf0qoZ/962StidElpZ1k2mMGJZXVAEV9V9z4s3UDEHgED82ZMXFxPwuQWhXTYxHDUOlgPzn7pyFsvy8xUBQAFiccuY0I7pa9RZ8cSh5opmMG9SRwFRI3LL1oWFtzDCEsdrGGXHrI1BPnyd+060yqEMdxbENtBBvPaoniPENhqbiJl0bX0U47rSUxxr7v25wBleTQmgDAWbc8S9GiMYul2eh4O5s8OeIEtlar3b17N47joo4t1lxnR7Fctm+tAIDyGrpBwPMJuDbLPAlynDEGHfThzsV521ykKDTLi9Ww1np7eztN0yzLyuXy6uoqyH247XWLSUsZvLi4OLFPuq4L6sxxHPvEMZxhDAkAO+xxAJxqJUkSBAEhBNKslDJJEvtcL5DFNprH0eLnk25ikCPMde4PDz3LbKloL4C6NhSPmG1McTcbup7N7+Pvjn34qPgU0lB8mn73X/Y40TWNiTdokuj6+/k3ptFq9qL+/Tg43/5fyFuQ1z7GF7Tsj7XoETefmzyvObq+yTFtt+4PwYI/gyVHUPfl42uzdZVrSa2XCnTyJ7PhXzdP/g+woU6NRhPS5gAAAABJRU5ErkJggg==",
}


class PrinterTile(tk.Canvas):
    """A picker button with the printer's picture above its name."""

    def __init__(self, parent, name, command):
        super().__init__(parent, width=88, height=100, bg=BG, highlightthickness=0,
                         cursor=HAND)
        round_rect(self, 88, 100, 18, fill=BOX)
        data = THUMBS.get(name.lower().replace(" ", ""))
        if data:
            self.picture = tk.PhotoImage(data=data)
            self.create_image(44, 43, image=self.picture)
        self.create_text(44, 88 if data else 50, text=name, fill=TEXT,
                         font=("Helvetica", 11))
        self.bind("<Button-1>", lambda event: command())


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
    if "printers" not in saved:    # settings from before multi-printer support
        saved["printers"] = [{k: saved.get(k, "") for k in ("model", "ip", "code", "serial", "link")}]
    printers = [p for p in saved["printers"] if isinstance(p, dict)] or [{}]
    for p in printers:
        for key in ("ip", "code", "serial", "link"):
            p.setdefault(key, "")
        if p.get("model") not in MODELS:
            p["model"] = None
    current = [min(max(int(saved.get("selected", 0)), 0), len(printers) - 1)]
    page = tk.Frame(root, bg=BG)
    picker = tk.Frame(root, bg=BG)
    logo = tk.PhotoImage(data=LOGO)
    title = tk.Label(page, text="  SpoolStatus", image=logo, compound="left",
                     bg=BG, fg=TEXT, font=("Helvetica", 22, "bold"))
    title.image = logo    # keep a reference so it isn't thrown away
    title.pack(anchor="w", pady=(0, 4))
    tk.Label(page, text="Your print, on Discord. Hover over a box for help.",
             bg=BG, fg=DIM, wraplength=300, justify="left").pack(anchor="w", pady=(0, 8))
    tabs = tk.Frame(page, bg=BG)    # one button per saved printer
    tabs.pack()
    boxes = {}
    for key, label in FIELDS:
        tk.Label(page, text=label, bg=BG, fg=DIM).pack(anchor="w", pady=(6, 2))
        frame, boxes[key] = round_entry(page, show="" if key == "link" else "•")
        frame.pack()
        add_hint(boxes[key], lambda k=key: hints(printers[current[0]]["model"])[k])
        if key != "link":    # dots unless the mouse is over the box
            boxes[key].bind("<Enter>", lambda e: e.widget.config(show=""), add="+")
            boxes[key].bind("<Leave>", lambda e: e.widget.config(show="•"), add="+")
    live = {}    # settings the running connection is using
    hide = tk.BooleanVar(value=bool(saved.get("hide")))
    ams = tk.BooleanVar(value=bool(saved.get("ams", True)))

    def store():
        """Copy what's typed in the boxes into the selected printer."""
        printers[current[0]].update({k: b.get().strip() for k, b in boxes.items()})

    def persist():
        saved.update(printers=printers, selected=current[0], hide=hide.get(), ams=ams.get())
        for old in ("model", "ip", "code", "serial", "link"):
            saved.pop(old, None)    # the single-printer settings, now inside "printers"
        CONFIG.write_text(json.dumps(saved))

    def on_hide():
        live["hide"] = hide.get()
        store()
        persist()

    def on_ams():
        live["ams"] = ams.get()
        store()
        persist()

    for text, variable, command in (("Hide file name on Discord", hide, on_hide),
                                    ("Show the AMS filament on Discord", ams, on_ams)):
        tk.Checkbutton(page, text=text, variable=variable, command=command,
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
        store()
        persist()
        if not all(p["model"] and p["ip"] and p["code"] and p["serial"] for p in printers):
            message[0] = ("Fill in the IP, access code and serial"
                          + (" for every printer" if len(printers) > 1 else ""))
            return
        live = {"printers": [dict(p) for p in printers], "hide": hide.get(), "ams": ams.get()}
        stop = mine = threading.Event()
        button.config(text="Stop")
        message[0] = "Connecting..."

        def say(text):
            if not mine.is_set():
                message[0] = text

        threading.Thread(target=run, args=(live, mine, say), daemon=True).start()

    tk.Label(page, text="Keep this app open, or your Discord status will stop updating.",
             bg=BG, fg=DIM, wraplength=300).pack(pady=(14, 0))

    button = RoundButton(page, "Start", 300, 40, GREEN, "#111111", toggle,
                         font=("Helvetica", 14, "bold"))
    button.pack(pady=(6, 6))
    label = tk.Label(page, wraplength=300, bg=BG, fg=TEXT)
    label.pack()
    tk.Label(page, bg=BG, fg=DIM, wraplength=300, font=("Helvetica", 11),
             text="Your printer details stay on this computer. Only your print "
                  "status, filament info and model link are sent to Discord.").pack(pady=(10, 0))

    tk.Label(page, text=f"v{VERSION}", bg=BG, fg=DIM).pack()

    update = tk.Label(page, text="Check for updates", bg=BG, fg=GREEN, cursor=HAND)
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

    def show_tabs():
        for widget in tabs.winfo_children():
            widget.destroy()
        if len(printers) > 1:    # with one printer there's nothing to switch between
            names = labels([{"model": p["model"] or "?"} for p in printers])
            for i, name in enumerate(names):
                chosen = i == current[0]
                b = RoundButton(tabs, name, 92, 30, GREEN if chosen else BOX,
                                "#111111" if chosen else TEXT, lambda i=i: switch(i),
                                font=("Helvetica", 11))
                b.grid(row=i // 3, column=i % 3, padx=3, pady=3)
        remove.pack_forget()
        if len(printers) > 1:
            remove.pack(pady=(4, 0))

    def load():
        """Show the selected printer's details in the boxes."""
        for key, box in boxes.items():
            box.delete(0, "end")
            box.insert(0, printers[current[0]].get(key, ""))
        model = printers[current[0]]["model"]
        change.config(text=f"Printer: {model}  (change)" if model else "Pick a printer")
        show_tabs()

    def switch(i):
        store()
        current[0] = i
        persist()
        load()

    def stop_if_running():
        if stop:
            toggle()    # the connection only knows the printers it started with

    def choose(name):
        printers[current[0]]["model"] = name
        store()
        persist()
        load()
        picker.pack_forget()
        page.pack()

    def show_picker(event=None):
        stop_if_running()
        store()
        page.pack_forget()
        picker.pack()

    def add_printer(event=None):
        stop_if_running()
        store()
        printers.append({"model": None, "ip": "", "code": "", "serial": "", "link": ""})
        current[0] = len(printers) - 1
        load()
        show_picker()

    def remove_printer(event=None):
        stop_if_running()
        del printers[current[0]]
        current[0] = min(current[0], len(printers) - 1)
        persist()
        load()

    manage = tk.Frame(page, bg=BG)
    manage.pack(pady=(8, 0))
    change = tk.Label(manage, bg=BG, fg=GREEN, cursor=HAND)
    change.bind("<Button-1>", show_picker)
    change.pack()
    adding = tk.Label(manage, text="+ Add another printer", bg=BG, fg=GREEN, cursor=HAND)
    adding.bind("<Button-1>", add_printer)
    adding.pack(pady=(4, 0))
    remove = tk.Label(manage, text="Remove this printer", bg=BG, fg=DIM, cursor=HAND)
    remove.bind("<Button-1>", remove_printer)
    tk.Label(picker, text="Which printer do you have?", bg=BG, fg=TEXT,
             font=("Helvetica", 16, "bold")).grid(row=0, column=0, columnspan=4, pady=(0, 10))
    for i, name in enumerate(MODELS):
        b = PrinterTile(picker, name, lambda n=name: choose(n))
        b.grid(row=1 + i // 4, column=i % 4, padx=3, pady=3)
    load()
    if printers[current[0]]["model"]:
        page.pack()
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
