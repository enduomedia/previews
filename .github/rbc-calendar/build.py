"""Reads the public church calendar feed and writes ravenswood-church/calendar.json.

Usage: python build.py [path-or-url-to-ics]
With no argument it downloads calendar_ical from rules.json.
"""
import datetime as dt
import json
import pathlib
import re
import sys
import urllib.request
from zoneinfo import ZoneInfo

import icalendar
import recurring_ical_events

HERE = pathlib.Path(__file__).resolve().parent
ROOT = HERE.parent.parent
OUT = ROOT / "ravenswood-church" / "calendar.json"
CT = ZoneInfo("America/Chicago")
RULES = json.loads((HERE / "rules.json").read_text())


def has_any(title, words):
    t = title.lower()
    return any(re.search(r"(?<![a-z0-9])" + re.escape(w.lower()) + r"(?![a-z0-9])", t) for w in words)


def clean_title(s):
    s = re.sub(r"\s+", " ", str(s)).strip()
    out, depth = [], 0
    i = 0
    # Swap dashes used as separators for a colon (outside parentheses) or a comma (inside).
    parts = re.split(r"(\s+[\u2013\u2014-]\s+|[\u2013\u2014]|\(|\))", s)
    for p in parts:
        if p == "(":
            depth += 1
            out.append(p)
        elif p == ")":
            depth = max(0, depth - 1)
            out.append(p)
        elif p and re.fullmatch(r"\s+[\u2013\u2014-]\s+|[\u2013\u2014]", p):
            out.append(", " if depth else ": ")
        else:
            out.append(p)
    return "".join(out).strip()


def fmt_time(t):
    h = t.hour % 12 or 12
    ap = "AM" if t.hour < 12 else "PM"
    return (f"{h}" if t.minute == 0 else f"{h}:{t.minute:02d}"), ap


def time_range(a, b):
    ta, apa = fmt_time(a)
    if not b or b <= a:
        return f"{ta} {apa}"
    tb, apb = fmt_time(b)
    if b.date() != a.date():
        return f"{ta} {apa}"
    return f"{ta} to {tb} {apb}" if apa == apb else f"{ta} {apa} to {tb} {apb}"


def short_day(d):
    return d.strftime("%a, %b ") + str(d.day)


def short_md(d):
    return d.strftime("%b ") + str(d.day)


def long_day(d):
    return d.strftime("%A, %B ") + str(d.day)


def main():
    src = sys.argv[1] if len(sys.argv) > 1 else RULES["calendar_ical"]
    if re.match(r"https?://", src):
        cid = "ravenswoodbaptist%40gmail.com"
        tries = [src,
                 "https://calendar.google.com/calendar/ical/ravenswoodbaptist@gmail.com/public/basic.ics",
                 f"https://calendar.google.com/calendar/ical/{cid}/public/full.ics",
                 f"https://www.google.com/calendar/ical/{cid}/public/basic.ics",
                 f"https://calendar.google.com/calendar/embed?src={cid}&ctz=America%2FChicago"]
        data = None
        for u in tries:
            try:
                req = urllib.request.Request(u, headers={"User-Agent": "Mozilla/5.0"})
                body = urllib.request.urlopen(req, timeout=60).read()
                print("OK", len(body), u)
                if data is None and b"BEGIN:VCALENDAR" in body:
                    data = body
            except Exception as ex:
                print("FAIL", u, ex)
        if data is None:
            # Keep the last good calendar.json and try again next hour.
            print("Could not read the calendar feed. The calendar may not be public yet.")
            return
    else:
        data = pathlib.Path(src).read_bytes()
    cal = icalendar.Calendar.from_ical(data)

    today = dt.datetime.now(CT).date()
    end = today + dt.timedelta(days=int(RULES.get("days_ahead", 120)))
    occ = recurring_ical_events.of(cal).between(today, end + dt.timedelta(days=1))

    events, hidden = [], []
    for ev in occ:
        raw = str(ev.get("SUMMARY", "")).strip()
        if not raw:
            continue
        if str(ev.get("CLASS", "")).upper() in ("PRIVATE", "CONFIDENTIAL") or str(ev.get("STATUS", "")).upper() == "CANCELLED":
            hidden.append(raw)
            continue
        if has_any(raw, RULES["hide_if_title_has"]):
            hidden.append(raw)
            continue
        title = clean_title(raw)
        s = ev.decoded("DTSTART")
        e = ev.decoded("DTEND") if ev.get("DTEND") else None
        all_day = not isinstance(s, dt.datetime)
        if all_day:
            sd = s
            ed = (e - dt.timedelta(days=1)) if e else s
            if ed < sd:
                ed = sd
            lab = short_day(sd) if ed == sd else f"{short_md(sd)} to {short_md(ed)}"
            long = long_day(sd) if ed == sd else f"{long_day(sd)} through {long_day(ed)}"
            start_iso = sd.isoformat()
        else:
            if s.tzinfo is None:
                s = s.replace(tzinfo=CT)
            s = s.astimezone(CT)
            if e is not None:
                e = e.replace(tzinfo=CT) if e.tzinfo is None else e
                e = e.astimezone(CT)
            sd = s.date()
            ed = e.date() if e and e.date() > sd and (e - s) > dt.timedelta(hours=20) else sd
            tr = time_range(s, e)
            lab = f"{short_day(sd)} · {tr}" if ed == sd else f"{short_md(sd)} to {short_md(ed)}"
            long = f"{long_day(sd)}, {tr}" if ed == sd else f"{long_day(sd)} through {long_day(ed)}"
            start_iso = s.isoformat()
        if ed < today:
            continue

        cat = RULES["default_category"]
        for c in RULES["categories"]:
            if has_any(raw, c["has"]):
                cat = c
                break
        img = alt = None
        for r in RULES["image_rules"]:
            if has_any(raw, r["has"]):
                img, alt = r["img"], r["alt"]
                break
        # A direct image link in the event's description wins.
        desc = str(ev.get("DESCRIPTION", ""))
        m = re.search(r"https://\S+?\.(?:jpe?g|png|webp)(?:\?\S*)?(?=[\s\"'<]|$)", desc, re.I)
        if m:
            img, alt = m.group(0), f"{title} graphic"

        events.append({
            "t": title,
            "start": start_iso,
            "d": ed.isoformat(),
            "lab": lab,
            "long": long,
            "cat": cat["cat"],
            "who": cat["label"],
            "img": img,
            "alt": alt,
        })

    events.sort(key=lambda x: (x["start"][:10], x["start"]))
    events = events[: int(RULES.get("max_events", 60))]
    OUT.write_text(json.dumps({"events": events}, ensure_ascii=False, indent=1) + "\n")
    print(f"{len(events)} events written, {len(hidden)} skipped")
    for h in sorted(set(hidden)):
        print("  skipped:", h)
    for x in events:
        print("  shown:", x["lab"], "|", x["t"], "|", x["cat"], "|", x["img"] or "tile")


if __name__ == "__main__":
    main()
