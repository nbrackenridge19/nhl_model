"""
nhl_bet_alert.py -- sends Telegram alerts for model bets, in two stages.

STAGE=t10  (t10-trigger.yml, fired by the Cloudflare Worker at puck drop minus 10 minutes)
    A PROVISIONAL alert. Computes a preview of the signal exactly the way the dashboard's "prelim" rows do:
    the live DraftKings line read from ESPN (not written anywhere), the lineups/goalies captured so far (the
    workflow refreshes this game's live 'preliminary' rows just before this runs), and the same model math the
    T-5 freeze uses (nhl_pregame_signal.build_signal_rows with odds_override). If a team is a bet, one Telegram
    message goes out. NOTHING is frozen or written to odds / lineup / goalie / bet_signals tables: the one thing
    this stage writes is a bet_alerts row recording that the message was sent.

STAGE=t5  (last step of t5-trigger.yml, right after the frozen signal is written)
    Follow-up against the FROZEN bet_signals row, sent only when it matters:
      - t5_late    the signal is a bet but no T-10 alert went out (T-10 run late/failed, or the line moved onto it)
      - t5_update  a T-10 alert was sent, the bet still stands, but the goalie changed or the line moved at
                   least UPDATE_MIN_PROB_MOVE in implied probability
      - t5_cancel  a T-10 alert was sent and the frozen signal is no longer a bet
    A bet that is unchanged between T-10 and T-5 produces no second message.

IDEMPOTENCY
--------------------------------------------------------------------------
bet_alerts has a unique key (game_id, team_code, stage). Before sending, the script claims that row
(INSERT ... ON CONFLICT DO NOTHING); if the claim finds an existing row, nothing is sent. A failed Telegram send
releases the claim so a re-run can try again. Re-running either stage for the same game is therefore safe.

SAFETY
--------------------------------------------------------------------------
- DRY_RUN defaults to true: prints the message instead of sending it and writes nothing.
- Never writes to odds, lineup_snapshots, goalie_snapshots or bet_signals.
- T-10 does nothing once a frozen bet_signals row exists for the game or puck drop has passed. T-5 follow-ups are
  skipped more than STALE_MINUTES after puck drop (a manual re-run hours later should not message you).
- TARGET_GAME_ID may carry the Worker's "_t10" suffix; it is stripped.

ENV
--------------------------------------------------------------------------
STAGE (t10|t5), TARGET_GAME_ID, DRY_RUN, TELEGRAM_BOT_TOKEN, TELEGRAM_CHAT_ID, PG*,
UPDATE_MIN_PROB_MOVE (default 0.01), STALE_MINUTES (default 10), GOALIE_STALE_MINUTES (default 15).
"""

import html
import math
import os
import sys
from datetime import datetime, timedelta, timezone

import requests

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import nhl_odds_ingest as oi  # noqa: E402
import nhl_pregame_signal as ps  # noqa: E402

DRY_RUN = os.environ.get("DRY_RUN", "true").strip().lower() != "false"
STAGE = os.environ.get("STAGE", "").strip().lower()
UPDATE_MIN_PROB_MOVE = float(os.environ.get("UPDATE_MIN_PROB_MOVE", "0.01"))
STALE_MINUTES = int(os.environ.get("STALE_MINUTES", "10"))
GOALIE_STALE_MINUTES = int(os.environ.get("GOALIE_STALE_MINUTES", "15"))
TELEGRAM_BOT_TOKEN = os.environ.get("TELEGRAM_BOT_TOKEN", "").strip()
TELEGRAM_CHAT_ID = os.environ.get("TELEGRAM_CHAT_ID", "").strip()
T10_SUFFIX = "_t10"


def clean_game_id(raw):
    raw = (raw or "").strip()
    return raw[: -len(T10_SUFFIX)] if raw.endswith(T10_SUFFIX) else raw


# --------------------------- formatting + math (pure) ---------------------------

def fmt_ml(ml):
    ml = int(round(float(ml)))
    return f"+{ml}" if ml > 0 else str(ml)


def fmt_clock_et(dt):
    """'7:10 PM ET' (12-hour, Eastern)."""
    try:
        from zoneinfo import ZoneInfo
        e = dt.astimezone(ZoneInfo("America/New_York"))
    except Exception:  # noqa: BLE001
        e = dt.astimezone(timezone(timedelta(hours=-5)))
    return e.strftime("%I:%M %p").lstrip("0") + " ET"


def min_acceptable_moneyline(model_pct, edge_threshold):
    """Worst American line at which the bet still clears the model's own rule (kf >= edge_threshold).

    kf = p - (1-p)/b, with b the net payout per $1 staked, so kf >= T  <=>  b >= (1-p)/(p-T).
    Returns an integer moneyline, rounded so that the returned line itself still qualifies, or None when no price
    can clear the threshold (p <= T)."""
    p, t = float(model_pct), float(edge_threshold)
    if p <= t or p >= 1.0:
        return None
    b = (1.0 - p) / (p - t)
    if b >= 1.0:
        return int(math.ceil(100.0 * b - 1e-9))
    return -int(math.floor(100.0 / b + 1e-9))


def implied_prob(ml):
    ml = float(ml)
    return -ml / (-ml + 100.0) if ml < 0 else 100.0 / (ml + 100.0)


def goalie_label(status):
    return (status or "").strip().title() or "Unconfirmed"


def skater_text(team, chk):
    """'TOR 18/18' when clean, else the problems spelled out."""
    if chk is None:
        return f"{team.upper()} no lineup captured"
    issues = []
    if chk["unmatched"]:
        issues.append("unmatched: " + ", ".join(n for n, _ in chk["unmatched"]))
    if chk["n_null"]:
        issues.append("no PVAdj: " + ", ".join(chk["null_names"]))
    base = f"{team.upper()} {chk['n']}/18"
    return base + (", " + "; ".join(issues) if issues else "")


def build_warnings(goalies, checks, now):
    """Lines worth a second look: unconfirmed goalies, stale goalie reads, lineup problems."""
    warn = []
    for team, g in goalies.items():
        if g is None:
            warn.append(f"{team.upper()} goalie not listed")
            continue
        if goalie_label(g["status"]) != "Confirmed":
            warn.append(f"{team.upper()} goalie {g['name']} is {goalie_label(g['status']).lower()}")
        if g["scraped"] is not None and now - g["scraped"] > timedelta(minutes=GOALIE_STALE_MINUTES):
            warn.append(f"{team.upper()} goalie data is from {fmt_clock_et(g['scraped'])}")
    for team, chk in checks.items():
        if chk is None:
            warn.append(f"{team.upper()} lineup not captured")
        elif chk["unmatched"] or chk["n_null"]:
            warn.append(f"{team.upper()} lineup has unresolved players")
    return warn


def format_message(kind, bet, ctx, now):
    """bet: dict of the team's signal values. ctx: {home, away, start, bankroll, goalies, checks, change_note}.
    Returns Telegram HTML text."""
    team, opp = bet["team_code"], bet["opp_team_code"]
    esc = html.escape
    where = f"vs {opp.upper()}" if bet["home"] else f"at {opp.upper()}"
    head = {
        "t10": "BET (provisional)",
        "t5_late": "BET (final signal, no earlier alert)",
        "t5_update": "BET UPDATED (final signal)",
        "t5_cancel": "BET CANCELLED (final signal)",
    }[kind]
    start_txt = fmt_clock_et(ctx["start"]) if ctx.get("start") else "time unknown"
    mins = int((ctx["start"] - now).total_seconds() // 60) if ctx.get("start") else None
    when = f"puck drop {start_txt}" + (f", in about {mins} min" if mins is not None and mins >= 0 else "")
    lines = [f"<b>{head}: {team.upper()} ML {fmt_ml(bet['moneyline'])}</b>", f"{where} - {when}"]

    model, mkt = float(bet["model_pct"]), float(bet["mlpct"])
    if kind == "t5_cancel":
        lines.append(f"No longer a bet. Model {model:.1%} vs market {mkt:.1%} "
                     f"({(model - mkt) * 100:+.1f} pts).")
    else:
        stake = float(bet["stake_fraction"])
        if ctx.get("bankroll"):
            lines.append(f"Stake ${stake * ctx['bankroll']:,.0f} ({stake:.2%} of ${ctx['bankroll']:,.0f} bank)")
        else:
            lines.append(f"Stake {stake:.2%} of bank")
        lines.append(f"Model {model:.1%} vs market {mkt:.1%} ({(model - mkt) * 100:+.1f} pts)")
        floor = min_acceptable_moneyline(model, bet["edge_threshold"])
        if floor is not None:
            lines.append(f"Still a bet at {fmt_ml(floor)} or better")
    if ctx.get("change_note"):
        lines.append("Changed: " + esc(ctx["change_note"]))

    parts = []
    for t in (ctx["home"], ctx["away"]):
        g = ctx["goalies"].get(t)
        parts.append(f"{t.upper()} {esc(g['name'])} ({goalie_label(g['status'])})" if g else f"{t.upper()} none listed")
    lines.append("Goalies: " + " | ".join(parts))
    lines.append("Skaters: " + " | ".join(esc(skater_text(t, ctx["checks"].get(t))) for t in (ctx["home"], ctx["away"])))
    warn = build_warnings(ctx["goalies"], ctx["checks"], now)
    if warn:
        lines.append("<b>Check:</b> " + esc("; ".join(warn)))
    if kind == "t10":
        lines.append("Final signal freezes at T-5; you only hear again if it changes.")
    return "\n".join(lines)


# --------------------------- Telegram ---------------------------

def send_telegram(text):
    """-> message_id. Raises on failure (after two retries)."""
    url = f"https://api.telegram.org/bot{TELEGRAM_BOT_TOKEN}/sendMessage"
    last = None
    for attempt in range(3):
        try:
            r = requests.post(url, json={"chat_id": TELEGRAM_CHAT_ID, "text": text, "parse_mode": "HTML",
                                         "disable_web_page_preview": True}, timeout=15)
            if r.status_code == 200 and r.json().get("ok"):
                return r.json()["result"]["message_id"]
            last = f"HTTP {r.status_code}: {r.text[:200]}"
        except Exception as e:  # noqa: BLE001
            # requests puts the full URL, token included, in connection-error text; keep it out of the (public) log.
            last = f"request failed: {str(e).replace(TELEGRAM_BOT_TOKEN, '***') if TELEGRAM_BOT_TOKEN else e}"
        if attempt < 2:
            import time
            time.sleep(2)
    raise RuntimeError(f"Telegram send failed: {last}")


# --------------------------- database lookups ---------------------------

def game_info(conn, game_id):
    with conn.cursor() as cur:
        cur.execute("select season, date, home_team, away_team, start_time, home_goals from games "
                    "where game_id = %s and playoff = false", (game_id,))
        row = cur.fetchone()
    if not row:
        return None
    return dict(zip(("season", "date", "home", "away", "start", "home_goals"), row))


def frozen_signals(conn, game_id):
    cols = ["team_code", "opp_team_code", "home", "moneyline", "model_pct", "mlpct", "kf", "edge_threshold",
            "stake_fraction", "bets_fire", "snapshot_type_used"]
    with conn.cursor() as cur:
        cur.execute(f"select {', '.join(cols)} from bet_signals where game_id = %s", (game_id,))
        return {r[0]: dict(zip(cols, r)) for r in cur.fetchall()}


def existing_alerts(conn, game_id):
    with conn.cursor() as cur:
        cur.execute("select team_code, stage, moneyline, goalie_player_id from bet_alerts where game_id = %s",
                    (game_id,))
        return {(r[0], r[1]): {"moneyline": r[2], "goalie_player_id": r[3]} for r in cur.fetchall()}


def goalie_info(conn, game_id, team):
    with conn.cursor() as cur:
        cur.execute("select gs.player_id, coalesce(p.player_name_display, gs.player_id), gs.snapshot_type, "
                    "gs.dfo_status, gs.scraped_at from goalie_snapshots gs "
                    "left join players p on p.player_id = gs.player_id "
                    "where gs.game_id = %s and gs.team_code = %s order by (gs.snapshot_type = 'confirmed') desc "
                    "limit 1", (game_id, team))
        row = cur.fetchone()
    if not row:
        return None
    return {"player_id": row[0], "name": row[1], "snapshot_type": row[2], "status": row[3], "scraped": row[4]}


def skater_check(conn, game_id, team):
    snap = ps.best_lineup_snapshot(conn, game_id, team)
    if snap is None:
        return None
    with conn.cursor() as cur:
        cur.execute("select count(*), count(*) filter (where pvadj is null), "
                    "coalesce(array_agg(player_name_display order by player_name_display) "
                    "filter (where pvadj is null), '{}') "
                    "from v_pregame_lineup_pvadj_players where game_id = %s and team_code = %s and snapshot_type = %s",
                    (game_id, team, snap))
        n, n_null, names = cur.fetchone()
        cur.execute("select player_name_display, reason from player_id_review_queue "
                    "where status = 'open' and team_code = %s order by player_name_display", (team,))
        unmatched = cur.fetchall()
    return {"n": n, "n_null": n_null, "null_names": list(names or []), "unmatched": unmatched}


def current_bankroll(conn, season):
    """In-year bank the dashboard sizes today's stakes off. None if it cannot be read (the alert then shows the
    stake as a percent of bank only)."""
    try:
        import nhl_generate_dashboard as dash
        bank = dash.get_season_bank(conn, season)
        return float(bank["current"]) if bank else None
    except Exception as e:  # noqa: BLE001
        conn.rollback()
        print(f"  bankroll unavailable ({e}) -- stake shown as a percent of bank")
        return None


def build_context(conn, game_id, info, bankroll):
    home, away = info["home"], info["away"]
    return {
        "home": home, "away": away, "start": info["start"], "bankroll": bankroll,
        "goalies": {t: goalie_info(conn, game_id, t) for t in (home, away)},
        "checks": {t: skater_check(conn, game_id, t) for t in (home, away)},
    }


# --------------------------- sending with an idempotency claim ---------------------------

def deliver(conn, game_id, bet, kind, ctx, now):
    """Claim the (game, team, stage) row, send, record the message id. -> True if a message was sent."""
    text = format_message(kind, bet, ctx, now)
    team = bet["team_code"]
    if DRY_RUN:
        print(f"[dry-run] would send Telegram message for {game_id} {team} stage={kind}:\n---\n{text}\n---")
        return True
    if not (TELEGRAM_BOT_TOKEN and TELEGRAM_CHAT_ID):
        raise SystemExit("TELEGRAM_BOT_TOKEN / TELEGRAM_CHAT_ID are not set -- cannot send the alert.")
    # Both goalies matter for change detection (the bet team's and the opponent's): stored as "home|away".
    gid = "|".join(str((ctx["goalies"].get(t) or {}).get("player_id")) for t in (ctx["home"], ctx["away"]))
    with conn.cursor() as cur:
        cur.execute("insert into bet_alerts (game_id, team_code, stage, moneyline, model_pct, stake_fraction, "
                    "goalie_player_id, goalie_status) values (%s, %s, %s, %s, %s, %s, %s, %s) "
                    "on conflict (game_id, team_code, stage) do nothing returning id",
                    (game_id, team, kind, int(bet["moneyline"]), float(bet["model_pct"]),
                     float(bet["stake_fraction"]), gid,
                     "|".join(goalie_label((ctx["goalies"].get(t) or {}).get("status")) for t in (ctx["home"], ctx["away"]))))
        claimed = cur.fetchone()
    conn.commit()
    if not claimed:
        print(f"  {game_id} {team} stage={kind}: already alerted -- not sending again")
        return False
    try:
        msg_id = send_telegram(text)
    except Exception:
        with conn.cursor() as cur:
            cur.execute("delete from bet_alerts where id = %s", (claimed[0],))
        conn.commit()
        raise
    with conn.cursor() as cur:
        cur.execute("update bet_alerts set telegram_message_id = %s where id = %s", (msg_id, claimed[0]))
    conn.commit()
    print(f"  {game_id} {team} stage={kind}: sent (message {msg_id})")
    return True


# --------------------------- stages ---------------------------

def live_moneylines(conn, game_id, info):
    """{team: (moneyline, vig_flag)} from the odds table if already captured, else the live DraftKings line.
    None if no line is available. Nothing is written."""
    home, away = info["home"], info["away"]
    db_home, db_away = ps.moneyline_and_vig(conn, game_id, home), ps.moneyline_and_vig(conn, game_id, away)
    if db_home[0] is not None and db_away[0] is not None:
        return {home: db_home, away: db_away}
    events = {(e["home"], e["away"]): e for e in oi.fetch_scoreboard(info["date"])}
    ev = events.get((home, away))
    if ev is None:
        print(f"  {away} @ {home}: not on ESPN's scoreboard for {info['date']}")
        return None
    if ev["final"]:
        print(f"  {away} @ {home}: already final")
        return None
    h, a = oi.fetch_draftkings_moneylines(ev["event_id"], ev["comp_id"])
    if h is None or a is None:
        print(f"  {away} @ {home}: no DraftKings line available")
        return None
    _vig, flag = oi.vig_from_moneylines(h, a)
    return {home: (h, flag), away: (a, flag)}


def run_t10(conn, game_id, now):
    info = game_info(conn, game_id)
    if info is None:
        print(f"{game_id}: not found in games (or a playoff game) -- nothing to do")
        return
    if frozen_signals(conn, game_id):
        print(f"{game_id}: signal already frozen -- the T-10 preview has nothing to add")
        return
    if info["start"] is not None and now >= info["start"]:
        print(f"{game_id}: puck drop has passed -- no alert")
        return
    ml = live_moneylines(conn, game_id, info)
    if ml is None:
        return
    rows, err = ps.build_signal_rows(conn, game_id, info["home"], info["away"], info["season"], info["date"],
                                     odds_override=ml)
    if rows is None:
        print(f"::warning title=T-10 preview could not be computed::{game_id}: {err}")
        return
    bets = [dict(zip(ps.COLUMNS, r)) for r in rows]
    for b in bets:
        print(f"  {b['team_code']}: model={float(b['model_pct']):.4f} market={float(b['mlpct']):.4f} "
              f"kf={float(b['kf']):.4f} threshold={float(b['edge_threshold']):.4f} bets_fire={b['bets_fire']}")
    firing = [b for b in bets if b["bets_fire"]]
    if not firing:
        print(f"{game_id}: no bet at T-10 -- no alert")
        return
    ctx = build_context(conn, game_id, info, current_bankroll(conn, info["season"]))
    for b in firing:
        deliver(conn, game_id, b, "t10", ctx, now)


def changes_since_alert(sig, alert, ctx):
    """Plain-language list of what moved between the T-10 alert and the frozen signal (empty if nothing material)."""
    notes = []
    old_ids = (alert["goalie_player_id"] or "").split("|")
    new_ids = [str((ctx["goalies"].get(t) or {}).get("player_id")) for t in (ctx["home"], ctx["away"])]
    if len(old_ids) == 2 and old_ids != new_ids:
        for t, o, n in zip((ctx["home"], ctx["away"]), old_ids, new_ids):
            if o != n:
                g = ctx["goalies"].get(t)
                notes.append(f"{t.upper()} goalie is now {g['name'] if g else 'unlisted'}")
    if alert["moneyline"] is not None and sig["moneyline"] is not None:
        if abs(implied_prob(sig["moneyline"]) - implied_prob(alert["moneyline"])) >= UPDATE_MIN_PROB_MOVE:
            notes.append(f"line {fmt_ml(alert['moneyline'])} -> {fmt_ml(sig['moneyline'])}")
    return notes


def run_t5(conn, game_id, now):
    info = game_info(conn, game_id)
    if info is None:
        print(f"{game_id}: not found in games (or a playoff game) -- nothing to do")
        return
    if info["start"] is not None and now > info["start"] + timedelta(minutes=STALE_MINUTES):
        print(f"{game_id}: puck dropped more than {STALE_MINUTES} min ago -- no follow-up")
        return
    sigs = frozen_signals(conn, game_id)
    if not sigs:
        print(f"{game_id}: no frozen signal yet -- nothing to follow up on")
        return
    alerts = existing_alerts(conn, game_id)
    ctx = None
    for team, sig in sigs.items():
        had_t10 = (team, "t10") in alerts
        kind, note = None, None
        if sig["bets_fire"] and not had_t10 and (team, "t5_late") not in alerts:
            kind = "t5_late"
        elif sig["bets_fire"] and had_t10 and (team, "t5_update") not in alerts:
            if ctx is None:
                ctx = build_context(conn, game_id, info, current_bankroll(conn, info["season"]))
            notes = changes_since_alert(sig, alerts[(team, "t10")], ctx)
            if notes:
                kind, note = "t5_update", "; ".join(notes)
        elif not sig["bets_fire"] and had_t10 and (team, "t5_cancel") not in alerts:
            kind = "t5_cancel"
        if kind is None:
            print(f"  {team}: no follow-up needed (bets_fire={sig['bets_fire']}, t10_alert={had_t10})")
            continue
        if ctx is None:
            ctx = build_context(conn, game_id, info, current_bankroll(conn, info["season"]))
        if kind == "t5_cancel":
            old = alerts[(team, "t10")]
            note = "; ".join(changes_since_alert(sig, old, ctx)) or "no single change; the edge fell below the threshold"
        deliver(conn, game_id, sig, kind, dict(ctx, change_note=note), now)


def main():
    game_id = clean_game_id(os.environ.get("TARGET_GAME_ID"))
    print(f"NHL bet alert -- STAGE={STAGE} -- TARGET_GAME_ID={game_id} -- DRY_RUN={DRY_RUN}")
    if STAGE not in ("t10", "t5"):
        raise SystemExit("STAGE must be 't10' or 't5'.")
    if not game_id:
        raise SystemExit("TARGET_GAME_ID is required.")
    if not os.environ.get("PGHOST"):
        print("No PGHOST set -- nothing to do.")
        return
    conn = ps.get_db_conn()
    try:
        now = datetime.now(timezone.utc)
        (run_t10 if STAGE == "t10" else run_t5)(conn, game_id, now)
    finally:
        conn.close()
    print("Done.")


if __name__ == "__main__":
    main()
