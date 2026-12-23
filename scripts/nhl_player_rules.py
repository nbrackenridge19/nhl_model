"""
nhl_player_rules.py -- the model's player-classification rules, as plain code (no network, no database).

nhl_player_research.py asks a web-research agent only for FACTS about a player (identity, birthdate, positions,
shot side, draft history, NHL regular-season totals by season). Everything that is a RULE lives here, so it is
applied the same way every time and can be tested:

  * rookie vs veteran                     (>= 20 NHL regular-season GP before the current season, or NHL games in 4+ seasons)
  * rookie draft round                    (most recent draft; undrafted = U; over 24 on Feb 1 of the season's ending year = U)
  * veteran stats                         (fewest most-recent seasons reaching 20 GP, summed; 4 most recent if 4+ seasons but < 20 GP)
  * position                              (D stays D; single C/LW/RW as listed; C+wing -> the wing; LW/RW, F, W -> shot-side wing; unknown -> LW)
  * identity / link / add-new / namesake  (never merges two existing players; anything doubtful goes to manual review)

decide(facts, ctx) returns a dict with status 'resolved' or 'needs_review'. A false match is worse than a manual
review, so every check that cannot be passed returns needs_review with a reason a human can read.
"""

import re
import unicodedata
from datetime import date

# --------------------------- names and teams ---------------------------

SLUG_RE = re.compile(r"^[a-z]{3,8}\d{2}$")
HR_URL_RE = re.compile(r"hockey-reference\.com/players/[a-z]/([a-z]{3,8}\d{2})\.html", re.I)

TEAM_NAMES = {
    "ana": ["ANA", "ANAHEIM", "DUCKS", "ANAHEIM DUCKS"],
    "bos": ["BOS", "BOSTON", "BRUINS", "BOSTON BRUINS"],
    "buf": ["BUF", "BUFFALO", "SABRES", "BUFFALO SABRES"],
    "car": ["CAR", "CAROLINA", "HURRICANES", "CAROLINA HURRICANES"],
    "cbj": ["CBJ", "COLUMBUS", "BLUE JACKETS", "COLUMBUS BLUE JACKETS"],
    "cgy": ["CGY", "CALGARY", "FLAMES", "CALGARY FLAMES"],
    "chi": ["CHI", "CHICAGO", "BLACKHAWKS", "CHICAGO BLACKHAWKS"],
    "col": ["COL", "COLORADO", "AVALANCHE", "COLORADO AVALANCHE"],
    "dal": ["DAL", "DALLAS", "STARS", "DALLAS STARS"],
    "det": ["DET", "DETROIT", "RED WINGS", "DETROIT RED WINGS"],
    "edm": ["EDM", "EDMONTON", "OILERS", "EDMONTON OILERS"],
    "fla": ["FLA", "FLORIDA", "PANTHERS", "FLORIDA PANTHERS"],
    "lak": ["LAK", "LA", "LOS ANGELES", "KINGS", "LOS ANGELES KINGS"],
    "min": ["MIN", "MINNESOTA", "WILD", "MINNESOTA WILD"],
    "mtl": ["MTL", "MONTREAL", "MONTRÉAL", "CANADIENS", "MONTREAL CANADIENS", "MONTRÉAL CANADIENS"],
    "njd": ["NJD", "NJ", "NEW JERSEY", "DEVILS", "NEW JERSEY DEVILS"],
    "nsh": ["NSH", "NASHVILLE", "PREDATORS", "NASHVILLE PREDATORS"],
    "nyi": ["NYI", "NY ISLANDERS", "ISLANDERS", "NEW YORK ISLANDERS"],
    "nyr": ["NYR", "NY RANGERS", "RANGERS", "NEW YORK RANGERS"],
    "ott": ["OTT", "OTTAWA", "SENATORS", "OTTAWA SENATORS"],
    "phi": ["PHI", "PHILADELPHIA", "FLYERS", "PHILADELPHIA FLYERS"],
    "pit": ["PIT", "PITTSBURGH", "PENGUINS", "PITTSBURGH PENGUINS"],
    "sea": ["SEA", "SEATTLE", "KRAKEN", "SEATTLE KRAKEN"],
    "sjs": ["SJS", "SJ", "SAN JOSE", "SHARKS", "SAN JOSE SHARKS"],
    "stl": ["STL", "ST. LOUIS", "ST LOUIS", "BLUES", "ST. LOUIS BLUES", "ST LOUIS BLUES"],
    "tbl": ["TBL", "TB", "TAMPA BAY", "LIGHTNING", "TAMPA BAY LIGHTNING"],
    "tor": ["TOR", "TORONTO", "MAPLE LEAFS", "TORONTO MAPLE LEAFS"],
    "uta": ["UTA", "UTAH", "MAMMOTH", "UTAH MAMMOTH", "UTAH HOCKEY CLUB", "HOCKEY CLUB"],
    "van": ["VAN", "VANCOUVER", "CANUCKS", "VANCOUVER CANUCKS"],
    "veg": ["VEG", "VGK", "VEGAS", "GOLDEN KNIGHTS", "VEGAS GOLDEN KNIGHTS"],
    "wpg": ["WPG", "WINNIPEG", "JETS", "WINNIPEG JETS"],
    "wsh": ["WSH", "WAS", "WASHINGTON", "CAPITALS", "WASHINGTON CAPITALS"],
}
_TEAM_LOOKUP = {}
for _code, _names in TEAM_NAMES.items():
    _TEAM_LOOKUP[_code.upper()] = _code
    for _n in _names:
        _TEAM_LOOKUP[_n.upper()] = _code
MULTI_TEAM_LABELS = {"TOT", "2TM", "3TM", "4TM", "5TM"}


def team_code(value):
    """Map any common abbreviation or team name to the model's team code; None if not recognised."""
    if value is None:
        return None
    return _TEAM_LOOKUP.get(" ".join(str(value).strip().upper().split()))


_FOLD = str.maketrans({"ø": "o", "Ø": "O", "æ": "ae", "Æ": "AE", "œ": "oe", "Œ": "OE", "ł": "l", "Ł": "L",
                       "đ": "d", "Đ": "D", "ß": "ss", "ð": "d", "þ": "th"})


def normalize_name(s):
    """Same normalisation the lineup ingest uses to match a DailyFaceoff name to players.player_name_display."""
    if s is None:
        return ""
    s = unicodedata.normalize("NFKD", s)
    s = "".join(c for c in s if not unicodedata.combining(c))
    # letters that do not decompose (Postgres unaccent() folds these too, so searches stay consistent)
    s = s.translate(_FOLD)
    s = s.lower().replace(".", "").replace("'", "").replace("\u2019", "").replace("-", " ")
    return " ".join(s.split())


def stats_key(display):
    """Key used by rookie_projections / prior_season_stats / the name bridge view: lower(trim(display))."""
    return (display or "").strip().lower()


def prior_season(season):
    return str(int(season) - 101)  # '2627' -> '2526'


def season_start_year(label):
    """'2025-26' / '2025-2026' / '2025/26' -> 2025; '2526' -> 2025; None if unreadable."""
    if label is None:
        return None
    s = str(label).strip()
    m = re.match(r"^(\d{4})\s*[-/\u2013]\s*(\d{2}|\d{4})$", s)
    if m:
        return int(m.group(1))
    m = re.match(r"^(\d{2})(\d{2})$", s)
    if m and (int(m.group(1)) + 1) % 100 == int(m.group(2)):
        return 2000 + int(m.group(1))
    return None


def season_label(start_year):
    return f"{start_year}-{(start_year + 1) % 100:02d}"


# --------------------------- position ---------------------------

def _split_positions(positions):
    out = []
    if positions is None:
        return out
    if isinstance(positions, str):
        positions = re.split(r"[/,;\s]+", positions)
    for p in positions:
        for tok in re.split(r"[/,;\s]+", str(p).strip().upper()):
            if tok:
                out.append(tok)
    return out


def map_position(positions, shot_side):
    """-> (position, note). position in {'D','C','LW','RW'}; None when the listing cannot be used (mixed D and forward,
    goalie, or nothing). Rules (Nick): D stays D; a single C/LW/RW is used as listed; C with a wing gives the wing;
    LW/RW, C/LW/RW, a generic F or a generic W gives the shot-side wing; shot side unknown gives LW."""
    toks = set(_split_positions(positions))
    toks = {"LW" if t in ("L", "LEFT WING") else "RW" if t in ("R", "RIGHT WING") else t for t in toks}
    if not toks:
        return None, "no position listed"
    if "G" in toks:
        return None, "goalie"
    if "D" in toks or "LD" in toks or "RD" in toks:
        if toks - {"D", "LD", "RD"}:
            return None, f"mixed defense/forward listing {sorted(toks)}"
        return "D", ""
    side = str(shot_side or "").strip().upper()[:1]
    side_wing = "RW" if side == "R" else "LW"  # unknown shot side -> LW
    note = "" if side in ("L", "R") else "shot side unknown, used LW"
    wings = toks & {"LW", "RW"}
    generic = toks & {"F", "W"}
    unknown = toks - {"C", "LW", "RW", "F", "W"}
    if unknown:
        return None, f"unrecognised position {sorted(unknown)}"
    if toks == {"C"}:
        return "C", ""
    if toks == {"LW"}:
        return "LW", ""
    if toks == {"RW"}:
        return "RW", ""
    if len(wings) == 1 and not generic:
        return next(iter(wings)), ""             # C/LW or C/RW -> that wing
    return side_wing, note                       # LW/RW, C/LW/RW, F, W, C/W -> shot-side wing


# --------------------------- ages and draft ---------------------------

def parse_date(value):
    if value is None:
        return None
    if isinstance(value, date):
        return value
    m = re.match(r"^(\d{4})-(\d{2})-(\d{2})", str(value).strip())
    if not m:
        return None
    try:
        return date(int(m.group(1)), int(m.group(2)), int(m.group(3)))
    except ValueError:
        return None


def age_on_feb1(birthdate, season):
    """Whole years old on Feb 1 of the season's ending year (Feb 1 2027 for season '2627'), the Hockey-Reference
    convention for a season age."""
    ref = date(2000 + int(str(season)[2:]), 2, 1)
    years = ref.year - birthdate.year - ((ref.month, ref.day) < (birthdate.month, birthdate.day))
    return years


def pick_draft_round(drafts):
    """Most recent draft entry's round; None when the player was never drafted. Raises ValueError on an unreadable
    entry so the caller can send the player to manual review."""
    entries = []
    for d in drafts or []:
        if not isinstance(d, dict):
            raise ValueError("draft entry is not an object")
        rnd = d.get("round")
        yr = d.get("year")
        if rnd in (None, "", "U"):
            continue
        try:
            rnd = int(rnd)
            yr = int(yr) if yr is not None else 0
        except (TypeError, ValueError):
            raise ValueError(f"unreadable draft entry {d!r}")
        entries.append((yr, rnd))
    if not entries:
        return None
    return max(entries)[1]


# --------------------------- NHL season totals ---------------------------

def _num(x):
    if x is None or x == "":
        return None
    try:
        return float(x)
    except (TypeError, ValueError):
        return None


def _atoi_minutes(v):
    """'17:32' or 17.5 -> minutes per game."""
    if v is None or v == "":
        return None
    if isinstance(v, (int, float)):
        return float(v)
    m = re.match(r"^(\d+):(\d{2})$", str(v).strip())
    if m:
        return int(m.group(1)) + int(m.group(2)) / 60.0
    return _num(v)


def clean_seasons(rows, current_start_year):
    """-> (completed_rows, problems, flags). One combined row per completed regular-season NHL season, newest first.
    Rows for the current season (or later) are ignored. A season with several team rows needs a combined (TOT) row."""
    problems, flags = [], []
    by_season = {}
    for r in rows or []:
        if not isinstance(r, dict):
            problems.append("a season row is not an object")
            continue
        sy = season_start_year(r.get("season"))
        if sy is None:
            problems.append(f"unreadable season label {r.get('season')!r}")
            continue
        if sy >= current_start_year:
            continue
        by_season.setdefault(sy, []).append(r)
    out = []
    for sy in sorted(by_season, reverse=True):
        rs = by_season[sy]
        if len(rs) > 1:
            tot = [x for x in rs if str(x.get("team") or "").strip().upper() in MULTI_TEAM_LABELS]
            if len(tot) == 1:
                rs = tot
            else:
                problems.append(f"{season_label(sy)} has {len(rs)} rows and no combined (TOT) row")
                continue
        r = rs[0]
        gp, pts = _num(r.get("gp")), _num(r.get("points"))
        if gp is None or pts is None or gp < 0 or pts < 0 or gp != int(gp) or pts != int(pts):
            problems.append(f"{season_label(sy)}: gp/points missing or not whole numbers")
            continue
        gp, pts = int(gp), int(pts)
        if gp > 84:
            problems.append(f"{season_label(sy)}: {gp} GP in one season is not possible")
            continue
        toi = _num(r.get("toi_minutes_total"))
        derived = False
        if toi is None:
            atoi = _atoi_minutes(r.get("atoi"))
            if atoi is not None:
                toi, derived = atoi * gp, True
        out.append({"start_year": sy, "season": season_label(sy), "gp": gp, "points": pts, "toi": toi,
                    "toi_derived": derived})
    if any(o["toi_derived"] for o in out):
        flags.append("TOI derived from average ice time x GP for at least one season")
    return out, problems, flags


def classify_and_aggregate(rows, current_start_year):
    """-> dict(category, seasons_used, gp, tp, toi, ppg, atoi, pv, problems, flags). Applies Nick's veteran test and the
    'fewest most-recent seasons to reach 20 GP' aggregation."""
    seasons, problems, flags = clean_seasons(rows, current_start_year)
    played = [s for s in seasons if s["gp"] > 0]
    total_gp = sum(s["gp"] for s in played)
    veteran = total_gp >= 20 or len(played) >= 4
    res = {"category": "veteran" if veteran else "rookie", "total_gp": total_gp, "seasons_played": len(played),
           "problems": problems, "flags": flags}
    if not veteran:
        return res
    chosen, gp_sum = [], 0
    for s in played:                              # newest first
        chosen.append(s)
        gp_sum += s["gp"]
        if gp_sum >= 20:
            break
    if gp_sum < 20:                               # 4+ seasons but under 20 GP in total: the 4 most recent
        chosen = played[:4]
    gp = sum(s["gp"] for s in chosen)
    tp = sum(s["points"] for s in chosen)
    if any(s["toi"] is None for s in chosen):
        problems.append("TOI missing for a season that has to be counted")
        return res
    toi = sum(s["toi"] for s in chosen)
    if gp <= 0 or toi <= 0:
        problems.append("aggregate GP or TOI is not positive")
        return res
    atoi, ppg = toi / gp, tp / gp
    res.update({"seasons_used": [s["season"] for s in chosen], "gp": gp, "tp": tp, "toi": toi,
                "ppg": ppg, "atoi": atoi, "pv": atoi + atoi * ppg})
    if not (3.0 <= atoi <= 32.0):
        problems.append(f"average ice time {atoi:.1f} min is outside 3-32")
    if ppg > 2.0:
        problems.append(f"{ppg:.2f} points per game is not plausible")
    return res


# --------------------------- the decision ---------------------------

def _review(reason, flags, **extra):
    d = {"status": "needs_review", "reason": reason, "flags": list(flags)}
    d.update(extra)
    return d


def decide(facts, ctx):
    """facts: what the agent returned. ctx (all keys optional unless noted):
         mode            'lineup' | 'results' | 'nostats'                     (required)
         name            name as DailyFaceoff / the queue lists it             (required)
         team            team code from the queue (DailyFaceoff team in lineup mode)
         dfo_pos         'F' | 'D' | 'G' | None
         dfo_player_id   DailyFaceoff id (lineup mode)
         reason          the queue reason text (lineup mode)
         season          season being modelled, e.g. '2627'                   (required)
         known_player_id existing id for results/nostats modes
         same_name       list of (player_id, display) already in players with this normalised name (incl. dfo_ rows)
         slug_player     (player_id, display) if the agent's slug is already in players, else None
         slug_seen       True if the slug appeared in a page the agent actually retrieved
         slug_fetched    True if a Hockey-Reference page with that slug was actually fetched
         needs_stats     callable(player_id) -> bool, whether a linked player still lacks stats
    Returns dict: status, reason, flags, action ('add_new'|'link'|'stats_only'), player_id, display, category, pos,
    draft_round, gp/tp/toi/ppg/atoi/pv, seasons_used, team, detail."""
    flags = []
    mode, name, season = ctx["mode"], ctx["name"], ctx["season"]
    cur_start = 2000 + int(str(season)[:2])
    if not isinstance(facts, dict):
        return _review("agent returned no usable facts", flags)
    if not facts.get("identified"):
        return _review("could not identify a single matching player: " + str(facts.get("notes") or "no detail"), flags)
    for n in facts.get("notes") or []:
        if isinstance(n, str) and n.strip():
            flags.append(n.strip()[:400])
    if ctx.get("dfo_pos") == "G":
        return _review("goalie: handled manually", flags)

    # ---- team
    src_team = team_code(facts.get("current_team"))
    if src_team is None:
        return _review(f"source team {facts.get('current_team')!r} not recognised", flags)
    q_team = ctx.get("team")
    if q_team and src_team != q_team:
        if mode == "lineup":
            return _review(f"source shows {src_team.upper()} but DailyFaceoff shows {q_team.upper()} "
                           "(possible very recent trade or stale source)", flags)
        flags.append(f"source team {src_team.upper()} differs from queue team {q_team.upper()}")

    # ---- slug
    slug = (facts.get("hr_player_id") or "").strip().lower() or None
    if slug and not SLUG_RE.match(slug):
        return _review(f"malformed Hockey-Reference id {slug!r}", flags)
    if slug and not ctx.get("slug_seen"):
        return _review(f"Hockey-Reference id {slug} did not appear in any page retrieved", flags)

    # ---- position
    pos, pnote = map_position(facts.get("positions"), facts.get("shot_side"))
    if pos is None:
        return _review(f"position unusable: {pnote}", flags)
    if pnote:
        flags.append(pnote)
    dpos = ctx.get("dfo_pos")
    if dpos in ("F", "D") and ((dpos == "D") != (pos == "D")):
        return _review(f"DailyFaceoff lists {dpos} but the source says {facts.get('positions')}", flags)

    name_display = (facts.get("name_display") or "").strip()
    same_name = ctx.get("same_name") or []
    slug_player = ctx.get("slug_player")
    reason = ctx.get("reason") or ""

    # ---- identity: who is this in OUR database
    if mode == "lineup":
        if slug_player:
            if (reason.startswith("team mismatch") or reason.startswith("ambiguous")) \
                    and slug_player[0] not in {p for p, _ in same_name}:
                return _review(f"source id {slug} is not one of the players DailyFaceoff's name matched", flags)
            action, pid, display = "link", slug_player[0], slug_player[1]
        elif reason.startswith("team mismatch") or reason.startswith("ambiguous"):
            return _review("the id found does not belong to any player already in the database; "
                           "this queue reason needs a manual call", flags)
        elif same_name:
            return _review("another player in the database already has this name (namesake); the name-based stats "
                           "tables need a manual alias", flags)
        else:
            action, pid, display = "add_new", None, ctx["name"]
    else:
        known = ctx.get("known_player_id")
        if known and slug and slug != known:
            return _review(f"source id {slug} does not match the player's id {known}", flags)
        if known and not slug and not known.startswith("dfo_"):
            return _review("could not confirm the player's Hockey-Reference id", flags)
        action, pid, display = "stats_only", known, ctx.get("known_display") or ctx["name"]

    link_old_team = None
    if action == "link":
        m = re.match(r"team mismatch: last seen on (\w+)", reason)
        if m:
            link_old_team = m.group(1)

    out = {"status": "resolved", "action": action, "player_id": pid, "display": display, "pos": pos,
           "team": src_team, "flags": flags, "link_old_team": link_old_team, "hr_player_id": slug,
           "name_display": name_display, "reason": ""}

    # ---- a linked player who already has stats needs nothing more
    needs_stats = True
    if action == "link":
        needs_stats = bool(ctx["needs_stats"](pid)) if ctx.get("needs_stats") else True
    out["needs_stats"] = needs_stats
    if not needs_stats:
        out["category"] = None
        out["detail"] = _detail(out, name)
        return out

    # ---- rookie or veteran
    agg = classify_and_aggregate(facts.get("nhl_seasons"), cur_start)
    flags.extend(agg["flags"])
    if agg["problems"]:
        return _review("season data problem: " + "; ".join(agg["problems"]), flags)
    out["category"] = agg["category"]
    if agg["category"] == "veteran":
        if not slug:
            return _review("veteran without a Hockey-Reference id", flags)
        if not ctx.get("slug_fetched"):
            return _review(f"the Hockey-Reference page for {slug} was not actually opened, so the stats are unverified",
                           flags)
        out.update({k: agg[k] for k in ("seasons_used", "gp", "tp", "toi", "ppg", "atoi", "pv")})
        if action == "add_new":
            out["player_id"] = slug
    else:
        if not facts.get("draft_checked"):
            return _review("draft status was not confirmed on a profile page", flags)
        bd = parse_date(facts.get("birthdate"))
        if bd is None:
            return _review("birthdate missing, so the age rule cannot be applied", flags)
        try:
            rnd = pick_draft_round(facts.get("drafts"))
        except ValueError as e:
            return _review(str(e), flags)
        age = age_on_feb1(bd, season)
        out["age_on_feb1"] = age
        if rnd is not None and not (1 <= rnd <= 7):
            return _review(f"draft round {rnd} is outside 1-7", flags)
        draft_round = "U" if (rnd is None or age > 24) else str(rnd)
        out["draft_round"] = draft_round
        if action == "add_new":
            if slug:
                out["player_id"] = slug            # has an NHL page already
            elif ctx.get("dfo_player_id"):
                out["player_id"] = f"dfo_{ctx['dfo_player_id']}"   # never played in the NHL: provisional id, as before
            else:
                return _review("no id available for a player who has not played in the NHL", flags)
        if agg["total_gp"] > 0 and not slug:
            return _review("source lists NHL games but no Hockey-Reference id was found", flags)
        if agg["seasons_played"] == 0:
            # No completed-season NHL games. That is enough when ANY page was actually read that would show them: the
            # agent says a profile shows none, or his Hockey-Reference page was opened, or the agent reported rows for
            # the current season (so a stats page was read and its only NHL games are this season's).
            rows = facts.get("nhl_seasons")
            current_rows = any((season_start_year(r.get("season")) or 0) >= cur_start
                               for r in (rows if isinstance(rows, list) else []) if isinstance(r, dict))
            if not (facts.get("no_nhl_games_confirmed") or ctx.get("slug_fetched") or current_rows):
                return _review("no NHL games before this season were found, but no profile or stats page was read "
                               "that would show them, so it is unconfirmed that he has never played", flags)
    out["detail"] = _detail(out, name)
    return out


def _detail(d, name):
    team = (d.get("team") or "").upper()
    if d["action"] == "link":
        if d.get("link_old_team"):
            s = f"{name} added to {team} (moved from {d['link_old_team'].upper()})"
        else:
            s = f"{name} matched to existing player {d['display']} ({team})"
        if d.get("category") == "rookie":
            s += f"; stats added: rookie {_rd(d)} {d['pos']}"
        elif d.get("category") == "veteran":
            s += f"; stats added: PV {d['pv']:.2f}"
        return s
    if d.get("category") == "rookie":
        return f"rookie {name} added as {_rd(d)} {d['pos']} ({team})"
    if d.get("category") == "veteran":
        return f"veteran {name} added at a PV of {d['pv']:.2f} ({team})"
    return f"{name} ({team})"


def _rd(d):
    r = d.get("draft_round")
    return "U" if r == "U" else f"R{r}"
