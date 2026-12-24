"""
nhl_player_api.py -- layer 1 of the player research loop: answer from the NHL's own public data, with no model call.

For one queue item it
  1. searches the NHL.com player search by name and picks the one player that matches (name, and team when several),
  2. reads that player's NHL.com profile: birth date, shot side, position, NHL draft entry, and one row per NHL
     regular-season (a season with several teams is combined into one row),
  3. finds his Hockey-Reference id by building it from the name and CONFIRMING it by fetching that page and matching the
     birth date (so a namesake can never be taken for him),
and hands back the same "facts" the web agent returns, so nhl_player_rules.decide() applies exactly the same rules.

It returns None whenever it cannot be sure -- no match, several matches, no current team, a missing ice-time figure,
the Hockey-Reference page not confirmable -- and the caller then uses the web agent. It never guesses and never writes.

Position and shot side are NHL.com's (Nick, 2026-12-23: they win over EliteProspects).
"""

import re
import time

import requests

from nhl_player_rules import normalize_name, season_start_year, team_code

SEARCH_URL = "https://search.d3.nhle.com/api/v1/search/player"
LANDING_URL = "https://api-web.nhle.com/v1/player/{pid}/landing"
HR_URL = "https://www.hockey-reference.com/players/{letter}/{slug}.html"
HEADERS = {"User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) "
                         "Chrome/124.0 Safari/537.36"}
TIMEOUT = 20
HR_SPACING_SECONDS = 3.5          # Hockey-Reference asks for at most ~20 requests a minute
MAX_HR_TRIES = 4                  # slug suffixes 01..04 (namesakes)
POSITION_FROM_NHL = {"C": "C", "L": "LW", "R": "RW", "D": "D", "G": "G"}

_last_hr_call = [0.0]


# --------------------------- small helpers ---------------------------

def _default_get(url, params=None):
    return requests.get(url, params=params, headers=HEADERS, timeout=TIMEOUT)


def _get(get, url, params=None):
    """-> response or None. One retry for a timeout or a 5xx."""
    for attempt in range(2):
        try:
            r = get(url, params=params)
        except requests.RequestException:
            r = None
        if r is not None and r.status_code < 500:
            return r
        time.sleep(1 + attempt)
    return None


def _json(r):
    try:
        return r.json()
    except Exception:
        return None


def _ascii_letters(s):
    return re.sub(r"[^a-z]", "", normalize_name(s))


def slug_base(first, last):
    """Hockey-Reference id stem: first 5 letters of the last name + first 2 of the first name (accents and punctuation
    removed), e.g. Pierre Engvall -> engvapi."""
    return _ascii_letters(last)[:5] + _ascii_letters(first)[:2]


def toi_minutes(avg):
    """'11:49' -> 11.8167; None when absent or unreadable."""
    m = re.match(r"^\s*(\d{1,2}):(\d{2})\s*$", str(avg or ""))
    return int(m.group(1)) + int(m.group(2)) / 60.0 if m else None


def season_code_label(code):
    """20242025 -> '2024-25'."""
    s = str(code)
    return f"{s[:4]}-{s[6:8]}" if len(s) == 8 and s.isdigit() else None


# --------------------------- NHL.com ---------------------------

def find_candidate(name, team, get):
    """-> (candidate dict or None, why). Exactly one player with this normalised name; when several share it, the one
    who is active with the queue's team. Anything else is None (the agent handles it)."""
    r = _get(get, SEARCH_URL, {"culture": "en-us", "limit": 20, "q": name})
    data = _json(r) if r is not None and r.status_code == 200 else None
    if not isinstance(data, list):
        return None, "NHL.com search unavailable"
    want = normalize_name(name)
    same = [c for c in data if isinstance(c, dict) and normalize_name(c.get("name")) == want]
    if len(same) == 1:
        return same[0], ""
    if not same:
        return None, "no player with this name on NHL.com"
    t = (team or "").lower()
    narrowed = [c for c in same if c.get("active") and t and
                t in {str(team_code(c.get("teamAbbrev")) or "").lower(), str(team_code(c.get("lastTeamAbbrev")) or "").lower()}]
    if len(narrowed) == 1:
        return narrowed[0], ""
    return None, f"{len(same)} players share this name on NHL.com"


def nhl_rows(landing):
    """One combined row per NHL regular season from the profile's seasonTotals -> list of dicts, newest first.
    A season with several team rows becomes one row with team 'TOT'. avgToi x games gives total minutes."""
    by_season = {}
    for r in landing.get("seasonTotals") or []:
        if not isinstance(r, dict) or r.get("leagueAbbrev") != "NHL" or r.get("gameTypeId") != 2:
            continue
        gp = r.get("gamesPlayed")
        if not isinstance(gp, int) or gp < 0:
            continue
        by_season.setdefault(r.get("season"), []).append(r)
    out = []
    for code in sorted(by_season, reverse=True):
        rows = by_season[code]
        label = season_code_label(code)
        if label is None:
            return None
        gp = sum(r["gamesPlayed"] for r in rows)
        pts = 0
        for r in rows:
            p = r.get("points")
            if not isinstance(p, int):
                return None
            pts += p
        toi = 0.0
        for r in rows:
            if r["gamesPlayed"] == 0:
                continue
            m = toi_minutes(r.get("avgToi"))
            if m is None:
                toi = None
                break
            toi += m * r["gamesPlayed"]
        out.append({"season": label, "team": "TOT" if len(rows) > 1 else "", "gp": gp, "points": pts,
                    "toi_minutes_total": None if toi is None else round(toi, 2)})
    return out


# --------------------------- Hockey-Reference id ---------------------------

def parse_hr_page(html):
    """-> (birthdate 'YYYY-MM-DD' or None, title text)."""
    m = re.search(r'data-birth="(\d{4}-\d{2}-\d{2})"', html)
    birth = m.group(1) if m else None
    if birth is None:
        i = html.find("Born:")
        if i >= 0:
            text = re.sub(r"<[^>]+>", " ", html[i:i + 600])
            mm = re.search(r"([A-Z][a-z]+)\s+(\d{1,2}),\s*(\d{4})", text)
            if mm:
                months = ["January", "February", "March", "April", "May", "June", "July", "August", "September",
                          "October", "November", "December"]
                if mm.group(1) in months:
                    birth = f"{int(mm.group(3)):04d}-{months.index(mm.group(1)) + 1:02d}-{int(mm.group(2)):02d}"
    t = re.search(r"<title>(.*?)</title>", html, re.S | re.I)
    return birth, (t.group(1) if t else "")


def hr_confirm(slugs, birthdate, last_name, get, sleep=time.sleep):
    """Try the candidate ids in order. -> (slug, 'confirmed') | (None, 'absent') | (None, 'unverified').
    'absent': Hockey-Reference has no such page (a 404). 'unverified': blocked, errored, or the page did not show a
    birth date and last name that match -- never treated as a yes."""
    for slug in slugs:
        wait = HR_SPACING_SECONDS - (time.time() - _last_hr_call[0])
        if wait > 0:
            sleep(wait)
        _last_hr_call[0] = time.time()
        r = _get(get, HR_URL.format(letter=slug[0], slug=slug))
        if r is None or r.status_code not in (200, 404):
            return None, "unverified"
        if r.status_code == 404:
            return None, "absent"
        birth, title = parse_hr_page(r.text or "")
        if birth is None:
            return None, "unverified"
        if birth == birthdate and _ascii_letters(last_name)[:4] in _ascii_letters(title):
            return slug, "confirmed"
        # a namesake with this suffix: try the next one
    return None, "unverified"


# --------------------------- the layer ---------------------------

def research_via_api(item, season, get=_default_get, sleep=time.sleep):
    """-> an agent-style result dict, or None when the agent should handle this item."""
    cand, why = find_candidate(item["name"], item.get("team"), get)
    if cand is None:
        print(f"  NHL.com layer: {why}; using the web agent")
        return None
    pid = cand.get("playerId")
    r = _get(get, LANDING_URL.format(pid=pid))
    landing = _json(r) if r is not None and r.status_code == 200 else None
    if not isinstance(landing, dict):
        print("  NHL.com layer: profile unavailable; using the web agent")
        return None
    birth = landing.get("birthDate")
    pos_code = str(landing.get("position") or cand.get("positionCode") or "").upper()
    team = landing.get("currentTeamAbbrev") or cand.get("teamAbbrev")
    rows = nhl_rows(landing) if isinstance(landing.get("seasonTotals"), list) else None
    first = ((landing.get("firstName") or {}).get("default") or item["name"].split()[0])
    last = ((landing.get("lastName") or {}).get("default") or item["name"].split()[-1])
    if not birth or pos_code not in POSITION_FROM_NHL or not team or rows is None:
        print("  NHL.com layer: profile incomplete (birth date, position, team or season rows); using the web agent")
        return None
    cur_start = 2000 + int(str(season)[:2])
    completed = [x for x in rows if (season_start_year(x["season"]) or 0) < cur_start]
    if any(x["gp"] > 0 and x["toi_minutes_total"] is None for x in completed):
        print("  NHL.com layer: a completed season has no ice-time figure; using the web agent")
        return None

    seen = {LANDING_URL.format(pid=pid)}
    fetched = set(seen)
    slug = None
    known = item.get("known_player_id")
    if known and not str(known).startswith("dfo_"):
        candidates = [known]
    else:
        base = slug_base(first, last)
        candidates = [f"{base}{n:02d}" for n in range(1, MAX_HR_TRIES + 1)]
    ever_played = any(x["gp"] > 0 for x in rows)
    if ever_played or (known and not str(known).startswith("dfo_")):
        slug, state = hr_confirm(candidates, birth, last, get, sleep)
        if slug:
            url = HR_URL.format(letter=slug[0], slug=slug)
            seen.add(url)
            fetched.add(url)
        elif state == "unverified" or any(x["gp"] > 0 for x in completed):
            print(f"  NHL.com layer: Hockey-Reference id not confirmed ({state}); using the web agent")
            return None
        # state == 'absent' and no completed-season games: a brand-new player with no page yet; provisional id

    d = landing.get("draftDetails")
    drafts = [{"year": d.get("year"), "round": d.get("round"), "overall": d.get("overallPick")}] \
        if isinstance(d, dict) and d.get("round") else []
    facts = {
        "identified": True,
        "notes": ["Resolved from NHL.com player data without the web agent (position, shot side and draft are "
                  "NHL.com's); total ice time is average ice time x games."],
        "name_display": f"{first} {last}".strip(),
        "hr_player_id": slug,
        "birthdate": birth,
        "current_team": team,
        "positions": [POSITION_FROM_NHL[pos_code]],
        "shot_side": landing.get("shootsCatches"),
        "draft_checked": True,
        "drafts": drafts,
        "no_nhl_games_confirmed": not any(x["gp"] > 0 for x in completed),
        "nhl_seasons": rows,
        "sources": sorted(seen),
    }
    return {"facts": facts, "seen_urls": seen, "fetched_urls": fetched, "usage": {}, "text": "", "model": "nhl-api"}
