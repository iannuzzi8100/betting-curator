import csv
import io
import json
import math
import os
import re
import datetime
from concurrent.futures import ThreadPoolExecutor, as_completed
import requests


def _parse_wl(rec_str):
    if not rec_str:
        return 0, 0
    m = re.match(r"(\d+)-(\d+)", str(rec_str).strip())
    if m:
        return int(m.group(1)), int(m.group(2))
    return 0, 0


def _norm_name(s):
    return re.sub(
        r"\s+",
        " ",
        re.sub(
            r"\b(?:university|college|state|st|the|fc|cf|sc|afc)\b",
            " ",
            re.sub(r"[^a-z0-9\s]", " ", str(s or "").lower()),
        ),
    ).strip()


def _norm_exact(s):
    return re.sub(r"\s+", " ", re.sub(r"[^a-z0-9\s]", " ", str(s or "").lower())).strip()


# ---------------------------------------------------------------------------
# 1. Home vs. Away Split Records (Zero extra API calls — inside ESPN scoreboard)
# ---------------------------------------------------------------------------
def extract_home_away_splits(home_comp, away_comp, h_abbr, a_abbr):
    """
    Extracts exact Home record for home team and Road record for away team from ESPN competitor.records.
    Returns dict with raw strings, W/L ints, and computed split edge info.
    """
    h_recs = (home_comp or {}).get("records") or []
    a_recs = (away_comp or {}).get("records") or []

    h_home_str = next(
        (r.get("summary", "") for r in h_recs if str(r.get("type", "")).lower() == "home" or str(r.get("name", "")).lower() == "home"),
        "",
    )
    a_road_str = next(
        (r.get("summary", "") for r in a_recs if str(r.get("type", "")).lower() in ("road", "away") or str(r.get("name", "")).lower() in ("road", "away")),
        "",
    )

    hw, hl = _parse_wl(h_home_str)
    aw, al = _parse_wl(a_road_str)
    h_gp = hw + hl
    a_gp = aw + al
    h_pct = (hw / h_gp) if h_gp > 0 else None
    a_pct = (aw / a_gp) if a_gp > 0 else None

    edge_side = None  # h_abbr or a_abbr
    edge_pts = 0
    opp_penalty = 0
    tag = ""

    if h_gp >= 3 and a_gp >= 3 and h_pct is not None and a_pct is not None:
        if h_pct >= 0.70 and a_pct <= 0.35:
            edge_side = h_abbr
            edge_pts = 7
            opp_penalty = -5
            tag = f"[🏠 HOME/ROAD SPLIT EDGE: {h_abbr} {h_home_str} Home vs {a_abbr} {a_road_str} Road]"
        elif a_pct >= 0.70 and h_pct <= 0.40:
            edge_side = a_abbr
            edge_pts = 6
            opp_penalty = -4
            tag = f"[✈️ ROAD WARRIOR SPLIT EDGE: {a_abbr} {a_road_str} Road vs {h_abbr} {h_home_str} Home]"

    summary_str = ""
    if h_home_str or a_road_str:
        summary_str = f"Splits: {a_abbr} {a_road_str or 'N/A'} Rd @ {h_abbr} {h_home_str or 'N/A'} Hm"

    return {
        "h_home_str": h_home_str,
        "a_road_str": a_road_str,
        "h_home_wl": (hw, hl),
        "a_road_wl": (aw, al),
        "edge_side": edge_side,
        "edge_pts": edge_pts,
        "opp_penalty": opp_penalty,
        "tag": tag,
        "summary_str": summary_str,
    }


# ---------------------------------------------------------------------------
# 2. Per-Game Key Injury Auto-Adjustment (Zero extra API calls — inside ESPN summary)
# ---------------------------------------------------------------------------
def extract_game_injury_impact(sum_data, label, a_abbr, h_abbr, a_name, h_name):
    """
    Parses per-game `injuries` from ESPN summary?event={id} to penalize teams missing
    key starters (e.g. NFL/CFB starting QB Out/Doubtful, or NBA/NHL/NCAAM rotation cluster Out).
    Returns dict keyed by side abbreviation with {penalty, opp_boost, key_outs, tag}.
    """
    lbl = str(label or "").upper()
    inj_blocks = (sum_data or {}).get("injuries") or []
    out_by_abbr = {a_abbr: [], h_abbr: []}
    qb_out_by_abbr = {a_abbr: [], h_abbr: []}
    out_names = set()
    questionable_names = set()

    a_low = _norm_exact(a_name)
    h_low = _norm_exact(h_name)

    for block in inj_blocks:
        t_info = block.get("team") or {}
        t_abbr = str(t_info.get("abbreviation", "") or "").strip()
        t_disp = _norm_exact(t_info.get("displayName", ""))
        side_abbr = None
        if t_abbr and t_abbr.upper() == str(a_abbr).upper():
            side_abbr = a_abbr
        elif t_abbr and t_abbr.upper() == str(h_abbr).upper():
            side_abbr = h_abbr
        elif t_disp and a_low and (t_disp in a_low or a_low in t_disp):
            side_abbr = a_abbr
        elif t_disp and h_low and (t_disp in h_low or h_low in t_disp):
            side_abbr = h_abbr
        if not side_abbr:
            continue

        out_names_team = set()
        for item in (block.get("injuries") or []):
            status = str(item.get("status", "") or "").strip().lower()
            ath = item.get("athlete") or {}
            p_name = str(ath.get("displayName") or ath.get("shortName") or "").strip()
            pos = str((ath.get("position") or {}).get("abbreviation", "") or "").strip().upper()
            if not p_name:
                continue
            if status in ("questionable", "day-to-day", "probable"):
                if status in ("questionable", "day-to-day"):
                    questionable_names.add(_norm_exact(p_name))
                continue
            if status not in ("out", "doubtful", "injured reserve", "suspension"):
                continue
            out_names.add(_norm_exact(p_name))
            # Filter out long-term IR stashes across all leagues (except NFL/CFB QBs) so bench/IR noise
            # doesn't falsely inflate team injury edges or Teammate-OUT usage spikes on every game.
            if status == "injured reserve" and not (lbl in ("NFL", "CFB") and pos == "QB"):
                continue
            out_by_abbr[side_abbr].append(f"{p_name} ({pos or 'P'})")
            if lbl in ("NFL", "CFB") and pos == "QB":
                qb_out_by_abbr[side_abbr].append(p_name)

    penalties = {a_abbr: 0, h_abbr: 0}
    boosts = {a_abbr: 0, h_abbr: 0}
    tags = []

    for side, opp in ((a_abbr, h_abbr), (h_abbr, a_abbr)):
        qbs = qb_out_by_abbr[side]
        outs = out_by_abbr[side]
        if qbs and not qb_out_by_abbr[opp]:
            penalties[side] -= 14
            boosts[opp] += 8
            tags.append(f"[🏥 INJURY IMPACT: {side} QB OUT/DOUBTFUL ({', '.join(qbs[:2])}) -> Edge {opp}]")
        elif lbl in ("NFL", "CFB") and len(outs) >= 3 and (len(outs) - len(out_by_abbr[opp])) >= 2:
            penalties[side] -= 7
            boosts[opp] += 4
            tags.append(f"[🏥 INJURY IMPACT: {side} missing {len(outs)} ({', '.join(outs[:3])}) vs healthier {opp}]")
        elif lbl in ("NBA", "NHL", "NCAAM") and len(outs) >= 2 and (len(outs) - len(out_by_abbr[opp])) >= 2:
            pen = -10 if len(outs) >= 3 else -6
            bst = 6 if len(outs) >= 3 else 4
            penalties[side] += pen
            boosts[opp] += bst
            tags.append(f"[🏥 INJURY IMPACT: {side} missing {len(outs)} ({', '.join(outs[:3])}) vs healthier {opp}]")

    return {
        "penalties": penalties,
        "boosts": boosts,
        "outs": out_by_abbr,
        "out_names": out_names,
        "questionable_names": questionable_names,
        "tags": tags,
    }


# ---------------------------------------------------------------------------
# 3. Outdoor Weather Impact for NFL & CFB (Zero extra API calls — inside ESPN summary)
# ---------------------------------------------------------------------------
INDOOR_VENUE_KEYWORDS = (
    "dome",
    "jma wireless",
    "carrier dome",
    "allegiant stadium",
    "sofi stadium",
    "lucas oil stadium",
    "at&t stadium",
    "mercedes-benz stadium",
    "u.s. bank stadium",
    "ford field",
    "state farm stadium",
    "nrg stadium",
    "alamodome",
    "kibbie",
    "fargodome",
    "dakotadome",
    "holt arena",
    "skydome",
    "uni-dome",
    "alerus",
    "superdome",
)


def extract_game_weather(sum_data, label):
    """
    Reads `gameInfo.weather` and `gameInfo.venue.indoor` from ESPN summary?event={id}.
    Flags severe outdoor wind (>=15 mph), freezing temp (<=28 F), or rain/snow storms.
    Guards against known NFL/CFB domes & indoor stadiums even when ESPN omits `venue.indoor=True`.
    """
    lbl = str(label or "").upper()
    if lbl not in ("NFL", "CFB"):
        return {"severe": False, "wind_mph": 0.0, "temp_f": None, "cond": "", "is_precip": False, "tag": ""}

    gi = (sum_data or {}).get("gameInfo") or {}
    venue = gi.get("venue") or {}
    v_name = f"{venue.get('fullName', '')} {venue.get('shortName', '')}".lower()
    if venue.get("indoor") is True or any(k in v_name for k in INDOOR_VENUE_KEYWORDS):
        return {"severe": False, "wind_mph": 0.0, "temp_f": None, "cond": "Indoor", "is_precip": False, "tag": ""}

    w = gi.get("weather") or {}
    if not w:
        return {"severe": False, "wind_mph": 0.0, "temp_f": None, "cond": "", "is_precip": False, "tag": ""}

    temp_f = w.get("temperature")
    if temp_f is None:
        temp_f = w.get("highTemperature")
    try:
        temp_f = float(temp_f) if temp_f is not None else None
    except Exception:
        temp_f = None

    wind_mph = 0.0
    for wk in ("windSpeed", "gust"):
        if w.get(wk) is not None:
            try:
                wind_mph = max(wind_mph, float(w.get(wk)))
            except Exception:
                pass
    cond = str(w.get("displayValue") or w.get("conditionId") or "").strip()
    cond_l = cond.lower()
    m_wind = re.search(r"(\d{1,2})\s*mph", cond_l)
    if m_wind:
        wind_mph = max(wind_mph, float(m_wind.group(1)))

    is_precip = any(k in cond_l for k in ("rain", "snow", "sleet", "storm", "shower", "blizzard", "flurr"))
    is_severe = (wind_mph >= 15.0) or is_precip or (temp_f is not None and temp_f <= 28.0)

    tag = ""
    if is_severe:
        bits = []
        if temp_f is not None:
            bits.append(f"{int(round(temp_f))}°F")
        if wind_mph >= 10:
            bits.append(f"{int(round(wind_mph))} mph wind")
        if cond:
            bits.append(cond)
        tag = f"[🌬️ WEATHER ALERT: {', '.join(bits)} — Favors UNDER & Rushing]"

    return {
        "severe": is_severe,
        "wind_mph": wind_mph,
        "temp_f": temp_f,
        "cond": cond,
        "is_precip": is_precip,
        "tag": tag,
    }


# ---------------------------------------------------------------------------
# 4. Schedule Density Fatigue (B2B + 3-in-4 Nights for NBA/NHL/NCAAM)
# ---------------------------------------------------------------------------
def fetch_recent_schedule_density(base_sb, now_est, groups=None, lookback_days=3):
    """
    Scans ESPN scoreboard for the last `lookback_days` days (1..3 days ago) to detect:
    - Back-to-back (played yesterday: 0 days rest)
    - 3-in-4 nights (played >= 2 games in the last 3 days)
    Returns (b2b_teams: set, games_in_3d: dict[team_name -> int]).
    """
    b2b_teams = set()
    games_in_3d = {}
    for d_off in range(1, lookback_days + 1):
        ymd = (now_est - datetime.timedelta(days=d_off)).strftime("%Y%m%d")
        try:
            params = {"dates": ymd}
            if groups:
                params["groups"] = groups
            evts = requests.get(base_sb, params=params, timeout=9).json().get("events", [])
            day_seen = set()
            for ye in evts:
                for comp in ye.get("competitions", []):
                    for c in comp.get("competitors", []):
                        t_name = (c.get("team") or {}).get("displayName", "")
                        if t_name and t_name not in day_seen:
                            day_seen.add(t_name)
                            games_in_3d[t_name] = games_in_3d.get(t_name, 0) + 1
                            if d_off == 1:
                                b2b_teams.add(t_name)
        except Exception:
            continue
    return b2b_teams, games_in_3d


# ---------------------------------------------------------------------------
# 5. Season Scoring / Net Differential & Regression Guard (ESPN summary/standings)
# ---------------------------------------------------------------------------
def extract_season_net_differential(sum_data, home_comp, away_comp, label, a_abbr, h_abbr, a_rec, h_rec):
    """
    Extracts season points/goals scored vs. allowed (net differential per game) from ESPN summary
    standings / team statistics so lucky coin-flip records don't fool the Confidence Meter.
    Returns {a_diff, h_diff, edge_side, edge_pts, regression_sides, tags, summary_str}.
    """
    lbl = str(label or "").upper()
    a_diff = h_diff = None

    # Try ESPN summary standings.groups[].standings.entries[] for pointsFor / pointsAgainst / differential
    standings = (sum_data or {}).get("standings") or {}
    groups = standings.get("groups") or []
    abbr_map = {}
    tot_pace_map = {}
    for grp in groups:
        for ent in ((grp.get("standings") or {}).get("entries") or []):
            t_ab = str((ent.get("team") or {}).get("abbreviation", "") or "").upper()
            if not t_ab:
                continue
            st_map = {}
            for st in (ent.get("stats") or []):
                k = str(st.get("name") or st.get("abbreviation") or "").lower()
                raw_v = st.get("value")
                if raw_v is None:
                    raw_v = str(st.get("displayValue") or "").replace("+", "").strip()
                if raw_v is not None and raw_v != "":
                    try:
                        st_map[k] = float(raw_v)
                    except Exception:
                        pass
            gp = st_map.get("gamesplayed") or st_map.get("gp") or (st_map.get("wins", 0) + st_map.get("losses", 0))
            if "avgpointsdifferential" in st_map:
                abbr_map[t_ab] = st_map["avgpointsdifferential"]
            elif "differential" in st_map and gp and gp > 0:
                abbr_map[t_ab] = st_map["differential"] / gp
            elif "diff" in st_map and gp and gp > 0:
                abbr_map[t_ab] = st_map["diff"] / gp
            elif "pointdifferential" in st_map and gp and gp > 0:
                abbr_map[t_ab] = st_map["pointdifferential"] / gp
            elif "goaldifferential" in st_map and gp and gp > 0:
                abbr_map[t_ab] = st_map["goaldifferential"] / gp
            elif "pointsfor" in st_map and "pointsagainst" in st_map and gp and gp > 0:
                abbr_map[t_ab] = (st_map["pointsfor"] - st_map["pointsagainst"]) / gp
            elif "goalsfor" in st_map and "goalsagainst" in st_map and gp and gp > 0:
                abbr_map[t_ab] = (st_map["goalsfor"] - st_map["goalsagainst"]) / gp
            if "avgpointsfor" in st_map and "avgpointsagainst" in st_map:
                tot_pace_map[t_ab] = st_map["avgpointsfor"] + st_map["avgpointsagainst"]
            elif "pointsfor" in st_map and "pointsagainst" in st_map and gp and gp > 0:
                tot_pace_map[t_ab] = (st_map["pointsfor"] + st_map["pointsagainst"]) / gp
            elif "goalsfor" in st_map and "goalsagainst" in st_map and gp and gp > 0:
                tot_pace_map[t_ab] = (st_map["goalsfor"] + st_map["goalsagainst"]) / gp

    if str(a_abbr).upper() in abbr_map:
        a_diff = round(abbr_map[str(a_abbr).upper()], 2)
    if str(h_abbr).upper() in abbr_map:
        h_diff = round(abbr_map[str(h_abbr).upper()], 2)

    a_tot_pace = tot_pace_map.get(str(a_abbr).upper())
    h_tot_pace = tot_pace_map.get(str(h_abbr).upper())

    # Fallback: check competitor.statistics on scoreboard (e.g. avgPoints / avgPointsAgainst)
    if a_diff is None or h_diff is None or a_tot_pace is None or h_tot_pace is None:
        for comp_obj, is_home in ((away_comp, False), (home_comp, True)):
            st_list = (comp_obj or {}).get("statistics") or []
            s_m = {}
            for st in st_list:
                nm = str(st.get("name") or "").lower()
                try:
                    s_m[nm] = float(st.get("displayValue"))
                except Exception:
                    pass
            if "avgpoints" in s_m and "avgpointsallowed" in s_m:
                d_val = round(s_m["avgpoints"] - s_m["avgpointsallowed"], 2)
                t_val = round(s_m["avgpoints"] + s_m["avgpointsallowed"], 2)
                if is_home:
                    if h_diff is None:
                        h_diff = d_val
                    if h_tot_pace is None:
                        h_tot_pace = t_val
                else:
                    if a_diff is None:
                        a_diff = d_val
                    if a_tot_pace is None:
                        a_tot_pace = t_val

    season_tot_avg = (
        round((a_tot_pace + h_tot_pace) / 2.0, 1)
        if (a_tot_pace is not None and h_tot_pace is not None and (a_tot_pace + h_tot_pace) > 0)
        else None
    )

    edge_side = None
    edge_pts = 0
    regression_sides = set()
    tags = []
    summary_str = ""

    if a_diff is not None and h_diff is not None:
        summary_str = f"Season NetDiff: {a_abbr} {a_diff:+.1f} vs {h_abbr} {h_diff:+.1f}"
        thresh = 0.65 if lbl in ("NHL", "EPL", "UCL", "UEL", "LALIGA", "SERIEA", "BUNDESLIGA", "LIGUE1") else 5.5
        if (h_diff - a_diff) >= thresh:
            edge_side = h_abbr
            edge_pts = 6
            tags.append(f"[📐 NET-DIFF EDGE: {h_abbr} ({h_diff:+.1f}/g) vs {a_abbr} ({a_diff:+.1f}/g)]")
        elif (a_diff - h_diff) >= thresh:
            edge_side = a_abbr
            edge_pts = 6
            tags.append(f"[📐 NET-DIFF EDGE: {a_abbr} ({a_diff:+.1f}/g) vs {h_abbr} ({h_diff:+.1f}/g)]")

        # Regression guard: winning record paired with negative net point differential
        aw, al = _parse_wl(a_rec)
        hw, hl = _parse_wl(h_rec)
        reg_thresh = -0.35 if lbl in ("NHL", "EPL", "UCL", "UEL", "LALIGA", "SERIEA", "BUNDESLIGA", "LIGUE1") else -1.5
        if (aw + al) >= 5 and aw > al and a_diff <= reg_thresh:
            regression_sides.add(a_abbr)
            tags.append(f"[⚠️ REGRESSION RISK: {a_abbr} {a_rec} despite {a_diff:+.1f}/g NetDiff]")
        if (hw + hl) >= 5 and hw > hl and h_diff <= reg_thresh:
            regression_sides.add(h_abbr)
            tags.append(f"[⚠️ REGRESSION RISK: {h_abbr} {h_rec} despite {h_diff:+.1f}/g NetDiff]")

    return {
        "a_diff": a_diff,
        "h_diff": h_diff,
        "season_tot_avg": season_tot_avg,
        "edge_side": edge_side,
        "edge_pts": edge_pts,
        "regression_sides": regression_sides,
        "tags": tags,
        "summary_str": summary_str,
    }


# ---------------------------------------------------------------------------
# 6. Bart Torvik Free NCAAM Efficiency Model (AdjOE / AdjDE / Barthag)
# ---------------------------------------------------------------------------
def fetch_barttorvik_ratings(now_est=None):
    """
    Fetches Bart Torvik's free daily D1 NCAAM team efficiency JSON (`barthag`, `adjoe`, `adjde`, `adjt`).
    Returns dict keyed by normalized team name -> {name, adjoe, adjde, barthag, adjt}.
    Fails safely to {} if unreachable.
    """
    now_est = now_est or datetime.datetime.now(datetime.timezone(datetime.timedelta(hours=-5)))
    season_year = now_est.year + 1 if now_est.month >= 10 else now_est.year
    ratings = {}
    headers = {"User-Agent": "Mozilla/5.0 (compatible; BettingCurator/2.0)"}

    for yr in (season_year, season_year - 1):
        try:
            url = f"https://barttorvik.com/{yr}_team_results.json"
            resp = requests.get(url, headers=headers, timeout=10)
            if resp.status_code != 200:
                continue
            rows = resp.json()
            if not isinstance(rows, list) or len(rows) < 50:
                continue
            for r in rows:
                if not isinstance(r, list) or len(r) < 10:
                    continue
                t_name = str(r[1] or "").strip()
                if not t_name:
                    continue
                try:
                    adjoe = float(r[4])
                    adjde = float(r[6])
                    barthag = float(r[8])
                    adjt = float(r[44]) if len(r) > 44 and r[44] is not None else 68.0
                except Exception:
                    continue
                entry = {"name": t_name, "adjoe": adjoe, "adjde": adjde, "barthag": barthag, "adjt": adjt}
                ratings[_norm_exact(t_name)] = entry
                ratings[_norm_name(t_name)] = entry
            if ratings:
                return ratings
        except Exception:
            continue
    return ratings


def lookup_torvik_team(ratings, team_display_name, team_location=""):
    if not ratings:
        return None
    for cand in (team_location, team_display_name):
        if not cand:
            continue
        k1 = _norm_exact(cand)
        if k1 in ratings:
            return ratings[k1]
        k2 = _norm_name(cand)
        if k2 in ratings:
            return ratings[k2]
    # Prefix token fallback (e.g. "Duke Blue Devils" -> "duke")
    toks = _norm_exact(team_location or team_display_name).split()
    for n in (3, 2, 1):
        if len(toks) >= n:
            sub = " ".join(toks[:n])
            if sub in ratings:
                return ratings[sub]
    return None


def compute_torvik_matchup_probs(a_rating, h_rating, is_neutral=False):
    """
    Computes Log5 + Home-Court Adjusted Win Probabilities (away_prob%, home_prob%) from Bart Torvik Barthag.
    Standard D1 college basketball home-court advantage ~ +3.2 pts (~ +0.30 logit shift).
    """
    if not a_rating or not h_rating:
        return None, None
    pa = max(0.01, min(0.99, float(a_rating["barthag"])))
    ph = max(0.01, min(0.99, float(h_rating["barthag"])))
    # Log5 base probability for home vs away
    denom = ph + pa - 2.0 * ph * pa
    base_h = (ph - ph * pa) / denom if denom > 0 else 0.5
    base_h = max(0.01, min(0.99, base_h))
    if not is_neutral:
        logit_h = math.log(base_h / (1.0 - base_h)) + 0.30
        base_h = 1.0 / (1.0 + math.exp(-logit_h))
    h_pct = round(base_h * 100.0, 1)
    a_pct = round((1.0 - base_h) * 100.0, 1)
    return a_pct, h_pct


# ---------------------------------------------------------------------------
# 7. MoneyPuck Free Daily NHL Expected Goals (xGF%) & Goalie GSAx
# ---------------------------------------------------------------------------
def fetch_moneypuck_nhl(now_est=None):
    """
    Fetches MoneyPuck's free daily NHL team 5v5 xGoals% and goalie GSAx (Goals Saved Above Expected).
    Returns {"teams": {abbr: {xgf_pct, gf, ga}}, "goalies": {norm_name: {name, gsax, games}}}.
    Fails safely to empty dicts if unreachable.
    """
    now_est = now_est or datetime.datetime.now(datetime.timezone(datetime.timedelta(hours=-5)))
    season_start = now_est.year if now_est.month >= 9 else now_est.year - 1
    out = {"teams": {}, "goalies": {}}
    headers = {"User-Agent": "Mozilla/5.0 (compatible; BettingCurator/2.0)"}

    mp_to_espn = {
        "L.A": ("LAK", "LA"),
        "LAK": ("LA",),
        "N.J": ("NJD", "NJ"),
        "NJD": ("NJ",),
        "S.J": ("SJS", "SJ"),
        "SJS": ("SJ",),
        "T.B": ("TBL", "TB"),
        "TBL": ("TB",),
        "WSH": ("WAS",),
        "WAS": ("WSH",),
        "ARI": ("UTA",),
        "UTA": ("ARI",),
    }

    # 1. Teams 5v5 Expected Goals %
    for yr in (season_start, season_start - 1):
        try:
            url = f"https://moneypuck.com/moneypuck/playerData/seasonSummary/{yr}/regular/teams.csv"
            resp = requests.get(url, headers=headers, timeout=10)
            if resp.status_code != 200 or "xGoalsPercentage" not in resp.text:
                continue
            reader = csv.DictReader(io.StringIO(resp.text))
            for row in reader:
                if str(row.get("situation", "")).lower() != "5on5":
                    continue
                ab = str(row.get("team") or row.get("name") or "").strip().upper()
                if not ab:
                    continue
                try:
                    xgf = float(row.get("xGoalsPercentage", 0) or 0)
                    if xgf <= 1.0:
                        xgf *= 100.0
                    gf = float(row.get("goalsFor", 0) or 0)
                    ga = float(row.get("goalsAgainst", 0) or 0)
                    rec = {"xgf_pct": round(xgf, 1), "gf": gf, "ga": ga}
                    out["teams"][ab] = rec
                    for alias in mp_to_espn.get(ab, ()):
                        out["teams"][alias] = rec
                except Exception:
                    continue
            if out["teams"]:
                break
        except Exception:
            continue

    # 2. Goalies GSAx (xGoals - goals across all situations)
    for yr in (season_start, season_start - 1):
        try:
            url = f"https://moneypuck.com/moneypuck/playerData/seasonSummary/{yr}/regular/goalies.csv"
            resp = requests.get(url, headers=headers, timeout=10)
            if resp.status_code != 200 or "xGoals" not in resp.text:
                continue
            reader = csv.DictReader(io.StringIO(resp.text))
            for row in reader:
                if str(row.get("situation", "")).lower() != "all":
                    continue
                g_name = str(row.get("name") or "").strip()
                if not g_name:
                    continue
                try:
                    xg = float(row.get("xGoals", 0) or 0)
                    ga = float(row.get("goals", 0) or 0)
                    gp = int(float(row.get("games_played", 0) or 0))
                    gsax = round(xg - ga, 2)
                    out["goalies"][_norm_exact(g_name)] = {"name": g_name, "gsax": gsax, "gp": gp}
                except Exception:
                    continue
            if out["goalies"]:
                break
        except Exception:
            continue

    return out


# ---------------------------------------------------------------------------
# 8. Self-Calibrating Pillar Weights from Shadow Grading Log
# ---------------------------------------------------------------------------
PILLAR_PATTERNS = {
    "mod_ml": r"ModFav ML",
    "bpi_ev": r"BPI/FPI \+",
    "torvik_ev": r"Torvik AdjEff",
    "l5_form": r"(?:Major L5 Form|L5 Edge|Hot L5|L5 Total Pace)",
    "sharp_steam": r"(?:Sharp Steam|Sharp Total Steam|Sharp Under Steam)",
    "b2b_fatigue": r"(?:0d-Rest B2B|3-in-4 Fatigue)",
    "goalie_edge": r"(?:NHL Goalie Mismatch|Goalie GSAx)",
    "home_road_split": r"(?:Home/Road Split|Road Warrior Split)",
    "net_diff": r"Season Net-Diff",
    "moneypuck_xgf": r"MoneyPuck xGF%",
    "prop_l10": r"L10 Hit Rate",
    "prop_l5": r"L5 Avg",
    "prop_steam": r"(?:Early Prop Steam|Prop Juice Steam|Sharp Prop Steam)",
    "prop_usage": r"Teammate-OUT Usage",
    "sharp_novig_ev": r"Sharp No-Vig",
    "hrb_stale_line": r"HRB Stale Line",
}

PROVEN_WINNING_PILLAR_RE = re.compile(
    r"(?:HRB Stale Line|Major L5 Form|L5 Edge|Hot L5|L5 Total Pace|Sharp Steam|Sharp Total Steam|Sharp Under Steam|Vs\s+[A-Z0-9]+\s+(?:0d-Rest B2B|3-in-4 Fatigue))",
    flags=re.I,
)
SHARP_PROP_BACKED_RE = re.compile(
    r"(?:SHARP PROP QUANT|Pinnacle|Sharp No-Vig|HRB Stale Line|Multi-Book Sharp Consensus)",
    flags=re.I,
)


def classify_pick_market_type(pick_txt):
    """Lightweight market classifier aligned with dashboard/curator ('Player Prop', 'Game Total', 'Moneyline', 'Spread', 'Other')."""
    s = str(pick_txt or "").strip()
    low = s.lower()
    if re.search(
        r"\b(assists?|points?|rebounds?|threes?|3-?point(?:ers?|\s+field\s+goals?)?|3-?pt|3pm|field\s+goals?|shots?|sog|passing|rushing|receiving|yards?|receptions?|touchdowns?|hits|strikeouts?|saves|pra|pts|reb|ast|goals\s+over|goals\s+under)\b",
        low,
    ):
        return "Player Prop"
    if re.search(r"^(?:over|under)\s+\d+(?:\.\d+)?\b", low) or re.search(
        r"[—–-]\s*(?:over|under)\s+\d+(?:\.\d+)?\b", low
    ) or re.search(r"\b(?:over|under)\s+\d+(?:\.\d+)?\s*(?:total|goals?)?\s*(?:\([+-]\d{3,4}\))?$", low):
        return "Game Total"
    if re.search(r"\b(ml|moneyline|to\s+win)\b", low):
        return "Moneyline"
    if re.search(r"(?<![A-Za-z0-9])[+-]\d+(?:\.\d+)?(?:\s*\([+-]\d{3,4}\)|\s*$)", s):
        return "Spread"
    return "Other"


def get_min_conf_floor(pick_txt, reasons_txt="", is_prop=False, is_sharp_prop=False, sport=""):
    """
    Data-calibrated real-money confidence floor from the 1,794-play Shadow Grading Log:
    - NHL Player Props: strict 86% floor (shadow 49.0%, -7.3% ROI; real NHL -56.1% ROI).
    - Other Player Props: 80% when backed by live Pinnacle / HRB Stale Line sharp discrepancy, else 86%.
    - NBA Moneylines: strict 84% floor (shadow 50.0%, -11.9% ROI vs NBA Spreads 59.6%, +13.3% ROI).
    - CFB (Spreads/Totals/ML): minimum 80% floor (shadow 45.6%, -13.5% ROI).
    - Spreads & Game Totals: 74% when backed by >= 1 proven winning pillar
      (HRB Stale Line, L5 Form/Pace, Sharp Steam, or Vs-Opponent B2B/3-in-4 Fatigue — excluding chased steam), else 78%.
    - Moneylines & Other: 78%.
    """
    mkt = "Player Prop" if is_prop else classify_pick_market_type(pick_txt)
    r_blob = str(reasons_txt or "")
    sp = str(sport or "").strip().upper()
    if not sp:
        m_sp = re.search(r"[\(\[]\s*(NHL|NBA|NFL|CFB|NCAAF|NCAAM|NCAAB|CBB|EPL|UCL|UEL|LALIGA|SERIEA|BUNDESLIGA|LIGUE1)\b", f"{pick_txt} {r_blob}", flags=re.I)
        if m_sp:
            sp = m_sp.group(1).upper()
    if sp == "NCAAF":
        sp = "CFB"

    if mkt == "Player Prop":
        if sp == "NHL":
            return 86
        has_sharp_edge = bool(is_sharp_prop) or bool(SHARP_PROP_BACKED_RE.search(r_blob))
        return 80 if has_sharp_edge else 86

    if mkt == "Moneyline" and sp == "NBA":
        return 84

    if mkt in ("Spread", "Game Total"):
        is_chased = bool(re.search(r"Chased|ALREADY STEAMED|DO NOT CHASE", r_blob, flags=re.I))
        base_floor = 74 if (not is_chased and PROVEN_WINNING_PILLAR_RE.search(r_blob)) else 78
        return max(base_floor, 80) if sp == "CFB" else base_floor

    return 80 if sp == "CFB" else 78


def _parse_shadow_clv(row):
    """Parses optional column 13 (`CLV %`, e.g. '+3.2%', '-1.8') from a Shadow Grading Log row."""
    if not row or len(row) < 13:
        return None
    raw = str(row[12] or "").replace("%", "").replace("+", "").strip()
    if not raw:
        return None
    try:
        val = float(raw)
        if -50.0 <= val <= 50.0:
            return val
    except Exception:
        pass
    return None


def _dedup_shadow_rows(shadow_rows):
    """Deduplicates Shadow Grading Log rows by (date, normalized selection, market), preferring Placed over Skipped/Watchlist."""
    rank = {"placed": 3, "skipped": 2, "watchlist": 1}
    by_key = {}
    order = []
    for r in (shadow_rows or []):
        if not r or len(r) < 9:
            continue
        dt = str(r[0] or "").strip()
        mkt = str(r[2] or "").strip().lower()
        sel = _norm_exact(str(r[3] or ""))
        if not dt or not sel:
            continue
        key = (dt, sel, mkt)
        ex_rank = rank.get(str(r[7] or "").strip().lower(), 0)
        has_clv = 1 if _parse_shadow_clv(r) is not None else 0
        score = (ex_rank, has_clv)
        if key not in by_key:
            order.append(key)
            by_key[key] = (score, r)
        elif score > by_key[key][0]:
            by_key[key] = (score, r)
    return [by_key[k][1] for k in order]


def compute_pillar_weights_from_rows(shadow_rows, min_total_graded=25, min_pillar_n=8):
    """
    Computes bounded Bayesian-shrunk weight multipliers [0.55, 1.30] for each Confidence Meter pillar
    from historical `Shadow Grading Log` rows (`[Date, Sport, Market, Selection, Odds, Conf%, Pillars, Execution, Result, FlatPL, ScoreNote, GradedAt, CLV%]`).
    Blends break-even-centered empirical Win Rate (52.4% baseline), shrunk Flat ROI%, and CLV% tiebreaker.
    Learns across Placed, Skipped, and Watchlist shadow rows (deduplicated).
    Returns (weights: dict[pillar_key -> float], summary_note: str).
    """
    stats = {k: {"w": 0, "l": 0, "pl": 0.0, "clv_sum": 0.0, "clv_n": 0} for k in PILLAR_PATTERNS}
    total_graded = 0
    deduped_rows = _dedup_shadow_rows(shadow_rows)

    for r in deduped_rows:
        res_l = str(r[8]).strip().lower()
        if res_l not in ("won", "lost"):
            continue
        total_graded += 1
        pillars_txt = str(r[6] or "")
        clv_val = _parse_shadow_clv(r)
        try:
            pl_val = float(str(r[9] if len(r) > 9 else "0").replace("+", "").replace("u", "").strip() or 0.0)
        except Exception:
            pl_val = 0.91 if res_l == "won" else -1.0
        for p_key, pat in PILLAR_PATTERNS.items():
            if re.search(pat, pillars_txt, flags=re.I):
                if res_l == "won":
                    stats[p_key]["w"] += 1
                else:
                    stats[p_key]["l"] += 1
                stats[p_key]["pl"] += pl_val
                if clv_val is not None:
                    stats[p_key]["clv_sum"] += clv_val
                    stats[p_key]["clv_n"] += 1

    weights = {k: 1.0 for k in PILLAR_PATTERNS}
    if total_graded < min_total_graded:
        return weights, f"Calibration warming up ({total_graded}/{min_total_graded} graded shadow plays; using 1.00x neutral weights)"

    adjusted_notes = []
    prior_n = 10.0
    prior_wr = 0.524  # -110 break-even win rate
    for p_key, st in stats.items():
        n = st["w"] + st["l"]
        if n < min_pillar_n:
            continue
        # Bayesian shrunk win rate toward -110 break-even & shrunk flat ROI toward 0%
        shrunk_wr = (st["w"] + prior_n * prior_wr) / (n + prior_n)
        shrunk_roi = st["pl"] / (n + prior_n)
        clv_adj = 0.0
        if st["clv_n"] >= 4:
            avg_clv = st["clv_sum"] / st["clv_n"]
            clv_adj = max(-0.08, min(0.08, avg_clv * 0.02))
        # Map win-rate + flat-ROI deviation + CLV tiebreaker into [0.55, 1.30]
        mult = 1.0 + (shrunk_wr - prior_wr) * 4.5 + shrunk_roi * 2.5 + clv_adj
        mult = round(max(0.55, min(1.30, mult)), 2)
        weights[p_key] = mult
        if abs(mult - 1.0) >= 0.05:
            raw_wr = round((st["w"] / n) * 100.0, 1)
            raw_roi = round((st["pl"] / n) * 100.0, 1)
            clv_sfx = f", CLV {st['clv_sum'] / st['clv_n']:+.1f}%" if st["clv_n"] >= 4 else ""
            adjusted_notes.append(f"{p_key}:{mult:.2f}x ({st['w']}W-{st['l']}L {raw_wr}%, ROI {raw_roi:+.1f}%{clv_sfx})")

    if adjusted_notes:
        return weights, f"Self-Calibrated ({total_graded} shadow plays): " + ", ".join(adjusted_notes)
    return weights, f"Self-Calibrated ({total_graded} shadow plays): all active pillars near neutral (1.00x)"


def load_shadow_pillar_weights():
    """
    Loads `Shadow Grading Log` from Google Sheets (read-only) to compute self-calibrated pillar weights.
    Gracefully returns neutral 1.0x weights if credentials or gspread are unavailable.
    """
    try:
        import gspread
        from google.oauth2.service_account import Credentials

        gcp_sa = os.environ.get("GCP_SA_KEY") or os.environ.get("GCP_SERVICE_ACCOUNT_JSON") or ""
        sheet_id = (
            os.environ.get("SHEET_ID")
            or os.environ.get("MASTER_SHEET_ID")
            or os.environ.get("SPREADSHEET_ID")
            or os.environ.get("TRACKER_SHEET_ID")
            or os.environ.get("GOOGLE_SHEET_ID")
            or "1TClaBQb82kDz1ddgileMesO3IZ3ePrAp-8G-ScxYkP8"
        )
        scopes = ["https://www.googleapis.com/auth/spreadsheets.readonly"]
        if gcp_sa:
            creds = Credentials.from_service_account_info(json.loads(gcp_sa), scopes=scopes)
        elif os.path.exists("credentials.json"):
            creds = Credentials.from_service_account_file("credentials.json", scopes=scopes)
        else:
            return {k: 1.0 for k in PILLAR_PATTERNS}, "Calibration neutral (no sheet credentials in local env)"

        gc = gspread.authorize(creds)
        sh = gc.open_by_key(sheet_id)
        ws = sh.worksheet("Shadow Grading Log")
        rows = ws.get_all_values()[1:]
        return compute_pillar_weights_from_rows(rows)
    except Exception:
        return {k: 1.0 for k in PILLAR_PATTERNS}, "Calibration neutral (Shadow Grading Log not loaded)"


PILLAR_LABELS = {
    "mod_ml": "ModFav ML Sweet-Spot",
    "bpi_ev": "ESPN BPI/FPI +EV",
    "torvik_ev": "Bart Torvik AdjEff",
    "l5_form": "Last-5 Form & Margin",
    "sharp_steam": "Sharp Line Steam",
    "b2b_fatigue": "B2B / 3-in-4 Fatigue",
    "goalie_edge": "NHL Goalie SV% / GSAx",
    "home_road_split": "Home / Road Splits",
    "net_diff": "Season Net Differential",
    "moneypuck_xgf": "MoneyPuck 5v5 xGF%",
    "prop_l10": "Prop L10 Hit Rate",
    "prop_l5": "Prop L5 Cushion",
    "prop_steam": "Prop Line/Juice Steam",
    "prop_usage": "Prop Teammate-OUT Usage",
    "sharp_novig_ev": "Pinnacle/Sharp No-Vig +EV",
    "hrb_stale_line": "HRB Stale Line vs Sharp",
}


def compute_pillar_scorecard_from_rows(shadow_rows, min_total_graded=25, min_pillar_n=8):
    """
    Returns full per-pillar performance breakdown + CLV + calibration progress for the web app Analytics
    page and Weekly Digest. Single source of truth aligned with `compute_pillar_weights_from_rows`.
    """
    deduped_rows = _dedup_shadow_rows(shadow_rows)
    weights, cal_note = compute_pillar_weights_from_rows(
        deduped_rows, min_total_graded=min_total_graded, min_pillar_n=min_pillar_n
    )
    stats = {k: {"wins": 0, "losses": 0, "pushes": 0, "flat_units": 0.0, "clv_sum": 0.0, "clv_n": 0} for k in PILLAR_PATTERNS}
    total_graded = 0

    for r in deduped_rows:
        res_l = str(r[8]).strip().lower()
        if res_l not in ("won", "lost", "push"):
            continue
        if res_l in ("won", "lost"):
            total_graded += 1
        try:
            flat_pl = float(str(r[9]).replace("+", "").replace("U", "").strip()) if len(r) > 9 and r[9] != "" else 0.0
        except Exception:
            flat_pl = 0.0
        clv_val = _parse_shadow_clv(r)
        pillars_txt = str(r[6] or "")
        for p_key, pat in PILLAR_PATTERNS.items():
            if re.search(pat, pillars_txt, flags=re.I):
                if res_l == "won":
                    stats[p_key]["wins"] += 1
                elif res_l == "lost":
                    stats[p_key]["losses"] += 1
                else:
                    stats[p_key]["pushes"] += 1
                stats[p_key]["flat_units"] = round(stats[p_key]["flat_units"] + flat_pl, 2)
                if clv_val is not None:
                    stats[p_key]["clv_sum"] += clv_val
                    stats[p_key]["clv_n"] += 1

    pillars_out = []
    for p_key, st in stats.items():
        dec = st["wins"] + st["losses"]
        win_pct = round((st["wins"] / dec) * 100.0, 1) if dec > 0 else 0.0
        flat_roi = round((st["flat_units"] / dec) * 100.0, 1) if dec > 0 else 0.0
        avg_clv = round(st["clv_sum"] / st["clv_n"], 1) if st["clv_n"] > 0 else None
        w_mult = weights.get(p_key, 1.0)
        pillars_out.append({
            "key": p_key,
            "label": PILLAR_LABELS.get(p_key, p_key),
            "wins": st["wins"],
            "losses": st["losses"],
            "pushes": st["pushes"],
            "total": dec + st["pushes"],
            "win_pct": win_pct,
            "flat_units": st["flat_units"],
            "flat_roi": flat_roi,
            "avg_clv": avg_clv,
            "clv_n": st["clv_n"],
            "weight": w_mult,
            "active_calibrated": total_graded >= min_total_graded and dec >= min_pillar_n,
        })

    pillars_out.sort(key=lambda x: (x["total"] > 0, x["flat_units"], x["win_pct"]), reverse=True)
    return {
        "total_graded": total_graded,
        "min_total_graded": min_total_graded,
        "min_pillar_n": min_pillar_n,
        "is_active": total_graded >= min_total_graded,
        "note": cal_note,
        "pillars": pillars_out,
    }


def compute_sport_market_scorecard_from_rows(shadow_rows):
    """
    Aggregates deduplicated Shadow Grading Log rows by Sport and by Sport x Market (including CLV%),
    so the dashboard and Weekly Digest clearly show what works (e.g. NBA Props) vs. what leaks.
    """
    deduped = _dedup_shadow_rows(shadow_rows)
    by_sport = {}
    by_sport_mkt = {}

    def _acc(mp, key, res_l, flat_pl, clv_val):
        b = mp.setdefault(key, {"label": key, "wins": 0, "losses": 0, "pushes": 0, "total": 0, "flat_units": 0.0, "clv_sum": 0.0, "clv_n": 0})
        b["total"] += 1
        if res_l == "won":
            b["wins"] += 1
        elif res_l == "lost":
            b["losses"] += 1
        else:
            b["pushes"] += 1
        b["flat_units"] = round(b["flat_units"] + flat_pl, 2)
        if clv_val is not None:
            b["clv_sum"] += clv_val
            b["clv_n"] += 1

    for r in deduped:
        res_l = str(r[8]).strip().lower()
        if res_l not in ("won", "lost", "push"):
            continue
        sp = str(r[1] or "OTHER").strip().upper() or "OTHER"
        if sp in ("CBB", "NCAAB"):
            sp = "NCAAM"
        mkt = str(r[2] or "Other").strip() or "Other"
        try:
            flat_pl = float(str(r[9]).replace("+", "").replace("U", "").strip()) if len(r) > 9 and r[9] != "" else 0.0
        except Exception:
            flat_pl = 0.0
        clv_val = _parse_shadow_clv(r)
        _acc(by_sport, sp, res_l, flat_pl, clv_val)
        _acc(by_sport_mkt, f"{sp} {mkt}", res_l, flat_pl, clv_val)

    def _fin(mp):
        out = []
        for b in mp.values():
            dec = b["wins"] + b["losses"]
            out.append({
                "label": b["label"],
                "wins": b["wins"],
                "losses": b["losses"],
                "pushes": b["pushes"],
                "total": b["total"],
                "win_pct": round((b["wins"] / dec) * 100.0, 1) if dec > 0 else 0.0,
                "flat_units": b["flat_units"],
                "flat_roi": round((b["flat_units"] / dec) * 100.0, 1) if dec > 0 else 0.0,
                "avg_clv": round(b["clv_sum"] / b["clv_n"], 1) if b["clv_n"] > 0 else None,
                "clv_n": b["clv_n"],
            })
        out.sort(key=lambda x: (x["flat_units"], x["win_pct"], x["total"]), reverse=True)
        return out

    return {"by_sport": _fin(by_sport), "by_sport_market": _fin(by_sport_mkt)}


def prefetch_espn_summaries(sport, league, event_ids, max_workers=8, timeout=10):
    """
    Fetches ESPN `summary?event={id}` JSON payloads concurrently using a bounded ThreadPoolExecutor
    for 4-5x faster scraping while keeping downstream parsing strictly deterministic.
    Returns dict[event_id -> summary_json_dict].
    """
    uniq_ids = [str(eid) for eid in dict.fromkeys(event_ids or []) if eid]
    if not uniq_ids:
        return {}

    def _fetch_one(eid):
        url = f"https://site.api.espn.com/apis/site/v2/sports/{sport}/{league}/summary?event={eid}"
        try:
            r = requests.get(url, timeout=timeout)
            if r.status_code == 200:
                return eid, r.json()
        except Exception:
            pass
        return eid, {}

    results = {}
    workers = max(1, min(int(max_workers or 8), len(uniq_ids)))
    with ThreadPoolExecutor(max_workers=workers) as pool:
        futs = [pool.submit(_fetch_one, eid) for eid in uniq_ids]
        for f in as_completed(futs):
            try:
                eid, payload = f.result()
                if payload:
                    results[eid] = payload
            except Exception:
                continue
    return results


# ---------------------------------------------------------------------------
# 9. Quant Player Prop Engine (Free ESPN L10 Game Logs + Teammate-OUT Usage)
# ---------------------------------------------------------------------------
def prefetch_espn_player_gamelogs(sport, league, athlete_ids, max_workers=6, timeout=8):
    """
    Fetches ESPN free athlete gamelog JSON payloads concurrently for candidate player props.
    Endpoint: https://site.web.api.espn.com/apis/common/v3/sports/{sport}/{league}/athletes/{id}/gamelog
    Returns dict[athlete_id -> gamelog_json_dict].
    """
    uniq_ids = [str(aid).strip() for aid in dict.fromkeys(athlete_ids or []) if str(aid).strip()]
    if not uniq_ids:
        return {}

    def _fetch_one(aid):
        url = f"https://site.web.api.espn.com/apis/common/v3/sports/{sport}/{league}/athletes/{aid}/gamelog"
        try:
            r = requests.get(url, timeout=timeout)
            if r.status_code == 200:
                return aid, r.json()
        except Exception:
            pass
        return aid, {}

    results = {}
    workers = max(1, min(int(max_workers or 6), len(uniq_ids)))
    with ThreadPoolExecutor(max_workers=workers) as pool:
        futs = [pool.submit(_fetch_one, aid) for aid in uniq_ids]
        for f in as_completed(futs):
            try:
                aid, payload = f.result()
                if payload:
                    results[aid] = payload
            except Exception:
                continue
    return results


def _parse_stat_num(val):
    if val is None:
        return None
    s = str(val).strip()
    if not s or s in ("--", "-", "N/A"):
        return None
    # Handle made-attempted strings like "3-7" for 3PT
    if "-" in s and not s.startswith("-"):
        s = s.split("-", 1)[0].strip()
    try:
        return float(s)
    except Exception:
        return None


def extract_prop_l10_stats(gamelog_json, prop_name):
    """
    Extracts up to the last 10 regular-season/recent game values for a given ESPN prop type
    from an athlete gamelog payload. Returns dict {n, vals, l10_avg, l5_avg} or None.
    """
    if not isinstance(gamelog_json, dict) or not gamelog_json:
        return None

    labels = [str(x or "").upper().strip() for x in (gamelog_json.get("labels") or [])]
    names = [str(x or "").lower().strip() for x in (gamelog_json.get("names") or [])]
    if not labels and not names:
        return None

    def _find_idx(label_cands, name_cands=()):
        for nc in name_cands:
            for i, nm in enumerate(names):
                if nm == nc:
                    return i
        for lc in label_cands:
            for i, lb in enumerate(labels):
                if lb == lc:
                    return i
        return None

    p_low = str(prop_name or "").lower().strip()
    # Map ESPN prop name -> stat extraction recipe
    recipe = None
    if "pts, reb, & ast" in p_low or p_low == "pra":
        i_p = _find_idx(("PTS",), ("points",))
        i_r = _find_idx(("REB",), ("totalrebounds", "rebounds"))
        i_a = _find_idx(("AST",), ("assists",))
        if i_p is not None and i_r is not None and i_a is not None:
            recipe = ("sum", (i_p, i_r, i_a))
    elif "total points" in p_low:
        i_p = _find_idx(("PTS",), ("points",))
        if i_p is not None:
            recipe = ("single", (i_p,))
        else:
            i_g = _find_idx(("G",), ("goals",))
            i_a = _find_idx(("A",), ("assists",))
            if i_g is not None and i_a is not None:
                recipe = ("sum", (i_g, i_a))
    elif "rebounds" in p_low:
        i_r = _find_idx(("REB",), ("totalrebounds", "rebounds"))
        if i_r is not None:
            recipe = ("single", (i_r,))
    elif "assists" in p_low:
        i_a = _find_idx(("AST", "A"), ("assists",))
        if i_a is not None:
            recipe = ("single", (i_a,))
    elif "3-point" in p_low or "threes" in p_low:
        i_3 = _find_idx(("3PT", "3PM"), ("threepointfieldgoalsmade-threepointfieldgoalsattempted", "threepointfieldgoalsmade"))
        if i_3 is not None:
            recipe = ("single", (i_3,))
    elif "shots on goal" in p_low or "sog" in p_low:
        i_s = _find_idx(("SOG", "S"), ("shotstotal", "shotsongoal", "shots"))
        if i_s is not None:
            recipe = ("single", (i_s,))
    elif "passing yards" in p_low:
        i_y = _find_idx(("YDS",), ("passingyards",))
        if i_y is not None:
            recipe = ("single", (i_y,))
    elif "rushing yards" in p_low:
        i_y = _find_idx(("YDS",), ("rushingyards",))
        if i_y is not None:
            recipe = ("single", (i_y,))
    elif "receiving yards" in p_low:
        i_y = _find_idx(("YDS",), ("receivingyards",))
        if i_y is not None:
            recipe = ("single", (i_y,))
    elif "receptions" in p_low:
        i_c = _find_idx(("REC",), ("receptions",))
        if i_c is not None:
            recipe = ("single", (i_c,))
    elif "passing touchdowns" in p_low:
        i_t = _find_idx(("TD",), ("passingtouchdowns",))
        if i_t is not None:
            recipe = ("single", (i_t,))

    if not recipe:
        return None

    # Collect all regular-season/postseason events (skipping preseason), sorted newest-first via events[id].gameDate
    ev_meta = gamelog_json.get("events") if isinstance(gamelog_json.get("events"), dict) else {}
    dated_vals = []
    seen_eids = set()
    for stype in (gamelog_json.get("seasonTypes") or []):
        st_name = str(stype.get("displayName") or stype.get("name") or "").lower()
        if "preseason" in st_name:
            continue
        for cat in (stype.get("categories") or []):
            for ev in (cat.get("events") or []):
                st_arr = ev.get("stats") or []
                if not st_arr:
                    continue
                mode, idxs = recipe
                if any(ix >= len(st_arr) for ix in idxs):
                    continue
                nums = [_parse_stat_num(st_arr[ix]) for ix in idxs]
                if any(v is None for v in nums):
                    continue
                eid = str(ev.get("eventId") or "")
                if eid and eid in seen_eids:
                    continue
                if eid:
                    seen_eids.add(eid)
                g_date = str((ev_meta.get(eid) or {}).get("gameDate") or "")
                val = sum(nums) if mode == "sum" else nums[0]
                dated_vals.append((g_date, len(dated_vals), val))

    if not dated_vals:
        return None
    if any(d[0] for d in dated_vals):
        dated_vals.sort(key=lambda x: x[0], reverse=True)
    vals = [x[2] for x in dated_vals[:10]]
    l5 = vals[:5]
    return {
        "n": len(vals),
        "vals": vals,
        "l10_avg": round(sum(vals) / len(vals), 2),
        "l5_avg": round(sum(l5) / len(l5), 2),
    }


def score_quant_player_prop(
    label,
    prop_name,
    dir_side,
    cur_line,
    cur_odds,
    imp_shift,
    gamelog_stats,
    player_name="",
    team_abbr="",
    injury_info=None,
    weather_info=None,
    pillar_weights=None,
):
    """
    Deterministic Quant Player Prop Confidence Meter combining:
    1. Free ESPN L10 Boxscore Hit Rate (requires >= 5 games)
    2. L5 Recent Average Cushion vs Posted Prop Line (stricter absolute margin on <=1.5 low lines; supporting trend, not double-counted as separate independent edge)
    3. Early Prop Juice/Line Steam (penalizes already-heavily-steamed / chased prices >= +7% or steamed past -135)
    4. Active Teammate-OUT Usage Spike (excludes injured/questionable/IR players themselves)
    5. Severe NFL Weather (passing props), NHL High-Variance Haircut (-7), & Self-Calibrated Pillar Weights
    Returns (score: int, reasons: list[str], is_verified: bool).
    Only props with n >= 5, L10 hit rate >= 70%, and >= 2 aligned signals earn `is_verified=True`.
    """
    if cur_odds is None or cur_odds < -155 or cur_odds > 130 or cur_line is None:
        return 0, [], False

    inj = injury_info or {}
    pw = pillar_weights or {}

    def _w(pts, key):
        return int(round(pts * float(pw.get(key, 1.0))))

    p_norm = _norm_exact(player_name)
    # Never bet a player who is Out, Doubtful, or Questionable themselves
    if p_norm and (p_norm in (inj.get("out_names") or set()) or p_norm in (inj.get("questionable_names") or set())):
        return 0, ["Player On Injury Report (Skip)"], False

    score = 50
    reasons = []
    pillars = 0
    indep_edges = 0
    is_chased_prop = False
    is_over = str(dir_side or "").strip().lower() == "over"
    lbl = str(label or "").upper()

    # Pillar 1: L10 Boxscore Hit Rate & Supporting L5 Average Cushion
    hit_rate = 0.0
    n_games = 0
    if gamelog_stats and gamelog_stats.get("n", 0) >= 5:
        vals = gamelog_stats["vals"]
        n_games = len(vals)
        hits = sum(1 for v in vals if (v > cur_line if is_over else v < cur_line))
        hit_rate = (hits / n_games) * 100.0
        l5_avg = float(gamelog_stats["l5_avg"])
        l10_avg = float(gamelog_stats["l10_avg"])

        l10_fired = False
        if hit_rate >= 80.0:
            pts = _w(14, "prop_l10")
            score += pts
            pillars += 1
            indep_edges += 1
            l10_fired = True
            reasons.append(f"L10 Hit Rate {hits}/{n_games} ({hit_rate:.0f}%) (+{pts})")
        elif hit_rate >= 70.0:
            pts = _w(10, "prop_l10")
            score += pts
            pillars += 1
            indep_edges += 1
            l10_fired = True
            reasons.append(f"L10 Hit Rate {hits}/{n_games} ({hit_rate:.0f}%) (+{pts})")
        elif hit_rate <= 40.0:
            score -= 15
            reasons.append(f"Weak L10 Hit Rate {hits}/{n_games} ({hit_rate:.0f}%) (-15)")

        # L5 recent trend cushion relative to posted line.
        # Low-count lines (<= 1.5, e.g., NHL 0.5 pts or NBA 1.5 3PM) require a real >= 0.45 absolute cushion
        # so noisy 0.8 vs 0.5 averages don't earn full cushion points.
        denom = max(1.0, abs(cur_line))
        raw_margin = (l5_avg - cur_line) if is_over else (cur_line - l5_avg)
        cush_pct = (raw_margin / denom) * 100.0
        low_line_strong = (abs(cur_line) > 1.5) or (raw_margin >= 0.45)
        l10_confirms = (l10_avg > cur_line) if is_over else (l10_avg < cur_line)

        if cush_pct >= 15.0 and low_line_strong and l10_confirms:
            pts = _w(7, "prop_l5")
            score += pts
            pillars += 1
            if not l10_fired:
                indep_edges += 1
            reasons.append(f"L5 Avg {l5_avg:.1f} vs {cur_line:g} (+{cush_pct:.0f}% cushion) (+{pts})")
        elif cush_pct >= 8.0 and ((abs(cur_line) > 1.5) or (raw_margin >= 0.25)):
            pts = _w(3, "prop_l5")
            score += pts
            pillars += 1
            reasons.append(f"L5 Avg {l5_avg:.1f} vs {cur_line:g} (+{pts})")
        elif cush_pct <= -8.0:
            score -= 10
            reasons.append(f"L5 Avg {l5_avg:.1f} Opposes Line (-10)")

    # Pillar 2: Prop Juice/Line Steam (reward early moderate move; PENALIZE already-chased steam!)
    if imp_shift >= 7.0 or (imp_shift >= 4.0 and cur_odds <= -135):
        score -= 10
        is_chased_prop = True
        reasons.append(f"Chased Prop Steam +{imp_shift:.1f}% (-10)")
    elif imp_shift >= 3.0 and cur_odds >= -130:
        pts = _w(5, "prop_steam")
        score += pts
        pillars += 1
        indep_edges += 1
        reasons.append(f"Early Prop Steam +{imp_shift:.1f}% (+{pts})")

    # Pillar 3: Active Teammate-OUT Usage Boost (Over only; IR stashes already filtered out)
    team_outs = (inj.get("outs") or {}).get(team_abbr) or []
    if is_over and len(team_outs) >= 2 and lbl in ("NBA", "NHL", "NFL"):
        pts = _w(4, "prop_usage")
        score += pts
        pillars += 1
        indep_edges += 1
        reasons.append(f"Teammate-OUT Usage ({len(team_outs)} active out) (+{pts})")

    # Pillar 4: NFL Severe Outdoor Weather (Passing Props)
    if (
        lbl == "NFL"
        and (weather_info or {}).get("severe")
        and prop_name in ("Total Passing Yards", "Total Passing Touchdowns")
    ):
        if is_over:
            score -= 8
            reasons.append("Severe Wind/Precip (-8)")
        else:
            score += 6
            pillars += 1
            indep_edges += 1
            reasons.append("Severe Wind/Precip Under (+6)")

    # Pillar 5: Odds Sweet-Spot & Confluence
    if -140 <= cur_odds <= 115:
        score += 4
        reasons.append(f"Prop Odds Sweet-Spot ({cur_odds:+d}) (+4)")
    elif -155 <= cur_odds < -140:
        score += 1
        reasons.append(f"Playable Odds ({cur_odds:+d}) (+1)")

    if pillars >= 3 and indep_edges >= 2:
        score += 5
        reasons.append(f"{pillars}-Signal Prop Confluence (+5)")
    elif pillars >= 2 and indep_edges >= 1:
        score += 3
        reasons.append("2-Signal Prop Confluence (+3)")

    # Sport-Specific Variance Haircut (NHL props have high zero-point variance; keep active but require elite edge)
    if lbl == "NHL":
        score -= 7
        reasons.append("NHL Prop High-Variance Haircut (-7)")

    is_verified = (n_games >= 5 and hit_rate >= 70.0 and pillars >= 2 and not is_chased_prop)
    if not is_verified and score > 75:
        score = 75
        reasons.append("Unverified Prop Cap (<=75%)")
    if is_chased_prop and score > 68:
        score = 68

    final_score = max(25, min(94, int(round(score))))
    return final_score, reasons, is_verified


