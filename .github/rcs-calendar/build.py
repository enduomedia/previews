"""Reads the school's public calendar and writes ravenswood-christian/calendar.json.

Usage: python build.py [path-to-ics]
With no argument it downloads the public feed for calendar_id in rules.json.
Each event's own graphic (a Google Drive attachment shared "anyone with the link",
or an image link in the description) is downloaded, resized and saved in
ravenswood-christian/img/cal/. The first other link in the description becomes the
event's button.
"""
import datetime as dt
import hashlib
import html
import io
import json
import pathlib
import re
import sys
import urllib.parse
import urllib.request
from zoneinfo import ZoneInfo

import icalendar
import recurring_ical_events
from PIL import Image

HERE = pathlib.Path(__file__).resolve().parent
SITE = HERE.parent.parent / "ravenswood-christian"
OUT = SITE / "calendar.json"
IMGDIR = SITE / "img" / "cal"
CT = ZoneInfo("America/Chicago")
RULES = json.loads((HERE / "rules.json").read_text())
UA = {"User-Agent": "Mozilla/5.0"}


def has_any(title, words):
    t = title.lower()
    return any(re.search(r"(?<![a-z0-9])" + re.escape(w.lower()) + r"(?![a-z0-9])", t) for w in words)


def clean_dashes(s):
    """Swap separator dashes for a colon (outside parentheses) or a comma (inside)."""
    s = re.sub(r"\s+", " ", str(s)).strip()
    out, depth = [], 0
    for p in re.split(r"(\s+[\u2013\u2014-]\s+|[\u2013\u2014]|\(|\))", s):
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
    return (f"{h}" if t.minute == 0 else f"{h}:{t.minute:02d}"), ("AM" if t.hour < 12 else "PM")


def time_range(a, b):
    ta, apa = fmt_time(a)
    if not b or b <= a or b.date() != a.date():
        return f"{ta} {apa}"
    tb, apb = fmt_time(b)
    return f"{ta} to {tb} {apb}" if apa == apb else f"{ta} {apa} to {tb} {apb}"


def short_day(d):
    return d.strftime("%a, %b ") + str(d.day)


def short_md(d):
    return d.strftime("%b ") + str(d.day)


def long_day(d):
    return d.strftime("%A, %B ") + str(d.day)


def merge_weekly(events):
    """Turns the same event repeating every week (same title, time, graphic and
    description) into one card, like "Sundays, Dec 6 to Dec 27"."""
    out, runs = [], {}
    for x in events:
        sd = dt.date.fromisoformat(x["start"][:10])
        if x["d"] != sd.isoformat():  # multi-day events stay as they are
            out.append(x)
            continue
        key = (x["t"], x["start"][10:], x.get("img"), x.get("desc"), x.get("link"))
        run = runs.get(key)
        if run and run["_last"] + dt.timedelta(days=7) == sd:
            run["_last"] = sd
            run["_n"] += 1
            continue
        x["_first"], x["_last"], x["_n"] = sd, sd, 1
        runs[key] = x
        out.append(x)
    for x in out:
        n, a, z = x.pop("_n", 1), x.pop("_first", None), x.pop("_last", None)
        if n > 1:
            day = a.strftime("%A") + "s"
            tr = x["lab"].split(" · ", 1)[1] if " · " in x["lab"] else ""
            x["lab"] = f"{day}, {short_md(a)} to {short_md(z)}" + (f" · {tr}" if tr else "")
            x["long"] = f"Every {a.strftime('%A')}, {a.strftime('%B ')}{a.day} through {z.strftime('%B ')}{z.day}" + (f", {tr}" if tr else "")
            x["d"] = z.isoformat()
    return out


IMG_EXT = re.compile(r"\.(?:jpe?g|png|webp|gif)(?:\?|$)", re.I)


def drive_id(url):
    m = re.search(r"drive\.google\.com/(?:file/d/|open\?id=|uc\?(?:[^ ]*&)?id=)([\w-]{20,})", url)
    return m.group(1) if m else None


def parse_description(raw):
    """Returns (plain text, image urls, other links) from a Google Calendar description."""
    s = str(raw or "")
    hrefs = re.findall(r'href="([^"]+)"', s)
    # A linked Google Drive file (usually the event's graphic) shows as its file
    # name or a label in Google Calendar. Drop that label so it doesn't become text.
    s = re.sub(r'<a\b[^>]*href="[^"]*drive\.google\.com[^"]*"[^>]*>.*?</a>', " ", s, flags=re.I | re.S)
    s = re.sub(r"<br\s*/?>|</p>|</li>", "\n", s, flags=re.I)
    s = re.sub(r"<[^>]+>", "", s)
    s = html.unescape(s)
    urls = []
    for u in hrefs + re.findall(r"https?://[^\s<>\"')]+", s):
        u = html.unescape(u)
        if u.startswith("https://www.google.com/url?"):
            q = urllib.parse.parse_qs(urllib.parse.urlparse(u).query).get("q")
            u = q[0] if q else u
        u = u.rstrip(".,;")
        if u not in urls:
            urls.append(u)
    text = re.sub(r"https?://\S+", "", s)
    text = "\n".join(l.strip() for l in text.splitlines() if l.strip())
    # Graphics come only from the event's paperclip attachment. Every link in the
    # description is a page link (the first one becomes the card's button).
    return text, [], urls


def fetch_image(url):
    did = drive_id(url)
    tries = [f"https://drive.google.com/thumbnail?id={did}&sz=w1600", f"https://drive.google.com/uc?export=download&id={did}"] if did else [url]
    for u in tries:
        try:
            body = urllib.request.urlopen(urllib.request.Request(u, headers=UA), timeout=60).read()
            im = Image.open(io.BytesIO(body))
            im.load()
            return im
        except Exception as ex:
            print("  image not readable:", u, ex)
    return None


def save_image(url, used):
    key = hashlib.sha1(url.encode()).hexdigest()[:12]
    name = f"{key}.jpg"
    path = IMGDIR / name
    if not path.exists():
        im = fetch_image(url)
        if im is None:
            return None
        im = im.convert("RGB")
        if im.width > 1000:
            im = im.resize((1000, round(im.height * 1000 / im.width)), Image.LANCZOS)
        IMGDIR.mkdir(parents=True, exist_ok=True)
        im.save(path, "JPEG", quality=70, optimize=True, progressive=True)
    used.add(name)
    return f"img/cal/{name}"


def button_for(link, text):
    l = link.lower()
    if "breezechms.com/form" in l or re.search(r"regist|sign.?up|rsvp|ticket", l + " " + text.lower()):
        return "Register"
    return "More Info"


def main():
    if len(sys.argv) > 1:
        data = pathlib.Path(sys.argv[1]).read_bytes()
    else:
        cid = str(RULES.get("calendar_id", "")).strip()
        if not cid:
            print("No Website Calendar ID yet. Nothing to do.")
            return
        url = f"https://calendar.google.com/calendar/ical/{urllib.parse.quote(cid)}/public/basic.ics"
        try:
            data = urllib.request.urlopen(urllib.request.Request(url, headers=UA), timeout=60).read()
        except Exception as ex:
            # Keep the last good calendar.json and try again next hour.
            print("Could not read the Website Calendar. It may not be public.", ex)
            return
    cal = icalendar.Calendar.from_ical(data)

    today = dt.datetime.now(CT).date()
    end = today + dt.timedelta(days=int(RULES.get("days_ahead", 120)))
    occ = recurring_ical_events.of(cal).between(today, end + dt.timedelta(days=1))

    events, hidden, used = [], [], set()
    for ev in occ:
        raw = str(ev.get("SUMMARY", "")).strip()
        if not raw:
            continue
        # An event set to Private in Google Calendar shows to the public only as "Busy".
        if str(ev.get("CLASS", "")).upper() in ("PRIVATE", "CONFIDENTIAL") or str(ev.get("STATUS", "")).upper() == "CANCELLED" or raw.lower() == "busy":
            hidden.append(raw)
            continue
        if has_any(raw, RULES["hide_if_title_has"]):
            hidden.append(raw)
            continue
        title = clean_dashes(raw)
        s = ev.decoded("DTSTART")
        e = ev.decoded("DTEND") if ev.get("DTEND") else None
        if not isinstance(s, dt.datetime):
            sd = s
            ed = max(sd, (e - dt.timedelta(days=1)) if e else s)
            lab = short_day(sd) if ed == sd else f"{short_md(sd)} to {short_md(ed)}"
            long = long_day(sd) if ed == sd else f"{long_day(sd)} through {long_day(ed)}"
            start_iso = sd.isoformat()
        else:
            s = (s if s.tzinfo else s.replace(tzinfo=CT)).astimezone(CT)
            if e is not None:
                e = (e if e.tzinfo else e.replace(tzinfo=CT)).astimezone(CT)
            sd = s.date()
            ed = e.date() if e and e.date() > sd and (e - s) > dt.timedelta(hours=20) else sd
            tr = time_range(s, e)
            lab = f"{short_day(sd)} · {tr}" if ed == sd else f"{short_md(sd)} to {short_md(ed)}"
            long = f"{long_day(sd)}, {tr}" if ed == sd else f"{long_day(sd)} through {long_day(ed)}"
            start_iso = s.isoformat()
        if ed < today:
            continue
        # When the event leaves the website. A one-day event with a start time leaves 30 minutes
        # after it starts (nobody is heading out the door by then). Everything else stays through
        # its last day. all_day_start_times gives a start time to all-day events by title.
        mins = int(RULES.get("drop_after_start_minutes", 30))
        until = dt.datetime.combine(ed, dt.time(23, 59, 59), CT)
        if isinstance(s, dt.datetime) and ed == sd:
            until = s + dt.timedelta(minutes=mins)
        elif not isinstance(s, dt.datetime):
            for r in RULES.get("all_day_start_times", []):
                if has_any(raw, r["has"]):
                    hh, mm = [int(x) for x in r["time"].split(":")]
                    until = dt.datetime.combine(ed, dt.time(hh, mm), CT) + dt.timedelta(minutes=mins)
                    break

        cat = RULES["default_category"]
        for c in RULES["categories"]:
            if has_any(raw, c["has"]):
                cat = c
                break

        text, imgs, links = parse_description(ev.get("DESCRIPTION", ""))
        attach = ev.get("ATTACH")
        attach = attach if isinstance(attach, list) else ([attach] if attach else [])
        att_imgs = []
        for a in attach:
            fmt = str(getattr(a, "params", {}).get("FMTTYPE", ""))
            u = str(a)
            if fmt.startswith("image/") or IMG_EXT.search(u) or (drive_id(u) and not fmt):
                att_imgs.append(u)
        img = None
        for u in att_imgs + imgs:
            img = save_image(u, used)
            if img:
                break

        # Google Calendar can repeat an attached graphic as a link in the description.
        # That is the graphic, not a page, so it never becomes the card's button.
        att_ids = {drive_id(u) for u in att_imgs if drive_id(u)}
        links = [u for u in links if not (drive_id(u) and drive_id(u) in att_ids)]
        # If someone pasted a Drive link to the graphic instead of attaching it,
        # use it as the graphic. A Drive link that isn't an image (a PDF, a form) stays a link.
        if not img:
            for u in [x for x in links if drive_id(x)]:
                got = save_image(u, used)
                if got:
                    img = got
                    links = [x for x in links if x != u]
                    break
        loc = clean_dashes(str(ev.get("LOCATION", "")).strip())
        blurb = clean_dashes(text.split("\n")[0])[:220] if text else ""
        same = lambda a: re.sub(r"[^a-z0-9]", "", a.lower()) == re.sub(r"[^a-z0-9]", "", title.lower())
        if same(blurb):
            blurb = ""
        full = "\n".join(clean_dashes(l) for l in text.split("\n")) if text else ""
        if same(full):
            full = ""
        item = {
            "t": title,
            "start": start_iso,
            "d": ed.isoformat(),
            "until": until.isoformat(),
            "lab": lab,
            "long": long,
            "cat": cat["cat"],
            "who": cat["label"],
            "about": blurb,
            "desc": full[:1500],
            "loc": loc,
            "img": img,
            "alt": f"{title} graphic" if img else None,
        }
        if links:
            item["link"] = links[0]
            item["btn"] = button_for(links[0], text)
        else:
            for rule in RULES.get("auto_links", []):
                if has_any(title, rule["has"]):
                    item["link"] = rule["link"]
                    item["btn"] = rule.get("btn", "More Info")
                    break
        events.append(item)

    events.sort(key=lambda x: x["start"])
    events = merge_weekly(events)
    events = events[: int(RULES.get("max_events", 60))]
    OUT.write_text(json.dumps({"events": events}, ensure_ascii=False, indent=1) + "\n")
    # Remove graphics no longer used by any upcoming event.
    if IMGDIR.exists():
        for f in IMGDIR.glob("*.jpg"):
            if f.name not in used:
                f.unlink()
    print(f"{len(events)} events written, {len(hidden)} skipped")
    for h in sorted(set(hidden)):
        print("  skipped:", h)
    for x in events:
        print("  shown:", x["lab"], "|", x["t"], "|", x["img"] or "title tile", "|", x.get("btn", "no button"))


if __name__ == "__main__":
    main()
