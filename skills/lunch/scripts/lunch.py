#!/usr/bin/env python3
"""Malmö lunch: today's menus from menydags.se + mylunch.se, fixed-menu places, per-user visit counts. Stdlib only.

  lunch.py list [--area NAME] [--sort distance]
                                today's list as ready-to-print text, fetched live (--json: raw rows)
  lunch.py show NAME            full dishes (with descriptions) and menu link of one place
  lunch.py go NAME              record a visit to NAME
  lunch.py undo NAME            remove one recorded visit to NAME
  lunch.py lang [eng|swe]       show or set the list language (default eng)
  lunch.py location             show the office location distances are measured from
  lunch.py location set TEXT    set it from an address, or "LAT,LON"
  lunch.py geocode              look up coordinates for places not yet in the cache (1 request/s)
"""
import datetime
import gzip
import html
import html.parser
import http.client
import json
import math
import os
import re
import sys
import time
import urllib.error
import urllib.parse
import urllib.request

BASE = "https://www.menydags.se/lunch/malmo"
MAX_PAGES = 6
MYLUNCH_BASE = "https://www.mylunch.se"
MYLUNCH = [("/vastr-hamnen/", "Hamnen"), ("/malmo/", "Malmö")]  # (page, area label)
LABELS = {"idag", "green", "local", "world wide", "asia", "dagens", "vegetariskt", "vegan", "veg"}  # mylunch headings
# mylunch rows that describe a dish rather than name one: 'Serveras med ...', English translations, tag lists
NOT_DISH = re.compile(r"^(?:serveras|serverad|severas|served)\b|\b(?:with|and|stew|served)\b|^vi erbjuder|^\S+(?: - \S+)+$", re.I)
TOO_FAR = {"Hyllie", "Limhamn", "Möllevången"}  # areas too far from the office
TOP_N = 5  # this many most-visited places are listed first
CONFIG = os.path.join(os.environ.get("XDG_CONFIG_HOME", os.path.expanduser("~/.config")), "malmo-lunch")
PREFS = os.path.join(CONFIG, "prefs.json")
LOCATION = os.path.join(CONFIG, "location.json")  # office the distances are measured from
GEO = os.path.join(CONFIG, "geo.json")  # per-user geocode cache {normalized name: [lat, lon] | null}, adds to the shipped GEO_SEED
GEO_SEED = os.path.join(os.path.dirname(__file__), "..", "geo.json")  # same format, ships with the skill: places are fixed, so everyone shares it
OFFICE = {"name": "Neo4j Malmö (Anckargripsgatan 3)", "lat": 55.6113, "lon": 12.9944}  # default until `location set`
NOMINATIM = "https://nominatim.openstreetmap.org/search"
MALMO_BOX = "12.85,55.65,13.15,55.50"  # left,top,right,bottom: bounds geocoding so a name can't match another city

LANGS = ("eng", "swe")
TEXT = {
    "eng": {"today": "Today is {day} {date}, {n} places.", "fav": "★ Most visited", "fixed": "fixed menu",
            "ask": "Which number (or name) are you going to?",
            "none": "No lunch places found today (weekend or holiday?).",
            "days": ["Mon", "Tue", "Wed", "Thu", "Fri", "Sat", "Sun"]},
    "swe": {"today": "Idag är det {day} {date}, {n} ställen.", "fav": "★ Mest besökta", "fixed": "fast meny",
            "ask": "Vilket nummer (eller namn) går du till?",
            "none": "Inga lunchställen hittades idag (helg eller helgdag?).",
            "days": ["mån", "tis", "ons", "tor", "fre", "lör", "sön"]},
}

CARD = re.compile(r'<a [^>]*href="/restaurang/([^"]+)"[^>]*><h3[^>]*>(.*?)</h3>')
AREA = re.compile(r'<p[^>]*><span[^>]*>(?:\s|<!-- -->)*([^<]+)</span></p>')
DISH = re.compile(r'<li[^>]*>.*?<p[^>]*>(.*?)</p>(?:<p[^>]*>(.*?)</p>)?.*?<span[^>]*>([\d/]+)(?:<!-- -->)?:-</span>', re.S)
SUMMARY = re.compile(r'Lunch idag:</span>\s*(?:<!-- -->)?(.*?)(?:<!-- -->)?\s*m\.fl\.|Lunch idag:</span>\s*(?:<!-- -->)?([^<]*)')


def get(url):
    # pages are ~1MB chunked; gzip shrinks them and a retry covers dropped streams
    req = urllib.request.Request(url, headers={"User-Agent": "malmo-lunch/0.1", "Accept-Encoding": "gzip"})
    for attempt in range(3):
        try:
            with urllib.request.urlopen(req, timeout=20) as r:
                body = r.read()
                return (gzip.decompress(body) if r.headers.get("Content-Encoding") == "gzip" else body).decode("utf-8")
        except http.client.IncompleteRead:
            if attempt == 2:
                raise


def clean(s):
    return html.unescape(re.sub(r"<[^>]+>|<!-- -->", "", s or "")).strip()


def parse(page):
    page = re.sub(r"<script.*?</script>|<svg.*?</svg>", "", page, flags=re.S)
    cards = list(CARD.finditer(page))
    for i, m in enumerate(cards):
        end = cards[i + 1].start() if i + 1 < len(cards) else len(page)
        seg = page[m.end():end]
        area = AREA.search(seg)
        # "Gäller hela vecka" dishes are standing items, not today's lunch
        today = seg.split("Gäller hela vecka")[0]
        dishes = [{"name": clean(n), "desc": clean(d), "price": p}
                  for n, d, p in DISH.findall(today)] if "Dagens lunch</h3>" in today else []
        s = SUMMARY.search(seg)
        yield {
            "slug": m.group(1),
            "url": "https://www.menydags.se/restaurang/" + m.group(1),
            "name": clean(m.group(2)),
            "area": clean(area.group(1)) if area else "",
            "dishes": dishes,
            "summary": clean(s.group(1) or s.group(2)) if s else "",
        }


def norm(name):
    """Match key across sources: 'Brasserie Sture 1912' == 'Sture', 'Varv Malmö' == 'Varv'."""
    name = re.sub(r"\b(kvartersrestaurang|restaurang|restaurant|brasserie|hotel|malmö|1912)\b", "", html.unescape(name).lower())
    return re.sub(r"[^a-z0-9åäö]", "", name)


def tidy(dish):
    """Strip source noise from a dish row: 'Onsdag: ' prefix, allergen codes, trailing à-la-carte price."""
    dish = re.sub(r"^[A-ZÅÄÖ][\wåäö ]{0,20}:\s+", "", dish)  # 'Onsdag: ', 'Husman: ' category prefixes
    dish = re.sub(r"\s*\([A-ZÅÄÖ](?:,\s*[A-ZÅÄÖ])*\)", "", dish)
    return dish.strip()


def short(dish, cap=45):
    """Dish name without the ingredient list: 'Kyckling med potatispuré, ärtor' -> 'Kyckling'."""
    dish = re.split(r"\s+(?:med|serveras|serverad|serverade|samt)\s+", dish, flags=re.I)[0].strip(" -–")  # 'Daal makahni - med linser' -> 'Daal makahni'
    head, _, _ = dish.partition(",")
    if " " in head.strip():  # 'Bakad lax, sås, potatis' -> 'Bakad lax'; one-word heads are list items, keep the line
        dish = head.strip()
    return dish if len(dish) <= cap else dish[:cap - 1].rstrip() + "…"


def summarize(dishes, limit=6):
    names = []
    for d in dishes:
        n = short(d["name"])
        if n and n not in names:
            names.append(n)
    return " · ".join(names[:limit])


def parse_mylunch(page, area):
    """Today's dishes per restaurant card. Rows: [weekday heading, dishes..., '* * * * *', extras]."""
    days = ["Måndag", "Tisdag", "Onsdag", "Torsdag", "Fredag", "Lördag", "Söndag"]
    today = days[datetime.date.today().weekday()]
    for card in page.split('<div class="mi" ')[1:]:
        name = re.search(r'<h2 title="Öppna sidan[^"]*">(.*?)</h2>', card)
        rows = [(clean(t), clean(p)) for t, p in
                re.findall(r'<p class="mim-txt0?">(.*?)</p><p class="mim-prc">(.*?)</p>', card, re.S)]
        start = next((i for i, (t, _) in enumerate(rows) if t.startswith(today)), None)
        dishes = []
        for t, p in rows[start + 1:] if start is not None else []:
            if t.startswith("*") or t.startswith(tuple(days)):
                break
            t = tidy(t)
            # drop section labels ("Idag", "Green") and à-la-carte rows ("Beef tartare 190")
            if (t.lower() in LABELS or re.search(r"\s\d{3}$", t) or NOT_DISH.search(t)
                    or any(d["name"] == t for d in dishes)):
                continue
            dishes.append({"name": t, "desc": "", "price": p.removesuffix("Kr")})
        if name and dishes:
            n = clean(name.group(1))
            yield {"slug": "mylunch-" + norm(n), "name": n, "area": area, "dishes": dishes,
                   "summary": summarize(dishes)}


DAYS = ["Måndag", "Tisdag", "Onsdag", "Torsdag", "Fredag", "Lördag", "Söndag"]


def clemens(page):
    """Veckans Lunchmeny: today's weekday block."""
    today = DAYS[datetime.date.today().weekday()]
    return [d for d in (clean(x) for day, x in re.findall(r'<div class="acme[^"]*">(\w+)</div><div class="italic">(.*?)</div>', page)
                        if day == today) if d != "-"]  # the page writes "-" for a day without lunch


def holygreens(page):
    """First 5 dishes on the menu page (chain-wide menu, not Saluhall-specific)."""
    names = [clean(n).capitalize() for n in re.findall(r'<div class="content-wrap"><h3>(.*?)</h3>', page)]
    return [n for n in names if not n.endswith(" vegansk")][:5]  # vegan variants would use up the slots


def p2(page):
    """Veckans meny: the dishes (Green/Local/World Wide) under today's weekday heading."""
    m = re.search(r"<h3[^>]*>%s</h3>(.*?)(?:<h3|$)" % DAYS[datetime.date.today().weekday()], page, re.S)
    return [clean(d) for d in re.findall(r'<div class="lunch_desc">(.*?)</div>', m.group(1))] if m else []


def nordrest(page):
    """Lunch buffet: the dishes in the first (current week) block under today's weekday heading."""
    today = DAYS[datetime.date.today().weekday()]
    for day in re.findall(r'<section class="castit-day[^"]*">(.*?)</section>', page, re.S):
        if 'data-sv="%s"' % today in day[:400]:
            return [clean(d) for d in re.findall(r'class="castit-dish__title" data-sv="([^"]*)"', day)]
    return []


def kalhuvet(page):
    """Today's two dishes under the weekday <h4>, only while the page's "V.NN" label is the current ISO week (the menu is replaced weekly)."""
    today = datetime.date.today()
    week = re.search(r"V\.\s*(\d+)", clean(page))
    if not week or int(week.group(1)) != today.isocalendar()[1]:
        return []
    m = re.search(r"<h4[^>]*>\s*%s\s*</h4>(.*?)(?:<h4|$)" % DAYS[today.weekday()], page, re.S | re.I)
    return [clean(d).lstrip("- ") for d in re.findall(r"<p[^>]*>(.*?)</p>", m.group(1))] if m else []


def twoforks(page):
    """Lunch bowls (No. 1-3, the same all week, changed seasonally): Mon-Fri only, Saturday has no bowls."""
    if datetime.date.today().weekday() > 4:
        return []
    return [clean(d) for d in re.findall(r"<h2[^>]*>No\. \d+</h2><p[^>]*>(.*?)</p>", page)]


def lines(page):
    """Visible text of a page, one entry per tag-delimited text node, whitespace collapsed."""
    page = re.sub(r"<(script|style|svg)\b.*?</\1>|<head\b.*?</head>", "", page, flags=re.S)
    return [t for t in (re.sub(r"\s+", " ", html.unescape(x)).strip() for x in re.split(r"<[^>]+>", page)) if t]


def week_is_current(text, label):
    """True if `label` followed by a week number ('v 48', 'Vecka 48') names this ISO week."""
    m = re.search(r"%s\s*(\d+)" % label, text)
    return bool(m) and int(m.group(1)) == datetime.date.today().isocalendar()[1]


def slagthuset(page):
    """Weekly page: today's meat dish, plus the fish and vegetarian dish whose day range ('måndag-onsdag') covers today. Weekdays only."""
    today, ls = datetime.date.today().weekday(), lines(page)
    if today > 4 or not week_is_current(" ".join(ls), r"\bv"):
        return []
    low = [l.lower() for l in ls]
    out = []
    if DAYS[today] in ls:
        out.append("Kött: " + ls[ls.index(DAYS[today]) + 1])
    for i, l in enumerate(low):
        m = re.fullmatch(r"(fisk|vegetariskt) (\w+)-(\w+)", l)
        names = [d.lower() for d in DAYS]
        if m and m.group(2) in names and m.group(3) in names and names.index(m.group(2)) <= today <= names.index(m.group(3)):
            out.append(ls[i].split()[0] + ": " + ls[i + 1])
    return out




def ubatshallen(page):
    """Veckans Meny: Det gröna / Husman / Internationell under today's weekday heading, only while the page's 'Vecka NN' is this week."""
    today, ls = datetime.date.today().weekday(), lines(page)
    if today > 4 or not week_is_current(" ".join(ls), "Vecka") or DAYS[today] not in ls:
        return []
    block = ls[ls.index(DAYS[today]) + 1:][:6]
    return ["%s %s" % (block[i], block[i + 1]) for i in (0, 2, 4)] if all(block[i].endswith(":") for i in (0, 2, 4)) else []


BOXES = ("div", "section", "article", "aside", "header", "footer", "main", "nav", "a")  # tags an Elementor container can render as


class _Widgets(html.parser.HTMLParser):
    """Visible Elementor widgets as (widget type, text, tab panel) rows; panel is (data-tab-index, aria-labelledby) or None.

    Reads whole widgets by their data-widget_type, so the owner's choice of tags inside one (h2 or h3, p or span) doesn't
    matter. Tracks the nesting of container tags (BOXES), so everything inside a widget or container hidden on desktop is
    skipped and a tab panel ends where its own box closes.
    """

    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.divs, self.rows = [], []  # divs: (tag, hidden, panel, widget type or None) per open box
        self.text = None  # text of the open visible widget
        self.heads, self.head = [], None  # visible (h1-h6 text, panel) anywhere ('Vecka 47' is a bare h2 in a shortcode widget)
        self.seen = {}  # panel -> all its visible text

    def handle_starttag(self, tag, attrs):
        if self.text is not None and tag in ("br", "p", "div", "h1", "h2", "h3", "h4", "li"):
            self.text.append(" ")
        if re.fullmatch(r"h[1-6]", tag) and not (self.divs and self.divs[-1][1]):
            self.head = []
        if tag not in BOXES:
            return
        a = dict(attrs)
        hidden = "elementor-hidden-desktop" in (a.get("class") or "") or bool(self.divs and self.divs[-1][1])
        # data-tab-index is 1-5 for Monday to Friday on every version of the page; the ids were renamed in 2026
        panel = (a.get("data-tab-index"), a.get("aria-labelledby")) if a.get("role") == "tabpanel" else None
        widget = (a.get("data-widget_type") or "").split(".")[0]
        if widget in ("heading", "text-editor") and not hidden and self.text is None:
            self.text = []
        else:
            widget = None  # layout widgets (nested-tabs, shortcode, icon) hold other widgets or no menu text
        self.divs.append((tag, hidden, panel or (self.divs[-1][2] if self.divs else None), widget))

    def handle_endtag(self, tag):
        if re.fullmatch(r"h[1-6]", tag) and self.head is not None:
            self.heads.append((re.sub(r"\s+", " ", "".join(self.head)).strip(), self.divs[-1][2] if self.divs else None))
            self.head = None
        # close back to the nearest open box of this tag, like a browser; a stray end tag with no match is ignored
        opened = [i for i, d in enumerate(self.divs) if d[0] == tag] if tag in BOXES else []
        while opened and len(self.divs) > opened[-1]:
            _, _, panel, widget = self.divs.pop()
            if widget:
                text = re.sub(r"\s+", " ", "".join(self.text)).strip()
                if text:
                    self.rows.append((widget, text, panel))
                self.text = None

    def handle_data(self, data):
        if self.text is not None:
            self.text.append(data)
        if self.head is not None:
            self.head.append(data)
        if self.divs and not self.divs[-1][1]:
            self.seen[self.divs[-1][2]] = self.seen.get(self.divs[-1][2], "") + data


def miamarias(page):
    """Weekly menu tabs (Fisk, Kött, Vegetariskt, Torsdagens soppa): today's tab, only if the visible 'Vecka N' is this ISO week."""
    today = datetime.date.today()
    if today.weekday() > 4:
        return []
    v = _Widgets()
    try:
        v.feed(page)
    except Exception as e:  # older html.parser raises AssertionError on some malformed markup; one bad page must not break the list
        print(f"miamarias page not parsed: {e!r}", file=sys.stderr)
        return []
    week = next((m for text, _ in v.heads for m in [re.fullmatch(r"Vecka (\d+)", text)] if m), None)
    if not week or int(week.group(1)) != today.isocalendar().week:
        return []  # the owner leaves last week's menu up (or hides the week) through closures
    if any(re.search(r"st[äa]ng[dt]", h, re.I) for h, panel in v.heads if panel is None):
        return []  # a pre-placed closure banner outside the tabs ('Semesterstängt v. 28–32') is shown; since 2026 'Vecka N' may be printed by a shortcode
    index = str(today.weekday() + 1)
    tab = next((panel for _, _, panel in v.rows if panel and panel[0] == index), None)  # the first visible tab set only
    if not tab or re.search(r"st[äa]ng[dt]", v.seen.get(tab, ""), re.I):
        return []  # closed today: 'Stängt', 'Julstängt', 'restaurangen är stängd', in any visible tag
    dishes, head = {}, None
    for kind, text, panel in v.rows:  # each heading widget is followed by its dish text widget, then the price widget
        if panel != tab:
            continue
        if kind == "heading":
            head = text
        elif kind == "text-editor" and head and head not in dishes and not re.fullmatch(r"[\d\s]+:-", text):
            dishes[head] = re.sub(r"^\w+!\s*", "", text)  # 'Schnitzelfredag! Schnitzel Milanese ...' -> 'Schnitzel Milanese ...'
    return list(dishes.values())


def rotation(r):
    """Weekly menus that repeat in order: today's dishes from menu `first` in the week of `start`, the next menu each week after."""
    today = datetime.date.today()
    if today.weekday() > 4:
        return []
    weeks = (today - datetime.date.fromisoformat(r["start"])).days // 7
    return r["menus"][(r["first"] - 1 + weeks) % len(r["menus"])][DAYS[today.weekday()]]


MENUS = {"clemens": clemens, "holygreens": holygreens, "p2": p2, "nordrest": nordrest, "kalhuvet": kalhuvet, "twoforks": twoforks,
         "slagthuset": slagthuset, "miamarias": miamarias, "ubatshallen": ubatshallen}  # standing.json `menu.kind` -> parser


def standing():
    """Places outside the aggregators, from standing.json next to SKILL.md.

    Dishes come from a scraped `menu` page, a hand-kept `rotation` of weekly menus, else a hand-kept `dishes` list. `fixed` marks places
    with no daily lunch, so the skill can say the dishes are their regular menu.
    """
    with open(os.path.join(os.path.dirname(__file__), "..", "standing.json")) as f:
        entries = json.load(f)
    for s in entries:
        names = list(s.get("dishes", []))
        if "rotation" in s:
            names = rotation(s["rotation"]) or names
        if "menu" in s:
            try:
                names = MENUS[s["menu"]["kind"]](get(s["menu"]["url"])) or names
            except (urllib.error.URLError, http.client.HTTPException) as e:
                print(f"{s['name']} menu skipped: {e}", file=sys.stderr)
        dishes = [{"name": n, "desc": "", "price": ""} for n in names]
        note = s.get("note", {}).get(lang(), "")  # {"eng": ..., "swe": ...}: the script's own text, so it follows `lang`
        if s.get("url") and not dishes:  # link-only place (menu on Facebook): the link is the content
            note = f"{note} {s['url']}".strip()
        yield {"slug": "standing-" + norm(s["name"]), "name": s["name"], "area": s["area"], "dishes": dishes,
               "summary": summarize(dishes) or note, "standing": s.get("fixed", False), "url": s.get("url") or s.get("menu", {}).get("url", "")}


def read_json(path, default):
    try:
        with open(path) as f:
            return json.load(f)
    except FileNotFoundError:
        return default


def write_json(path, data):
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "w") as f:
        json.dump(data, f, indent=2, ensure_ascii=False)


def load_prefs():
    return read_json(PREFS, {"visits": {}})


def save_prefs(p):
    write_json(PREFS, p)


def lang():
    return load_prefs().get("lang", LANGS[0])


def set_lang(value):
    p = load_prefs()
    p["lang"] = value
    save_prefs(p)


def office():
    return read_json(LOCATION, OFFICE)


def geocode_text(text, bounded):
    """First Nominatim hit for `text` as [lat, lon], or None. `bounded` limits it to the Malmö box."""
    q = {"format": "jsonv2", "limit": 1, "countrycodes": "se", "q": text}
    if bounded:
        q.update(viewbox=MALMO_BOX, bounded=1)
    hits = json.loads(get(f"{NOMINATIM}?{urllib.parse.urlencode(q)}"))
    return [float(hits[0]["lat"]), float(hits[0]["lon"])] if hits else None


def set_location(text):
    """Store the office as `LAT,LON`, or geocode `text` as an address."""
    m = re.fullmatch(r"\s*(-?\d+(?:\.\d+)?)\s*,\s*(-?\d+(?:\.\d+)?)\s*", text)
    point = [float(m.group(1)), float(m.group(2))] if m else geocode_text(text, bounded=False)
    if not point:
        sys.exit(f"ERROR: no match for {text!r}")
    loc = {"name": text, "lat": point[0], "lon": point[1]}
    write_json(LOCATION, loc)
    return loc


def metres(a, b):
    """Straight-line distance between two [lat, lon] points (haversine)."""
    p1, p2 = math.radians(a[0]), math.radians(b[0])
    h = math.sin((p2 - p1) / 2) ** 2 + math.cos(p1) * math.cos(p2) * math.sin(math.radians(b[1] - a[1]) / 2) ** 2
    return 2 * 6371000 * math.asin(math.sqrt(h))


def geocode_missing(rows):
    """Look up places absent from the cache, 1 request/s (Nominatim's limit). A miss is cached as null."""
    cache = read_json(GEO, {})
    known = {**read_json(GEO_SEED, {}), **cache}
    todo = [r for r in rows if norm(r["name"]) not in known]
    for i, r in enumerate(todo):
        if i:
            time.sleep(1.1)
        try:
            cache[norm(r["name"])] = geocode_text(f"{r['name']}, Malmö", bounded=True)
        except (urllib.error.URLError, http.client.HTTPException, ValueError) as e:
            print(f"geocode {r['name']} skipped: {e}", file=sys.stderr)
            continue
        write_json(GEO, cache)
    known.update(cache)
    return len(todo), sum(1 for r in rows if known.get(norm(r["name"])))


def short_distance(m):
    return f"{round(m, -1):.0f} m" if m < 1000 else f"{m / 1000:.1f} km"


def places(area, by_distance=False):
    """Fetch every source live, merge, and return today's rows, most-visited first. Menus are never cached.

    `distance_m` is the straight-line distance from the office, from coordinates cached by `geocode`; None if unknown.
    """
    seen = {}
    for n in range(1, MAX_PAGES + 1):
        try:
            found = {r["slug"]: r for r in parse(get(f"{BASE}?sida={n}"))}
        except urllib.error.HTTPError as e:
            if e.code == 404:  # past the last page
                break
            raise
        if not set(found) - set(seen):
            break
        seen.update(found)
    by_name = {norm(r["name"]): r for r in seen.values()}
    for path, label in MYLUNCH:
        try:
            extra = list(parse_mylunch(get(MYLUNCH_BASE + path), label))
        except (urllib.error.URLError, http.client.HTTPException) as e:
            print(f"mylunch {path} skipped: {e}", file=sys.stderr)
            continue
        for r in extra:
            have = by_name.get(norm(r["name"]))
            if have:  # mylunch lists the actual dishes; menydags often only a teaser
                have["dishes"] = have["dishes"] or r["dishes"]
            elif r["slug"] not in seen:
                seen[r["slug"]] = by_name[norm(r["name"])] = r
    for r in standing():  # standing.json wins over scraped rows of the same place
        seen = {s: v for s, v in seen.items() if norm(v["name"]) != norm(r["name"])}
        seen[r["slug"]] = r
    for r in seen.values():  # show whichever of the teaser / dish rows names more dishes, ingredients cut
        teaser = [{"name": s} for s in r["summary"].split(" · ") if s] if not r.get("standing") else []
        r["summary"] = max(summarize(r["dishes"]), summarize(teaser), key=lambda s: s.count(" · ")) or r["summary"]
    visits = load_prefs().get("visits", {})
    rows = [r for r in seen.values()
            if (r["dishes"] or r["summary"]) and r["area"] not in TOO_FAR]
    if area:
        rows = [r for r in rows if r["area"].lower() == area.lower()]
    cache, here = {**read_json(GEO_SEED, {}), **read_json(GEO, {})}, office()
    for r in rows:
        r["visits"] = visits.get(norm(r["name"]), 0)
        point = cache.get(norm(r["name"]))
        r["distance_m"] = round(metres([here["lat"], here["lon"]], point)) if point else None
    top = sorted((r for r in rows if r["visits"]), key=lambda r: (-r["visits"], r["name"].lower()))[:TOP_N]
    for r in rows:
        r["fav"] = r in top
    far = float("inf")  # places without coordinates sort last
    rows.sort(key=lambda r: (r["fav"], top.index(r) if r["fav"] else 0,  # favorites last
                             (r["distance_m"] if r["distance_m"] is not None else far) if by_distance else 0,
                             r["name"].lower()))
    return rows


def render(rows):
    """The finished list, ready to paste: one group per area, then the most-visited group last, continuous numbers."""
    t = TEXT[lang()]
    if not rows:
        return t["none"]
    today = datetime.date.today()
    out, n = [t["today"].format(day=t["days"][today.weekday()], date=today.isoformat(), n=len(rows))], 0

    def group(title, group_rows, counts=False):
        nonlocal n
        out.extend(["", f"**{title}**"])
        for r in group_rows:
            n += 1
            summary = r["summary"] if len(r["summary"]) <= 100 else r["summary"][:99] + "…"
            tag = (f" ({t['fixed']})" if r.get("standing") else "") + (f" ({r['visits']}×)" if counts else "")
            dist = f" · {short_distance(r['distance_m'])}" if r["distance_m"] is not None else ""
            out.append(f"{n}. {r['name']}{tag}{dist}: {summary}")

    rest = [r for r in rows if not r["fav"]]
    for area in sorted({r["area"] for r in rest}):
        group(area, [r for r in rest if r["area"] == area])
    if any(r["fav"] for r in rows):
        group(t["fav"], [r for r in rows if r["fav"]], counts=True)
    return "\n".join(out + ["", t["ask"]])


def show(name):
    """Full detail of one place: every dish with its description, and the link to its menu."""
    key = norm(name)
    hits = [r for r in places(None) if key in norm(r["name"])]
    exact = [r for r in hits if norm(r["name"]) == key]
    if len(exact or hits) != 1:
        sys.exit(f"ERROR: {'no place' if not hits else 'several places'} match {name!r}" + (": " + ", ".join(r["name"] for r in hits) if hits else ""))
    r = (exact or hits)[0]
    out = [f"{r['name']} ({r['area']})"]
    for d in r["dishes"]:
        out.append("- " + " ".join(x for x in (d["name"], d["desc"], d["price"] and d["price"] + " kr") if x))
    if not r["dishes"]:
        out.append(r["summary"])
    if r.get("url") and r["url"] not in "\n".join(out):
        out.append(r["url"])
    return "\n".join(out)


def visit(name, delta):
    p = load_prefs()
    visits = p.setdefault("visits", {})
    key = norm(name)
    visits[key] = max(visits.get(key, 0) + delta, 0)
    if not visits[key]:
        del visits[key]
    save_prefs(p)
    print(json.dumps({name: visits.get(key, 0)}, ensure_ascii=False))


if __name__ == "__main__":
    a = sys.argv[1:]
    if a[:1] == ["list"]:
        flags = a[1:]
        as_json = "--json" in flags
        by_distance = "--sort" in flags and flags[flags.index("--sort") + 1:][:1] == ["distance"]
        area = flags[flags.index("--area") + 1] if "--area" in flags[:-1] else None
        try:
            rows = places(area, by_distance)
        except (urllib.error.URLError, http.client.HTTPException) as e:
            sys.exit(f"ERROR: could not fetch menus: {e}")
        print(json.dumps(rows, ensure_ascii=False, indent=1) if as_json else render(rows))
    elif a[:1] == ["show"] and len(a) > 1:
        try:
            print(show(" ".join(a[1:])))
        except (urllib.error.URLError, http.client.HTTPException) as e:
            sys.exit(f"ERROR: could not fetch menus: {e}")
    elif a[:1] in (["go"], ["undo"]) and len(a) > 1:
        visit(" ".join(a[1:]), 1 if a[0] == "go" else -1)
    elif a[:1] == ["lang"] and len(a) <= 2:
        if len(a) == 2:
            if a[1] not in LANGS:
                sys.exit(f"ERROR: language must be one of {', '.join(LANGS)}")
            set_lang(a[1])
        print(lang())
    elif a[:1] == ["location"] and (len(a) == 1 or a[1] == "set" and len(a) > 2):
        try:
            print(json.dumps(set_location(" ".join(a[2:])) if len(a) > 1 else office(), ensure_ascii=False))
        except (urllib.error.URLError, http.client.HTTPException, ValueError) as e:
            sys.exit(f"ERROR: could not look up location: {e}")
    elif a == ["geocode"]:
        try:
            asked, known = geocode_missing(places(None))
        except (urllib.error.URLError, http.client.HTTPException) as e:
            sys.exit(f"ERROR: could not fetch menus: {e}")
        print(json.dumps({"looked_up": asked, "with_coordinates": known}))
    else:
        sys.exit(__doc__)
