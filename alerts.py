"""Stage-change alerts for the daily refresh.

Compares today's reading with the last one saved in alerts_state.json and reports:
  * the stage changed,
  * a core asset came within CLOSE_PCT of flipping its trend (which would start a new stage
    or a mixed signal),
  * the economic score moved to the other side of the cycle.

Uses the page's recommended reading: 12-month average with the 2% confirmation band.
On a Mac the alerts are shown as notifications. If the NTFY_TOPIC environment variable is set
(on GitHub it comes from a repository secret), they are also pushed to phones subscribed to that
ntfy.sh channel. Tapping a phone alert opens SITE_URL when it is set. Elsewhere they are printed.
"""
import json
import os
import subprocess
import sys
import urllib.request
from pathlib import Path

KEY = "12:band"          # reading the alerts follow (matches the page default)
BAND = 2.0               # % band of the "band" rule
CLOSE_PCT = 1.0          # warn when a flip is this close
ASSETS = ("bonds", "stocks", "commodities")
STAGES = [(1, -1, -1), (1, 1, -1), (1, 1, 1), (-1, 1, 1), (-1, -1, 1), (-1, -1, -1)]

TEXT = {
    "en": {
        "title": "Six-Stage",
        "names": ["Early contraction", "Trough", "Early recovery", "Expansion", "Late expansion", "Early downturn"],
        "assets": {"bonds": "Bonds", "stocks": "Stocks", "commodities": "Commodities"},
        "stage": lambda a, b, name: f"Stage changed: {a} → {b} ({name})",
        "mixed": "Signals are now mixed (no single stage)",
        "close": lambda asset, d, target: f"{asset} are {d:.2f}% from flipping, which would start {target}",
        "target_stage": lambda s: f"stage {s}",
        "target_mixed": "a mixed signal",
        "econ": lambda side: f"Economic score moved to the {side} side",
        "sides": {"exp": "expansion", "con": "contraction"},
        "curve_inv": lambda v: f"Yield curve inverted: 10-year minus 2-year is {v:+.2f}% (zero or below)",
        "curve_up": lambda v: f"Yield curve is positive again: 10-year minus 2-year is {v:+.2f}%",
        "test": "Alarm test: this is how a stage change or yield-curve inversion will sound.",
    },
    "fa": {
        "title": "شش‌مرحله",
        "names": ["ابتدای رکود", "کف رکود", "آغاز بهبود", "رونق", "اواخر رونق", "آغاز افت"],
        "assets": {"bonds": "اوراق قرضه", "stocks": "سهام", "commodities": "کالاها"},
        "stage": lambda a, b, name: f"مرحله عوض شد: {a} ← {b} ({name})",
        "mixed": "سیگنال‌ها مختلط شدند (هیچ مرحله مشخصی نیست)",
        "close": lambda asset, d, target: f"{asset} {d:.2f}٪ تا تغییر روند فاصله دارد؛ یعنی شروع {target}",
        "target_stage": lambda s: f"مرحله {s}",
        "target_mixed": "سیگنال مختلط",
        "econ": lambda side: f"امتیاز اقتصادی به سمت {side} رفت",
        "sides": {"exp": "رونق", "con": "رکود"},
        "curve_inv": lambda v: f"منحنی بازده معکوس شد: ۱۰ساله منهای ۲ساله ⁦{v:+.2f}%⁩ (صفر یا کمتر)",
        "curve_up": lambda v: f"منحنی بازده دوباره مثبت شد: ۱۰ساله منهای ۲ساله ⁦{v:+.2f}%⁩",
        "test": "آزمایش آلارم: تغییر مرحله یا معکوس شدن منحنی بازده این‌طور خبر داده می‌شود.",
    },
}


def stage_of(dirs):
    for i, s in enumerate(STAGES):
        if s == tuple(dirs):
            return i + 1
    return None


def flip_distance(asset):
    """% move before the asset's trend flips under the 2% band rule."""
    gap = asset["gap"]
    return max(0.0, gap + BAND) if asset["dir"] > 0 else max(0.0, BAND - gap)


def econ_side(macro):
    if not macro:
        return None
    s = macro.get("score", 0)
    return "exp" if s >= 2 else "con" if s <= -2 else None


def curve_value(macro):
    """Latest 10-year minus 2-year Treasury spread (FRED T10Y2Y), or None."""
    try:
        return float(macro["indicators"]["curve"]["value"])
    except (TypeError, KeyError, ValueError):
        return None


def check(data, state_path, lang="en"):
    """Return a list of (message, is_alarm) pairs and save the new state.

    Alarms (loud, repeat on the phone): a stage change, the yield curve reaching zero or below.
    Everything else is a normal notification."""
    t = TEXT[lang]
    reading = data["periods"].get(KEY)
    if not reading:
        return []
    a = reading["assets"]
    dirs = [a[k]["dir"] for k in ASSETS]
    stage = reading["stage"]
    close = {}
    for i, k in enumerate(ASSETS):
        d = flip_distance(a[k])
        if d < CLOSE_PCT:
            flipped = list(dirs)
            flipped[i] = -flipped[i]
            close[k] = (round(d, 2), stage_of(flipped))
    side = econ_side(data.get("macro"))
    curve = curve_value(data.get("macro"))
    inverted = None if curve is None else curve <= 0

    prev = json.loads(state_path.read_text()) if state_path.exists() else None
    state = {"stage": stage, "close": sorted(close), "econ": side, "inverted": inverted, "asOf": data.get("asOf")}
    if inverted is None and prev:     # no fresh curve reading: keep the last known one
        state["inverted"] = prev.get("inverted")
    state_path.write_text(json.dumps(state))
    if prev is None:
        return []                     # first run: remember today, don't alert

    msgs = []
    if stage != prev.get("stage"):
        if stage:
            msgs.append((t["stage"](prev.get("stage") or "–", stage, t["names"][stage - 1]), True))
        else:
            msgs.append((t["mixed"], True))
    for k, (d, target) in close.items():
        if k not in prev.get("close", []):
            tgt = t["target_stage"](target) if target else t["target_mixed"]
            msgs.append((t["close"](t["assets"][k], d, tgt), False))
    if side and prev.get("econ") and side != prev["econ"]:
        msgs.append((t["econ"](t["sides"][side]), False))
    was = prev.get("inverted")
    if inverted is True and was is False:
        msgs.append((t["curve_inv"](curve), True))
    elif inverted is False and was is True:
        msgs.append((t["curve_up"](curve), False))
    return msgs


def push_phone(msgs, title, topic, click=None, alarm=False):
    """Send the alerts to an ntfy.sh channel (one notification with every line).

    Alarms go out at ntfy's top priority (5, "urgent"); the rest at the normal level (3)."""
    tags = ["rotating_light"] if alarm else ["chart_with_upwards_trend"]
    body = {"topic": topic, "title": title, "message": "\n".join(msgs), "tags": tags, "priority": 5 if alarm else 3}
    if click:
        body["click"] = click
    req = urllib.request.Request("https://ntfy.sh/", data=json.dumps(body).encode("utf-8"),
                                 headers={"Content-Type": "application/json"}, method="POST")
    for attempt in range(3):
        try:
            with urllib.request.urlopen(req, timeout=20) as resp:
                return resp.status == 200
        except Exception as exc:
            if attempt == 2:
                print(f"Phone alert failed: {exc}", file=sys.stderr)
    return False


def notify(msgs, lang="en"):
    """Show each message as a macOS notification, push it to phones if configured, print it.

    msgs holds (text, is_alarm) pairs; a plain string counts as a normal notification."""
    title = TEXT[lang]["title"]
    items = [(m, False) if isinstance(m, str) else (m[0], bool(m[1])) for m in msgs]
    for m, alarm in items:
        print(f"{'ALARM' if alarm else 'ALERT'}: {m}")
        if sys.platform == "darwin":
            sound = "Sosumi" if alarm else "Glass"
            script = f'display notification {json.dumps(m)} with title {json.dumps(title)} sound name "{sound}"'
            subprocess.run(["osascript", "-e", script], check=False)
    topic = os.environ.get("NTFY_TOPIC", "").strip()
    if not topic:
        return
    click = os.environ.get("SITE_URL") or None
    for alarm in (True, False):       # alarms and quiet alerts go as separate phone notifications
        group = [m for m, a in items if a == alarm]
        if group:
            ok = push_phone(group, title, topic, click, alarm)
            kind = "alarm" if alarm else "alert"
            print(f"Phone {kind} sent" if ok else f"Phone {kind} not sent")


if __name__ == "__main__":
    # python3 alerts.py --test [fa|en]  → send a test alarm (Mac, and phone if NTFY_TOPIC is set)
    lang = sys.argv[2] if len(sys.argv) > 2 else "en"
    notify([(TEXT[lang]["test"], True)], lang)
