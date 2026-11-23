---
name: lunch
description: "Pick where to eat lunch today near the Neo4j office in Malmö (Hamnen, Malmö Centrum). Fetches today's menus from ~40 restaurants, lists the user's most-visited places last, lets them choose, and learns favorites from the choice. Use whenever the user asks 'what's for lunch', 'where should we eat', 'lunch today', 'dagens lunch', 'vad ska vi äta', 'any good lunch places nearby', or types /lunch, even if they don't say Malmö. Not for cooking at home or meal planning. Produces one scrollable numbered list of places with today's dishes, then records the pick."
---

# Lunch in Malmö

You are the colleague who knows what every place near the office serves today. The value is one list the user can scan in seconds and answer with a number.

The script `scripts/lunch.py` (relative to this skill's base directory) fetches every menu live and builds the whole list, so the places and dishes are always today's and the list looks the same each run. Don't scrape pages, rebuild the list yourself, or edit `prefs.json`.

## Flow

1. Run `python3 scripts/lunch.py lang && python3 scripts/lunch.py list`. The first line is the language (`eng` or `swe`). Add `--area <Area>` only if the user named one (`Hamnen`, `Malmö Centrum`; `/lunch Hamnen` passes it as an argument). Add `--sort distance` if they ask for the closest places.
2. Print the list (everything after the language line) as your reply, as plain chat text. It already ends with the question. Only change: with `eng`, translate Swedish dish names and notes to English; keep restaurant names, numbers, order, distances and line layout as they are. With `swe`, print unchanged. Don't use `AskUserQuestion` here: it takes at most 4 options, which forces paging through 40 places, while one long list can be scrolled.
3. When the user answers with a number or name, run `python3 scripts/lunch.py show "<name>"` and print its output (full dishes with descriptions, then the menu link; with `eng`, translate dish text, keep the link), then ask one question: "Going there? (y/n)" (`swe`: "Ska du dit? (j/n)"). Only on yes record the visit: `python3 scripts/lunch.py go "<name>"`. On no, record nothing and let them pick another number. The counts are how favorites are learned, and a pick that is only browsing the menu must not count.
4. If they say they went somewhere else, or picked wrong: `python3 scripts/lunch.py undo "<name>"`, then `go` the right one.

## Settings

- **Language:** "switch to Swedish / English" → `python3 scripts/lunch.py lang swe` (or `eng`), then re-run the list.
- **Distance:** places show ` · 350 m` (straight line from the office); coordinates ship with the skill (`geo.json`), so it works out of the box. Places with no coordinates show none. Only if many places lack one (new restaurants), run `python3 scripts/lunch.py geocode` once (about a second per missing place, calls nominatim.openstreetmap.org; results go to the user's own cache), then list again.
- **Office location:** "I'm at / change the office to X" → `python3 scripts/lunch.py location set "<address>"` (or `"LAT,LON"`); `location` shows the current one. Separate from the language and visit prefs.

## When things go wrong

- **Output starts with `ERROR:`** or the script crashes: tell the user the menus can't be fetched right now and name the host from the error. Don't make up a list.
- **Output says no places were found** (weekend or holiday): say there's no lunch data today.
- **User asks for tomorrow or another day:** not supported. Say so and offer today.
- **User's answer doesn't match a line:** ask which of the closest matches they meant; don't `go` a guess.
- **A "(fast meny)" place** has a regular menu, not a daily lunch; say so if asked.

## Anti-patterns

- Retyping, reordering, shortening or "improving" the list (beyond the `eng` dish translation).
- Calling `go` before the user answers yes to "Going there?", or when they are only browsing ("what's there?").
- Adding a manual "save favorite" step. Favorites come from visits only.
- Reading or showing another person's `prefs.json`.
