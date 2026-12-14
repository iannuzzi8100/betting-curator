import calendar
import datetime
import json
import os
import re
import time
import requests

ODDSPAPI_BASE_URL = "https://api.oddspapi.io/v4"
ODDSPAPI_CACHE_PATH = "oddspapi_cache.json"
ODDSPAPI_MONTHLY_LIMIT = 250
ODDSPAPI_MONTHLY_SOFT_BUDGET = 240  # Keep a 10-request safety buffer under the 250 free monthly cap
ODDSPAPI_MARKETS_TTL_DAYS = 21
ODDSPAPI_FIXTURES_TTL_HOURS = 18.0
ODDSPAPI_ODDS_COOLDOWN_HOURS = 3.0
ODDSPAPI_PRETIP_COOLDOWN_HOURS = 0.75  # 45 min during 6:00-7:15 PM EST pre-tipoff window

SUPPORTED_SPORT_IDS = {10, 11, 14, 15}  # Soccer, Basketball, American Football, Ice Hockey

# Priority order for /v4/odds-by-tournaments batches (max 5 tournamentIds per request)
TOURNAMENT_PRIORITY = {
    "NBA": 100,
    "NHL": 95,
    "NCAAM": 90,
    "NFL": 88,
    "CFB": 85,
    "EPL": 80,
    "UCL": 78,
    "UEL": 70,
    "LALIGA": 68,
    "SERIEA": 65,
    "BUNDESLIGA": 62,
    "LIGUE1": 60,
}

# Known OddsPapi tournamentIds (confirmed from OddsPapi v4 docs; slug matching below acts as dynamic fallback)
KNOWN_TOURNAMENT_TO_SPORT = {
    (11, 132): ("basketball_nba", "NBA"),
    (11, 648): ("basketball_ncaab", "NCAAM"),
    (15, 234): ("icehockey_nhl", "NHL"),
    (14, 31): ("americanfootball_nfl", "NFL"),
    (14, 27653): ("americanfootball_ncaaf", "CFB"),
    (10, 17): ("soccer_epl", "EPL"),
    (10, 7): ("soccer_uefa_champs_league", "UCL"),
    (10, 679): ("soccer_uefa_europa_league", "UEL"),
    (10, 8): ("soccer_spain_la_liga", "LALIGA"),
    (10, 23): ("soccer_italy_serie_a", "SERIEA"),
    (10, 35): ("soccer_germany_bundesliga", "BUNDESLIGA"),
    (10, 34): ("soccer_france_ligue_one", "LIGUE1"),
}

# Fallback core moneyline IDs if /v4/markets has not been loaded yet
FALLBACK_MONEYLINE_MARKETS = {
    "101": ["h2h", 0.0, {"101": "home", "102": "draw", "103": "away"}],
    "111": ["h2h", 0.0, {"111": "home", "112": "away"}],
    "141": ["h2h", 0.0, {"141": "home", "142": "away"}],
    "151": ["h2h", 0.0, {"151": "home", "152": "away"}],
}

ODDS_API_PROP_TO_ESPN = {
    "player_points": "Total Points",
    "player_rebounds": "Total Rebounds",
    "player_assists": "Total Assists",
    "player_threes": "Total 3-Point Field Goals",
    "player_points_rebounds_assists": "Total Pts, Reb, & Ast",
    "player_shots_on_goal": "Total Shots on Goal",
    "player_pass_yds": "Total Passing Yards",
    "player_rush_yds": "Total Rushing Yards",
    "player_reception_yds": "Total Receiving Yards",
    "player_receptions": "Total Receptions",
    "player_pass_tds": "Total Passing Touchdowns",
}

_LAST_CALL_TS = {}


def format_oddspapi_player_name(raw_name):
    """Converts OddsPapi 'Last, First' playerName into 'First Last'."""
    s = str(raw_name or "").strip()
    if not s:
        return ""
    if "," in s:
        parts = [p.strip() for p in s.split(",", 1)]
        if parts[0] and parts[1]:
            return f"{parts[1]} {parts[0]}".strip()
    return s


def norm_player_key(name):
    """Canonical lowercase alphanumeric player key matching scraper._norm_player_key."""
    s = format_oddspapi_player_name(name).lower()
    s = re.sub(r"\b(jr|sr|ii|iii|iv|v)\b\.?", "", s)
    return " ".join(re.findall(r"[a-z0-9]+", s))


def decimal_to_american(dec):
    """Converts decimal odds (>1.0) into integer American odds."""
    try:
        d = float(dec)
    except Exception:
        return None
    if d <= 1.01 or d > 200.0:
        return None
    if d >= 2.0:
        return int(round((d - 1.0) * 100.0))
    return int(round(-100.0 / (d - 1.0)))


def parse_oddspapi_price(quote):
    """Returns (american_int, decimal_float) from an active OddsPapi player price object, or (None, None)."""
    if not isinstance(quote, dict):
        return None, None
    # OddsPapi note: pre-game quotes can carry active=None alongside valid prices; only False means suspended.
    if quote.get("active") is False:
        return None, None
    dec = None
    try:
        if quote.get("price") is not None:
            dec = float(quote["price"])
    except Exception:
        dec = None
    if dec is not None and (dec <= 1.01 or dec > 200.0):
        dec = None

    am = None
    raw_am = quote.get("priceAmerican")
    if raw_am is not None and str(raw_am).strip() != "":
        try:
            s = str(raw_am).strip().upper()
            am = 100 if s == "EVEN" else int(float(s.replace("+", "")))
        except Exception:
            am = None
    if am is None and dec is not None:
        am = decimal_to_american(dec)
    if dec is None and am is not None:
        dec = (1.0 + 100.0 / abs(am)) if am < 0 else (1.0 + am / 100.0)
    if am is None or dec is None:
        return None, None
    return am, dec


def map_oddspapi_fixture_to_sport(fx):
    """Maps an OddsPapi fixture dict to (sport_key, sport_lbl) or (None, None)."""
    try:
        sid = int(fx.get("sportId") or 0)
    except Exception:
        return None, None
    if sid not in SUPPORTED_SPORT_IDS:
        return None, None
    try:
        tid = int(fx.get("tournamentId") or 0)
    except Exception:
        tid = 0
    if (sid, tid) in KNOWN_TOURNAMENT_TO_SPORT:
        return KNOWN_TOURNAMENT_TO_SPORT[(sid, tid)]

    tslug = str(fx.get("tournamentSlug") or "").lower().strip()
    tname = str(fx.get("tournamentName") or "").lower().strip()
    cslug = str(fx.get("categorySlug") or "").lower().strip()

    if sid == 11:
        if tslug == "nba" or tname == "nba":
            return "basketball_nba", "NBA"
        if ("ncaa" in tslug or "ncaa" in tname) and "women" not in tslug and "women" not in tname and "wncaa" not in tslug:
            return "basketball_ncaab", "NCAAM"
    elif sid == 15:
        if tslug == "nhl" or tname == "nhl":
            return "icehockey_nhl", "NHL"
    elif sid == 14:
        if tslug == "nfl" or tname == "nfl":
            return "americanfootball_nfl", "NFL"
        if "ncaa" in tslug or "ncaa" in tname:
            return "americanfootball_ncaaf", "CFB"
    elif sid == 10:
        if cslug == "england" and ("premier-league" in tslug or tname == "premier league"):
            return "soccer_epl", "EPL"
        if ("champions-league" in tslug or "uefa champions league" in tname) and "women" not in tslug and "youth" not in tslug and cslug in ("europe", "international-clubs", "international", "uefa", ""):
            return "soccer_uefa_champs_league", "UCL"
        if ("europa-league" in tslug or "uefa europa league" in tname) and "conference" not in tslug and "conference" not in tname and "women" not in tslug and cslug in ("europe", "international-clubs", "international", "uefa", ""):
            return "soccer_uefa_europa_league", "UEL"
        if cslug == "spain" and ("laliga" in tslug.replace("-", "") or "la liga" in tname) and "2" not in tslug and "hypermotion" not in tslug and "women" not in tslug:
            return "soccer_spain_la_liga", "LALIGA"
        if cslug == "italy" and ("serie-a" in tslug or tname == "serie a") and "women" not in tslug and "b" not in tslug.split("-"):
            return "soccer_italy_serie_a", "SERIEA"
        if cslug == "germany" and (tslug == "bundesliga" or tname == "bundesliga") and "2" not in tslug and "women" not in tslug:
            return "soccer_germany_bundesliga", "BUNDESLIGA"
        if cslug == "france" and ("ligue-1" in tslug or tname == "ligue 1") and "women" not in tslug:
            return "soccer_france_ligue_one", "LIGUE1"
    return None, None


def _canonical_outcome_side(outcome_name, kind):
    """Maps an OddsPapi outcomeName into a canonical side token."""
    raw = str(outcome_name or "").strip().lower()
    if kind in ("totals", "totals_h1") or kind.startswith("player_"):
        if raw == "over" or raw.startswith("over "):
            return "Over"
        if raw == "under" or raw.startswith("under "):
            return "Under"
        return None
    if kind == "h2h":
        if raw in ("1", "home"):
            return "home"
        if raw in ("2", "away"):
            return "away"
        if raw in ("x", "draw"):
            return "draw"
        return None
    if kind in ("spreads", "spreads_h1"):
        if raw in ("1", "home") or raw.startswith("1 ") or raw.startswith("1("):
            return "home"
        if raw in ("2", "away") or raw.startswith("2 ") or raw.startswith("2("):
            return "away"
        return None
    return None


def _classify_player_prop_market(sport_id, mname_l):
    """Maps an OddsPapi 2-sided Over/Under player prop market name to our canonical Odds API prop key."""
    # Reject alternate period / non-OU / specialty props
    if any(bad in mname_l for bad in ("1st", "2nd", "3rd", "4th", "first", "second", "third", "fourth", "quarter", "half", "period", "exact", "double double", "triple double", "milestone", "alternate")):
        return None
    if sport_id == 11:
        has_pts = "point" in mname_l
        has_reb = "rebound" in mname_l
        has_ast = "assist" in mname_l
        if has_pts and has_reb and has_ast:
            return "player_points_rebounds_assists"
        if any(tok in mname_l for tok in ("three", "3-point", "3 point", "3pm", "3pt", "threes")):
            return "player_threes"
        if has_pts and not has_reb and not has_ast and "steal" not in mname_l and "block" not in mname_l:
            return "player_points"
        if has_reb and not has_pts and not has_ast:
            return "player_rebounds"
        if has_ast and not has_pts and not has_reb:
            return "player_assists"
    elif sport_id == 15:
        if "shot" in mname_l and "block" not in mname_l:
            return "player_shots_on_goal"
        if "point" in mname_l and "power" not in mname_l:
            return "player_points"
        if "assist" in mname_l and "power" not in mname_l:
            return "player_assists"
    elif sport_id == 14:
        has_pass = "pass" in mname_l
        has_rush = "rush" in mname_l
        has_rec = "receiv" in mname_l
        if has_pass and "yard" in mname_l and not has_rush:
            return "player_pass_yds"
        if has_rush and "yard" in mname_l and not has_rec and not has_pass:
            return "player_rush_yds"
        if has_rec and "yard" in mname_l and not has_rush:
            return "player_reception_yds"
        if ("reception" in mname_l or "catches" in mname_l) and "yard" not in mname_l and "longest" not in mname_l:
            return "player_receptions"
        if has_rush and "attempt" in mname_l:
            return "player_rush_attempts"
        if (has_pass and ("touchdown" in mname_l or "td" in mname_l)) or "td pass" in mname_l:
            return "player_pass_tds"
    return None


def build_compact_market_catalog(raw_markets):
    """
    Filters OddsPapi's ~33k /v4/markets catalog down to a compact dict (~100-200 KB) of ONLY
    the full-game ML/Spread/Total, 1H Spread/Total, and 2-sided O/U Player Prop market IDs we score.
    Format: { str(marketId): [kind, handicap_or_None, {str(outcomeId): canonical_side}] }
    """
    compact = dict(FALLBACK_MONEYLINE_MARKETS)
    for m in raw_markets or []:
        try:
            sid = int(m.get("sportId") or 0)
            mid = str(int(m.get("marketId")))
        except Exception:
            continue
        if sid not in SUPPORTED_SPORT_IDS:
            continue

        m_len = int(m.get("marketLength") or len(m.get("outcomes") or []))
        is_prop = bool(m.get("playerProp"))
        period = str(m.get("period") or "").strip().lower()
        mtype = str(m.get("marketType") or "").strip().lower()
        mname = str(m.get("marketName") or "").strip()
        mname_l = mname.lower()
        hcap = m.get("handicap")
        try:
            hcap_f = float(hcap) if hcap is not None else None
        except Exception:
            hcap_f = None
        outs = m.get("outcomes") or []

        kind = None
        if not is_prop:
            # 1. Full-game Moneyline (Soccer 3-way 1X2 on fulltime; US 2-way Winner on result incl. OT)
            if sid == 10 and m_len == 3 and period == "fulltime" and (mtype == "1x2" or "full time result" in mname_l):
                kind = "h2h"
            elif sid in (11, 14, 15) and m_len == 2 and period == "result" and mname_l.startswith("winner"):
                kind = "h2h"
            # 2. Full-game Spread & 1H Spread (US sports)
            elif sid in (11, 14, 15) and m_len == 2 and hcap_f is not None and (
                mtype in ("handicap", "spread", "asian_handicap") or "handicap" in mname_l or "spread" in mname_l
            ):
                if not any(b in mname_l for b in ("team", "home", "away", "participant", "quarter", "period", "second half", "2nd half", "3rd", "4th", "player", "card", "corner", "shot")):
                    if period == "result" and not any(b in mname_l for b in ("first half", "1st half", "half")):
                        kind = "spreads"
                    elif sid in (11, 14) and period == "p1+p2":
                        kind = "spreads_h1"
            # 3. Full-game Total & 1H Total
            elif m_len == 2 and hcap_f is not None and hcap_f > 0 and (
                mtype in ("totals", "total", "over_under") or "over under" in mname_l or "total" in mname_l
            ):
                bad_tot = (
                    "team", "home", "away", "participant", "quarter", "period", "second half", "2nd half", "3rd", "4th",
                    "player", "corner", "card", "booking", "shot", "foul", "offside", "touchdown", "td",
                    "goalscorer", "penalty", "penalties", "throw", "yellow", "red", "odd", "even", "both teams",
                    "exact", "race", "winning margin", "three", "3-point", "rebound", "assist", "sack", "interception",
                )
                if not any(b in mname_l for b in bad_tot):
                    req_p = "fulltime" if sid == 10 else "result"
                    if period == req_p and not any(b in mname_l for b in ("first half", "1st half", "half", "overtime")):
                        # Note: "(incl. overtime)" has "overtime" in name, allow it on US result period!
                        kind = "totals"
                    elif period == req_p and sid in (11, 14, 15) and not any(b in mname_l for b in ("first half", "1st half", "half")) and (
                        "overtime" not in mname_l or "incl. overtime" in mname_l or "incl overtime" in mname_l
                    ):
                        kind = "totals"
                    elif sid in (11, 14) and period == "p1+p2":
                        kind = "totals_h1"
        else:
            # 4. Two-sided Over/Under Player Props (exclude one-sided threshold ladders like "60+")
            if m_len == 2 and hcap_f is not None and hcap_f > 0 and period in ("result", "fulltime", "fulltime+overtime", ""):
                kind = _classify_player_prop_market(sid, mname_l)

        if not kind:
            continue

        out_map = {}
        for o in outs:
            try:
                oid = str(int(o.get("outcomeId")))
            except Exception:
                continue
            side = _canonical_outcome_side(o.get("outcomeName"), kind)
            if side:
                out_map[oid] = side

        if kind == "h2h":
            req_sides = {"home", "draw", "away"} if sid == 10 else {"home", "away"}
            if not req_sides.issubset(set(out_map.values())):
                continue
        elif kind in ("spreads", "spreads_h1"):
            if set(out_map.values()) != {"home", "away"}:
                continue
        else:
            if set(out_map.values()) != {"Over", "Under"}:
                continue

        compact[mid] = [kind, hcap_f, out_map]
    return compact


def _load_cache(cache_path=ODDSPAPI_CACHE_PATH):
    try:
        if os.path.exists(cache_path):
            with open(cache_path, "r", encoding="utf-8") as f:
                data = json.load(f)
                if isinstance(data, dict):
                    return data
    except Exception:
        pass
    return {}


def _save_cache(cache, cache_path=ODDSPAPI_CACHE_PATH):
    try:
        with open(cache_path, "w", encoding="utf-8") as f:
            json.dump(cache, f, separators=(",", ":"))
    except Exception:
        pass


def _oddspapi_get(path, params, api_key, cache, timeout=30):
    """
    Rate-limited OddsPapi v4 GET helper.
    - Passes apiKey as query parameter (never header).
    - Respects per-endpoint cooldowns (/fixtures >= 2.1s, others >= 1.1s).
    - Retries temporary 429 RATE_LIMITED using retryMs, stops immediately on REQUEST_LIMIT_EXCEEDED or 401/403.
    Returns (status_code, json_data_or_None, error_message).
    """
    min_gap = 2.1 if path == "fixtures" else 1.1
    last_ts = _LAST_CALL_TS.get(path, 0.0)
    wait = min_gap - (time.time() - last_ts)
    if wait > 0:
        time.sleep(wait)

    query = dict(params or {})
    query["apiKey"] = api_key
    url = f"{ODDSPAPI_BASE_URL}/{path}"

    for attempt in range(4):
        _LAST_CALL_TS[path] = time.time()
        try:
            resp = requests.get(url, params=query, timeout=timeout)
        except Exception as exc:
            return 0, None, f"OddsPapi /{path} network error: {exc}"

        sc = resp.status_code
        if sc == 200:
            cache["requests_used"] = int(cache.get("requests_used", 0)) + 1
            cache["daily_requests_used"] = int(cache.get("daily_requests_used", 0)) + 1
            try:
                return 200, resp.json(), ""
            except Exception as exc:
                return 200, None, f"OddsPapi /{path} JSON decode error: {exc}"

        if sc == 404:
            cache["requests_used"] = int(cache.get("requests_used", 0)) + 1
            cache["daily_requests_used"] = int(cache.get("daily_requests_used", 0)) + 1
            return 404, None, ""

        body_txt = str(getattr(resp, "text", "") or "")
        body_json = {}
        try:
            body_json = resp.json() if body_txt else {}
        except Exception:
            body_json = {}
        err_obj = body_json.get("error", body_json) if isinstance(body_json, dict) else {}
        err_code = str(err_obj.get("code") or "").upper()
        err_msg = str(err_obj.get("message") or body_txt[:140])

        if sc == 429:
            if "LIMIT_EXCEEDED" in err_code or "QUOTA" in err_code or "MONTHLY" in err_msg.lower():
                cache["requests_used"] = ODDSPAPI_MONTHLY_LIMIT
                return 429, None, f"OddsPapi /{path} HTTP 429 ({err_code or 'REQUEST_LIMIT_EXCEEDED'}): {err_msg}"
            retry_ms = err_obj.get("retryMs") or (1800 * (attempt + 1))
            try:
                sleep_s = min(12.0, max(1.0, float(retry_ms) / 1000.0 + 0.4))
            except Exception:
                sleep_s = 2.5
            time.sleep(sleep_s)
            continue

        if sc >= 500 and attempt < 2:
            time.sleep(2.0)
            continue

        return sc, None, f"OddsPapi /{path} HTTP {sc}: {err_msg[:160]}"

    return 429, None, f"OddsPapi /{path} HTTP 429: rate limit persisted after retries"


def _extract_book_markets_from_oddspapi(book_obj, home_team, away_team, market_catalog):
    """
    Parses one OddsPapi bookmaker object (`bookmakerOdds[slug]`) into:
      - bulk_markets: [{"key": "h2h"|"spreads"|"totals", "outcomes": [...]}]
      - prop_markets: [{"key": "spreads_h1"|"totals_h1"|"player_*", "outcomes": [...]}]
      - hr_props_extracted: list of (espn_pname, pkey, rec_dict)
    Selects the single most balanced 2-sided rung for spreads, totals, 1H, and each player prop
    so downstream Hard Rock Bet overlay and Pinnacle +EV/Stale-Line scoring receive true main lines.
    """
    if not isinstance(book_obj, dict) or book_obj.get("suspended") is True:
        return [], [], []
    markets_dict = book_obj.get("markets") or {}
    if not isinstance(markets_dict, dict):
        return [], [], []

    h2h_outcomes = []
    # Ladder collectors: list of (balance_diff, main_tiebreak, line_pt, outcome_pair)
    ladder_game = {"spreads": [], "totals": [], "spreads_h1": [], "totals_h1": []}
    # Prop ladder collector: (prop_key, player_display, pkey) -> list of (balance_diff, main_tiebreak, line_pt, over_am, under_am)
    ladder_props = {}

    for mid_str, m_obj in markets_dict.items():
        if not isinstance(m_obj, dict) or m_obj.get("marketActive") is False:
            continue
        meta = market_catalog.get(str(mid_str))
        if not meta:
            continue
        kind, hcap_f, out_map = meta
        outcomes_dict = m_obj.get("outcomes") or {}
        if not isinstance(outcomes_dict, dict):
            continue

        if kind == "h2h":
            parsed = {}
            for oid_str, o_obj in outcomes_dict.items():
                side = out_map.get(str(oid_str))
                if not side or not isinstance(o_obj, dict):
                    continue
                q = (o_obj.get("players") or {}).get("0")
                am, _dec = parse_oddspapi_price(q)
                if am is not None:
                    parsed[side] = am
            if "home" in parsed and "away" in parsed:
                outs_list = [
                    {"name": home_team, "price": parsed["home"]},
                    {"name": away_team, "price": parsed["away"]},
                ]
                if "draw" in parsed:
                    outs_list.append({"name": "Draw", "price": parsed["draw"]})
                # Keep first complete h2h found (prefer 3-way if present on soccer)
                if not h2h_outcomes or len(outs_list) > len(h2h_outcomes):
                    h2h_outcomes = outs_list

        elif kind in ("spreads", "spreads_h1"):
            if hcap_f is None:
                continue
            sides = {}
            main_flags = 0
            for oid_str, o_obj in outcomes_dict.items():
                side = out_map.get(str(oid_str))
                if not side or not isinstance(o_obj, dict):
                    continue
                q = (o_obj.get("players") or {}).get("0")
                am, dec = parse_oddspapi_price(q)
                if am is not None and dec is not None:
                    sides[side] = (am, dec)
                    if q.get("mainLine") is True:
                        main_flags += 1
            if "home" in sides and "away" in sides:
                h_am, h_dec = sides["home"]
                a_am, a_dec = sides["away"]
                bal = abs(h_dec - a_dec)
                # Prefer true balanced rung; use mainLine only as tiebreaker
                rank_key = (round(bal, 2), 0 if main_flags >= 1 else 1, bal)
                ladder_game[kind].append((
                    rank_key,
                    hcap_f,
                    [
                        {"name": home_team, "point": hcap_f, "price": h_am},
                        {"name": away_team, "point": -hcap_f, "price": a_am},
                    ],
                ))

        elif kind in ("totals", "totals_h1"):
            if hcap_f is None:
                continue
            sides = {}
            main_flags = 0
            for oid_str, o_obj in outcomes_dict.items():
                side = out_map.get(str(oid_str))
                if not side or not isinstance(o_obj, dict):
                    continue
                q = (o_obj.get("players") or {}).get("0")
                am, dec = parse_oddspapi_price(q)
                if am is not None and dec is not None:
                    sides[side] = (am, dec)
                    if q.get("mainLine") is True:
                        main_flags += 1
            if "Over" in sides and "Under" in sides:
                o_am, o_dec = sides["Over"]
                u_am, u_dec = sides["Under"]
                bal = abs(o_dec - u_dec)
                rank_key = (round(bal, 2), 0 if main_flags >= 1 else 1, bal)
                ladder_game[kind].append((
                    rank_key,
                    hcap_f,
                    [
                        {"name": "Over", "point": hcap_f, "price": o_am},
                        {"name": "Under", "point": hcap_f, "price": u_am},
                    ],
                ))

        elif kind.startswith("player_"):
            if hcap_f is None:
                continue
            # Collect per-player quotes across Over/Under outcomes for this marketId/handicap
            per_player = {}
            for oid_str, o_obj in outcomes_dict.items():
                side = out_map.get(str(oid_str))
                if side not in ("Over", "Under") or not isinstance(o_obj, dict):
                    continue
                players_map = o_obj.get("players") or {}
                if not isinstance(players_map, dict):
                    continue
                for pid_str, q in players_map.items():
                    if str(pid_str) == "0" or not isinstance(q, dict):
                        continue
                    pname_disp = format_oddspapi_player_name(q.get("playerName"))
                    pkey = norm_player_key(pname_disp)
                    if not pkey:
                        continue
                    am, dec = parse_oddspapi_price(q)
                    if am is None or dec is None:
                        continue
                    slot = per_player.setdefault(pkey, {"disp": pname_disp, "main": 0})
                    slot[side] = (am, dec)
                    if q.get("mainLine") is True:
                        slot["main"] += 1

            for pkey, slot in per_player.items():
                if "Over" in slot and "Under" in slot:
                    o_am, o_dec = slot["Over"]
                    u_am, u_dec = slot["Under"]
                    bal = abs(o_dec - u_dec)
                    rank_key = (round(bal, 2), 0 if slot["main"] >= 1 else 1, bal)
                    ladder_props.setdefault((kind, pkey), []).append(
                        (rank_key, slot["disp"], hcap_f, o_am, u_am)
                    )

    bulk_markets = []
    if h2h_outcomes:
        bulk_markets.append({"key": "h2h", "outcomes": h2h_outcomes})
    for mk in ("spreads", "totals"):
        if ladder_game[mk]:
            ladder_game[mk].sort(key=lambda x: x[0])
            bulk_markets.append({"key": mk, "outcomes": ladder_game[mk][0][2]})
            # Preserve full live alternate line ladder (rungs) for playoff/bowl/championship adjusted-line finder
            if len(ladder_game[mk]) > 1:
                bulk_markets.append({
                    "key": f"alt_{mk}",
                    "rungs": [rung[2] for rung in ladder_game[mk][:25]],
                })

    prop_markets = []
    for mk in ("spreads_h1", "totals_h1"):
        if ladder_game[mk]:
            ladder_game[mk].sort(key=lambda x: x[0])
            prop_markets.append({"key": mk, "outcomes": ladder_game[mk][0][2]})

    props_by_kind = {}
    hr_props_extracted = []
    for (pkind, pkey), rungs in ladder_props.items():
        rungs.sort(key=lambda x: x[0])
        _rk, disp_name, pt, o_am, u_am = rungs[0]
        props_by_kind.setdefault(pkind, []).extend([
            {"description": disp_name, "name": "Over", "point": pt, "price": o_am},
            {"description": disp_name, "name": "Under", "point": pt, "price": u_am},
        ])
        espn_pname = ODDS_API_PROP_TO_ESPN.get(pkind)
        if espn_pname:
            hr_props_extracted.append((
                espn_pname,
                pkey,
                {"over_line": pt, "over_odds": o_am, "under_line": pt, "under_odds": u_am},
            ))

    for pkind, p_outs in props_by_kind.items():
        prop_markets.append({"key": pkind, "outcomes": p_outs})

    return bulk_markets, prop_markets, hr_props_extracted


def _normalize_tournaments_payload(payload):
    """Normalizes /v4/odds-by-tournaments response (list or dict) into {fixtureId: fixture_obj}."""
    out = {}
    if isinstance(payload, list):
        for item in payload:
            if isinstance(item, dict) and item.get("fixtureId"):
                out[str(item["fixtureId"])] = item
    elif isinstance(payload, dict):
        if payload.get("fixtureId"):
            out[str(payload["fixtureId"])] = payload
        else:
            for k, v in payload.items():
                if isinstance(v, dict):
                    fid = str(v.get("fixtureId") or k)
                    out[fid] = v
    return out


def _rebuild_from_cached_snapshot(snapshot, now_utc, extract_hrb_entry_fn, format_slot_fn):
    """Rebuilds (hrb_game_map, hrb_prop_map, bulk_cache, prop_event_cache) from a slim cached snapshot."""
    hrb_game_map = {}
    hrb_prop_map = {}
    bulk_cache = []
    prop_event_cache = []
    if not isinstance(snapshot, dict):
        return hrb_game_map, hrb_prop_map, bulk_cache, prop_event_cache

    est_today_str = now_utc.astimezone(datetime.timezone(datetime.timedelta(hours=-5))).strftime("%Y-%m-%d")
    cutoff_past = now_utc - datetime.timedelta(minutes=10)

    for entry in snapshot.get("bulk_cache") or []:
        if not isinstance(entry, list) or len(entry) != 3:
            continue
        sport_key, sport_lbl, games = entry
        live_games = []
        for g in games or []:
            commence = g.get("commence_time", "")
            try:
                c_dt = datetime.datetime.fromisoformat(str(commence).replace("Z", "+00:00"))
                if c_dt < cutoff_past:
                    continue
            except Exception:
                pass
            live_games.append(g)
            hr_book = next((b for b in (g.get("bookmakers") or []) if b.get("key") == "hardrockbet"), None)
            if hr_book:
                hrb_game_map.setdefault(sport_lbl, []).append(extract_hrb_entry_fn(g, hr_book))
        if live_games:
            bulk_cache.append((sport_key, sport_lbl, live_games))

    for row in snapshot.get("prop_event_cache") or []:
        if not isinstance(row, list) or len(row) != 6:
            continue
        sport_key, sport_lbl, ev_id, away, home, p_info = row
        commence = p_info.get("commence_time", "")
        is_today_est = False
        try:
            c_dt = datetime.datetime.fromisoformat(str(commence).replace("Z", "+00:00"))
            if c_dt < cutoff_past:
                continue
            is_today_est = (
                c_dt.astimezone(datetime.timezone(datetime.timedelta(hours=-5))).strftime("%Y-%m-%d") == est_today_str
            )
        except Exception:
            pass
        slot_tag, time_est_str = format_slot_fn(commence)
        prop_event_cache.append((
            sport_key, sport_lbl, ev_id, away, home, slot_tag, time_est_str, is_today_est,
            {"bookmakers": p_info.get("bookmakers") or []},
        ))

    for row in snapshot.get("hrb_props") or []:
        if isinstance(row, list) and len(row) == 4:
            sport_lbl, pkey, espn_pname, rec = row
            hrb_prop_map[(sport_lbl, pkey, espn_pname)] = rec

    return hrb_game_map, hrb_prop_map, bulk_cache, prop_event_cache


def fetch_oddspapi_bulk_and_prop_overlay(
    api_key,
    now_utc,
    cutoff_utc,
    est_today_str,
    extract_hrb_entry_fn,
    format_slot_fn,
    cache_path=ODDSPAPI_CACHE_PATH,
):
    """
    Quota-governed OddsPapi v4 fallback provider.
    Uses /v4/markets (cached 21 days = 1 req/mo), /v4/fixtures (cached 18h = 1 req/day), and
    /v4/odds-by-tournaments (2 req/refresh for Hard Rock Bet + Pinnacle across up to 5 active leagues)
    so the 250-request/month free plan covers every game + 1H + player props for the entire month.

    Returns (hrb_game_map, hrb_prop_map, bulk_cache, prop_event_cache, meta_dict, fetch_errors).
    """
    hrb_game_map = {}
    hrb_prop_map = {}
    bulk_cache = []
    prop_event_cache = []
    fetch_errors = []

    cache = _load_cache(cache_path)
    month_key = now_utc.strftime("%Y-%m")
    if cache.get("month") != month_key:
        cache["month"] = month_key
        cache["requests_used"] = 0
        cache["daily_date"] = est_today_str
        cache["daily_requests_used"] = 0
    if cache.get("daily_date") != est_today_str:
        cache["daily_date"] = est_today_str
        cache["daily_requests_used"] = 0

    requests_used = int(cache.get("requests_used", 0))
    daily_used = int(cache.get("daily_requests_used", 0))
    rem_month = max(0, ODDSPAPI_MONTHLY_SOFT_BUDGET - requests_used)
    days_in_month = calendar.monthrange(now_utc.year, now_utc.month)[1]
    days_left = max(1, days_in_month - now_utc.day + 1)
    daily_cap = min(rem_month, max(4, min(10, int(rem_month / days_left) + 1))) if rem_month > 0 else 0

    # Determine EST hour for pre-tipoff priority window (6:00 PM - 7:15 PM EST)
    now_est = now_utc.astimezone(datetime.timezone(datetime.timedelta(hours=-5)))
    est_hr_dec = now_est.hour + now_est.minute / 60.0
    in_pretip_window = 18.0 <= est_hr_dec <= 19.25
    cooldown_hrs = ODDSPAPI_PRETIP_COOLDOWN_HOURS if in_pretip_window else ODDSPAPI_ODDS_COOLDOWN_HOURS

    # Check if we should reuse cached live OddsPapi snapshot (anti-burn guard)
    cached_snap = cache.get("cached_snapshot")
    last_fetch_iso = cache.get("last_odds_fetch_utc")
    snap_age_hrs = None
    if cached_snap and last_fetch_iso:
        try:
            lf_dt = datetime.datetime.fromisoformat(str(last_fetch_iso).replace("Z", "+00:00"))
            snap_age_hrs = (now_utc - lf_dt).total_seconds() / 3600.0
        except Exception:
            snap_age_hrs = None

    # Reserve 2 requests of the daily cap for the golden 6:00-7:15 PM EST pre-tipoff refresh on tight-budget days
    pretip_reserve = 2 if (15.5 <= est_hr_dec < 18.0 and daily_cap <= 8) else 0
    effective_daily_remaining = max(0, daily_cap - daily_used - pretip_reserve)

    meta = {
        "provider": "oddspapi",
        "requests_used": requests_used,
        "monthly_limit": ODDSPAPI_MONTHLY_LIMIT,
        "remaining_requests": max(0, ODDSPAPI_MONTHLY_LIMIT - requests_used),
        "daily_used": daily_used,
        "daily_cap": daily_cap,
        "cached": False,
        "pinnacle_slug": cache.get("pinnacle_slug", "pinnacle"),
    }

    if not api_key:
        return hrb_game_map, hrb_prop_map, bulk_cache, prop_event_cache, meta, fetch_errors

    if (
        cached_snap
        and cache.get("cached_snapshot_date") == est_today_str
        and snap_age_hrs is not None
        and (snap_age_hrs < cooldown_hrs or effective_daily_remaining < 2 or rem_month < 2)
    ):
        hrb_game_map, hrb_prop_map, bulk_cache, prop_event_cache = _rebuild_from_cached_snapshot(
            cached_snap, now_utc, extract_hrb_entry_fn, format_slot_fn
        )
        meta["cached"] = True
        meta["cache_age_min"] = int(round(snap_age_hrs * 60.0))
        return hrb_game_map, hrb_prop_map, bulk_cache, prop_event_cache, meta, fetch_errors

    if rem_month < 2:
        err_msg = f"- [ODDSPAPI] Monthly soft budget reached ({requests_used}/{ODDSPAPI_MONTHLY_LIMIT} req used)"
        print(err_msg)
        fetch_errors.append(err_msg)
        if cached_snap and cache.get("cached_snapshot_date") == est_today_str:
            hrb_game_map, hrb_prop_map, bulk_cache, prop_event_cache = _rebuild_from_cached_snapshot(
                cached_snap, now_utc, extract_hrb_entry_fn, format_slot_fn
            )
            meta["cached"] = True
        return hrb_game_map, hrb_prop_map, bulk_cache, prop_event_cache, meta, fetch_errors

    # Step 1: Ensure compact market catalog is cached (1 request every 21 days)
    market_catalog = cache.get("markets")
    markets_ts = cache.get("markets_updated_utc")
    need_markets = not isinstance(market_catalog, dict) or len(market_catalog) < 20
    if not need_markets and markets_ts:
        try:
            m_dt = datetime.datetime.fromisoformat(str(markets_ts).replace("Z", "+00:00"))
            if (now_utc - m_dt).days >= ODDSPAPI_MARKETS_TTL_DAYS:
                need_markets = True
        except Exception:
            need_markets = True

    if need_markets:
        sc, raw_mkts, err = _oddspapi_get("markets", {"language": "en"}, api_key, cache, timeout=45)
        if sc == 200 and isinstance(raw_mkts, list):
            market_catalog = build_compact_market_catalog(raw_mkts)
            cache["markets"] = market_catalog
            cache["markets_updated_utc"] = now_utc.isoformat()
        else:
            if err:
                print(f"- [ODDSPAPI] {err}")
                fetch_errors.append(f"- [ODDSPAPI] {err}")
            if not isinstance(market_catalog, dict) or not market_catalog:
                market_catalog = dict(FALLBACK_MONEYLINE_MARKETS)
            if sc in (401, 403, 429):
                _save_cache(cache, cache_path)
                meta["requests_used"] = int(cache.get("requests_used", 0))
                meta["remaining_requests"] = max(0, ODDSPAPI_MONTHLY_LIMIT - meta["requests_used"])
                return hrb_game_map, hrb_prop_map, bulk_cache, prop_event_cache, meta, fetch_errors

    # Step 2: Ensure today's upcoming fixtures are cached (1 request every 18 hours across ALL sports!)
    fixtures_map = cache.get("fixtures_map")
    fixtures_ts = cache.get("fixtures_updated_utc")
    need_fixtures = not isinstance(fixtures_map, dict) or cache.get("fixtures_date") != est_today_str
    if not need_fixtures and fixtures_ts:
        try:
            f_dt = datetime.datetime.fromisoformat(str(fixtures_ts).replace("Z", "+00:00"))
            if (now_utc - f_dt).total_seconds() / 3600.0 >= ODDSPAPI_FIXTURES_TTL_HOURS:
                need_fixtures = True
        except Exception:
            need_fixtures = True

    if need_fixtures:
        from_iso = now_utc.strftime("%Y-%m-%dT%H:%M:%SZ")
        to_iso = min(cutoff_utc, now_utc + datetime.timedelta(hours=40)).strftime("%Y-%m-%dT%H:%M:%SZ")
        sc, raw_fx, err = _oddspapi_get(
            "fixtures",
            {"from": from_iso, "to": to_iso, "hasOdds": "true"},
            api_key,
            cache,
            timeout=35,
        )
        if sc == 200 and isinstance(raw_fx, list):
            fixtures_map = {}
            for fx in raw_fx:
                if not isinstance(fx, dict):
                    continue
                if fx.get("statusId") not in (0, None):
                    continue
                sport_key, sport_lbl = map_oddspapi_fixture_to_sport(fx)
                if not sport_key:
                    continue
                fid = str(fx.get("fixtureId") or "")
                start_t = fx.get("startTime") or ""
                p1 = str(fx.get("participant1Name") or "").strip()
                p2 = str(fx.get("participant2Name") or "").strip()
                if not fid or not p1 or not p2 or not start_t:
                    continue
                try:
                    s_dt = datetime.datetime.fromisoformat(str(start_t).replace("Z", "+00:00"))
                    if not (now_utc - datetime.timedelta(minutes=15) <= s_dt <= cutoff_utc):
                        continue
                except Exception:
                    continue
                fixtures_map[fid] = {
                    "fixtureId": fid,
                    "sport_key": sport_key,
                    "sport_lbl": sport_lbl,
                    "tournamentId": int(fx.get("tournamentId") or 0),
                    "home": p1,
                    "away": p2,
                    "startTime": start_t,
                }
            cache["fixtures_map"] = fixtures_map
            cache["fixtures_date"] = est_today_str
            cache["fixtures_updated_utc"] = now_utc.isoformat()
        elif sc == 404:
            fixtures_map = {}
            cache["fixtures_map"] = fixtures_map
            cache["fixtures_date"] = est_today_str
            cache["fixtures_updated_utc"] = now_utc.isoformat()
        else:
            if err:
                print(f"- [ODDSPAPI] {err}")
                fetch_errors.append(f"- [ODDSPAPI] {err}")
            _save_cache(cache, cache_path)
            meta["requests_used"] = int(cache.get("requests_used", 0))
            meta["remaining_requests"] = max(0, ODDSPAPI_MONTHLY_LIMIT - meta["requests_used"])
            return hrb_game_map, hrb_prop_map, bulk_cache, prop_event_cache, meta, fetch_errors

    if not fixtures_map:
        _save_cache(cache, cache_path)
        meta["requests_used"] = int(cache.get("requests_used", 0))
        meta["remaining_requests"] = max(0, ODDSPAPI_MONTHLY_LIMIT - meta["requests_used"])
        return hrb_game_map, hrb_prop_map, bulk_cache, prop_event_cache, meta, fetch_errors

    # Collect active tournamentIds with upcoming fixtures in our window, prioritized US + Top Euro first
    tourn_meta = {}
    for fid, fmeta in fixtures_map.items():
        tid = int(fmeta.get("tournamentId") or 0)
        if tid <= 0:
            continue
        try:
            s_dt = datetime.datetime.fromisoformat(str(fmeta.get("startTime", "")).replace("Z", "+00:00"))
            if s_dt < now_utc - datetime.timedelta(minutes=10):
                continue
        except Exception:
            pass
        lbl = fmeta.get("sport_lbl", "")
        prio = TOURNAMENT_PRIORITY.get(lbl, 50)
        if tid not in tourn_meta or prio > tourn_meta[tid]:
            tourn_meta[tid] = prio

    sorted_tids = [tid for tid, _p in sorted(tourn_meta.items(), key=lambda kv: kv[1], reverse=True)]
    batches = [sorted_tids[i:i + 5] for i in range(0, len(sorted_tids), 5)]

    # Step 3: Fetch Hard Rock Bet + Pinnacle across active tournament batches (2 req per batch of up to 5 leagues)
    hr_by_fid = {}
    pin_by_fid = {}
    pin_slug = cache.get("pinnacle_slug") or "pinnacle"
    max_batches = 2 if (len(batches) > 1 and (daily_cap - int(cache.get("daily_requests_used", 0))) >= 4 and (ODDSPAPI_MONTHLY_SOFT_BUDGET - int(cache.get("requests_used", 0))) >= 4) else 1

    for batch in batches[:max_batches]:
        tid_str = ",".join(str(t) for t in batch)
        # 3a. Hard Rock Bet
        sc_hr, data_hr, err_hr = _oddspapi_get(
            "odds-by-tournaments",
            {"tournamentIds": tid_str, "bookmaker": "hardrockbet", "language": "en"},
            api_key,
            cache,
            timeout=45,
        )
        if sc_hr == 200 and data_hr is not None:
            hr_by_fid.update(_normalize_tournaments_payload(data_hr))
        elif sc_hr != 404 and err_hr:
            print(f"- [ODDSPAPI HRB] {err_hr}")
            fetch_errors.append(f"- [ODDSPAPI HRB] {err_hr}")
            if sc_hr in (401, 403, 429):
                break

        # 3b. Pinnacle (auto-fallback to pinnacle+30 if real-time pinnacle returns 403)
        if (ODDSPAPI_MONTHLY_SOFT_BUDGET - int(cache.get("requests_used", 0))) >= 1:
            sc_pin, data_pin, err_pin = _oddspapi_get(
                "odds-by-tournaments",
                {"tournamentIds": tid_str, "bookmaker": pin_slug, "language": "en"},
                api_key,
                cache,
                timeout=45,
            )
            if sc_pin == 403 and pin_slug == "pinnacle":
                pin_slug = "pinnacle+30"
                cache["pinnacle_slug"] = pin_slug
                sc_pin, data_pin, err_pin = _oddspapi_get(
                    "odds-by-tournaments",
                    {"tournamentIds": tid_str, "bookmaker": pin_slug, "language": "en"},
                    api_key,
                    cache,
                    timeout=45,
                )
            if sc_pin == 200 and data_pin is not None:
                pin_by_fid.update(_normalize_tournaments_payload(data_pin))
            elif sc_pin != 404 and err_pin:
                print(f"- [ODDSPAPI PIN] {err_pin}")
                fetch_errors.append(f"- [ODDSPAPI PIN] {err_pin}")
                if sc_pin in (401, 429):
                    break

    # Step 4: Convert OddsPapi payloads into exact The-Odds-API-compatible overlay & Sharp +EV structures
    games_by_sport = {}
    slim_prop_events = []
    slim_hrb_props = []

    for fid, fmeta in fixtures_map.items():
        commence = fmeta["startTime"]
        try:
            s_dt = datetime.datetime.fromisoformat(str(commence).replace("Z", "+00:00"))
            if s_dt < now_utc - datetime.timedelta(minutes=10):
                continue
        except Exception:
            pass
        hr_fx = hr_by_fid.get(fid)
        if not hr_fx:
            continue
        hr_bk_odds = (hr_fx.get("bookmakerOdds") or {}).get("hardrockbet")
        if not hr_bk_odds:
            continue

        sport_key = fmeta["sport_key"]
        sport_lbl = fmeta["sport_lbl"]
        home = fmeta["home"]
        away = fmeta["away"]

        hr_bulk_mkts, hr_prop_mkts, hr_props_extracted = _extract_book_markets_from_oddspapi(
            hr_bk_odds, home, away, market_catalog
        )
        if not hr_bulk_mkts and not hr_prop_mkts:
            continue

        bulk_books = []
        prop_books = []
        if hr_bulk_mkts:
            bulk_books.append({"key": "hardrockbet", "markets": hr_bulk_mkts})
        if hr_prop_mkts:
            prop_books.append({"key": "hardrockbet", "markets": hr_prop_mkts})

        pin_fx = pin_by_fid.get(fid)
        if pin_fx:
            p_map = pin_fx.get("bookmakerOdds") or {}
            pin_bk_odds = p_map.get(pin_slug) or p_map.get("pinnacle") or p_map.get("pinnacle+30")
            if pin_bk_odds:
                pin_bulk_mkts, pin_prop_mkts, _ = _extract_book_markets_from_oddspapi(
                    pin_bk_odds, home, away, market_catalog
                )
                if pin_bulk_mkts:
                    bulk_books.append({"key": "pinnacle", "markets": pin_bulk_mkts})
                if pin_prop_mkts:
                    prop_books.append({"key": "pinnacle", "markets": pin_prop_mkts})

        if bulk_books:
            g_obj = {
                "id": fid,
                "home_team": home,
                "away_team": away,
                "commence_time": commence,
                "bookmakers": bulk_books,
            }
            games_by_sport.setdefault((sport_key, sport_lbl), []).append(g_obj)
            hr_book_norm = next((b for b in bulk_books if b.get("key") == "hardrockbet"), None)
            if hr_book_norm:
                hrb_game_map.setdefault(sport_lbl, []).append(extract_hrb_entry_fn(g_obj, hr_book_norm))

        for espn_pname, pkey, rec in hr_props_extracted:
            hrb_prop_map[(sport_lbl, pkey, espn_pname)] = rec
            slim_hrb_props.append([sport_lbl, pkey, espn_pname, rec])

        if prop_books:
            slot_tag, time_est_str = format_slot_fn(commence)
            is_today_est = False
            try:
                c_dt = datetime.datetime.fromisoformat(str(commence).replace("Z", "+00:00"))
                is_today_est = (
                    c_dt.astimezone(datetime.timezone(datetime.timedelta(hours=-5))).strftime("%Y-%m-%d") == est_today_str
                )
            except Exception:
                pass
            prop_event_cache.append((
                sport_key, sport_lbl, fid, away, home, slot_tag, time_est_str, is_today_est,
                {"bookmakers": prop_books},
            ))
            slim_prop_events.append([
                sport_key, sport_lbl, fid, away, home,
                {"commence_time": commence, "bookmakers": prop_books},
            ])

    slim_bulk_cache = []
    for (sport_key, sport_lbl), g_list in games_by_sport.items():
        bulk_cache.append((sport_key, sport_lbl, g_list))
        slim_bulk_cache.append([sport_key, sport_lbl, g_list])

    # Persist slim snapshot & updated quota counters
    if slim_bulk_cache or slim_prop_events:
        cache["cached_snapshot"] = {
            "bulk_cache": slim_bulk_cache,
            "prop_event_cache": slim_prop_events,
            "hrb_props": slim_hrb_props,
        }
        cache["cached_snapshot_date"] = est_today_str
        cache["last_odds_fetch_utc"] = now_utc.isoformat()

    _save_cache(cache, cache_path)

    final_used = int(cache.get("requests_used", 0))
    meta["requests_used"] = final_used
    meta["remaining_requests"] = max(0, ODDSPAPI_MONTHLY_LIMIT - final_used)
    meta["daily_used"] = int(cache.get("daily_requests_used", 0))
    meta["pinnacle_slug"] = pin_slug
    return hrb_game_map, hrb_prop_map, bulk_cache, prop_event_cache, meta, fetch_errors
