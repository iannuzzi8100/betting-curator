import os
import re
import json
import calendar
import datetime
import requests
from dotenv import load_dotenv
from google.oauth2.service_account import Credentials
from googleapiclient.discovery import build
from youtube_transcript_api import YouTubeTranscriptApi
import yt_dlp
import quant_signals
import oddspapi_client

load_dotenv()

# Configuration from Environment / GitHub Secrets
ODDS_API_KEY = os.environ.get("ODDS_API_KEY", "")
ODDSPAPI_API_KEY = os.environ.get("ODDSPAPI_API_KEY", "").strip()
INTEL_DOC_ID = os.environ.get("INTEL_DOC_ID") or "1vTMvUyr_DABrrzVBU7ah1A8RYn9-sfO1Uu-0Syk2jnU"
GCP_SA_JSON = os.environ.get("GCP_SERVICE_ACCOUNT_JSON") or os.environ.get("GCP_SA_KEY") or ""

# Expanded to include high-edge European soccer (EPL, UCL, UEL, La Liga, Serie A, Bundesliga, Ligue 1) & tennis alongside core US sports
SPORTS_ODDS_KEYS = [
    "basketball_nba",
    "icehockey_nhl",
    "basketball_ncaab",
    "americanfootball_ncaaf",
    "americanfootball_nfl",
    "soccer_epl",
    "soccer_uefa_champs_league",
    "soccer_uefa_europa_league",
    "soccer_spain_la_liga",
    "soccer_italy_serie_a",
    "soccer_germany_bundesliga",
    "soccer_france_ligue_one",
    "tennis_atp_finals",
    "tennis_wta_finals",
]

# Bulk endpoint (/v4/sports/{sport}/odds) supports core full-game markets (h2h, spreads, totals)
MARKETS_BY_SPORT = {
    "basketball_nba": "h2h,spreads,totals",
    "basketball_ncaab": "h2h,spreads,totals",
    "icehockey_nhl": "h2h,spreads,totals",
    "americanfootball_ncaaf": "h2h,spreads,totals",
    "americanfootball_nfl": "h2h,spreads,totals",
    "soccer_epl": "h2h,totals",
    "soccer_uefa_champs_league": "h2h,totals",
    "soccer_uefa_europa_league": "h2h,totals",
    "soccer_spain_la_liga": "h2h,totals",
    "soccer_italy_serie_a": "h2h,totals",
    "soccer_germany_bundesliga": "h2h,totals",
    "soccer_france_ligue_one": "h2h,totals",
    "tennis_atp_finals": "h2h",
    "tennis_wta_finals": "h2h",
}

# Per-event endpoint (/v4/sports/{sport}/events/{eventId}/odds) supports 1st-Half lines & Player Props
PROP_MARKETS_BY_SPORT = {
    "basketball_nba": "spreads_h1,totals_h1,player_points,player_rebounds,player_assists,player_threes,player_points_rebounds_assists",
    "basketball_ncaab": "spreads_h1,totals_h1",
    "americanfootball_ncaaf": "spreads_h1,totals_h1",
    "americanfootball_nfl": "spreads_h1,totals_h1,player_pass_yds,player_rush_yds,player_reception_yds,player_receptions,player_rush_attempts,player_pass_tds",
    "icehockey_nhl": "player_points,player_assists,player_shots_on_goal",
}

SPORT_KEY_TO_LABEL = {
    "basketball_nba": "NBA",
    "icehockey_nhl": "NHL",
    "basketball_ncaab": "NCAAM",
    "americanfootball_ncaaf": "CFB",
    "americanfootball_nfl": "NFL",
    "soccer_epl": "EPL",
    "soccer_uefa_champs_league": "UCL",
    "soccer_uefa_europa_league": "UEL",
    "soccer_spain_la_liga": "LALIGA",
    "soccer_italy_serie_a": "SERIEA",
    "soccer_germany_bundesliga": "BUNDESLIGA",
    "soccer_france_ligue_one": "LIGUE1",
}

SOCCER_LABELS = ("EPL", "UCL", "UEL", "LALIGA", "SERIEA", "BUNDESLIGA", "LIGUE1")

PROP_MARKET_LABELS = {
    "spreads_h1": "1H Spread",
    "totals_h1": "1H Total",
    "player_pass_yds": "Passing Yds",
    "player_rush_yds": "Rush Yds",
    "player_reception_yds": "Rec Yds",
    "player_receptions": "Receptions",
    "player_rush_attempts": "Rush Att",
    "player_pass_tds": "Passing TDs",
    "player_points": "Points",
    "player_rebounds": "Rebounds",
    "player_assists": "Assists",
    "player_threes": "3PM",
    "player_points_rebounds_assists": "PRA",
    "player_shots_on_goal": "Shots on Goal",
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

MAJOR_TV_NETWORKS = {
    "NBC", "CBS", "FOX", "ABC", "ESPN", "TNT", "TBS", "TRUTV",
    "PRIME VIDEO", "PRIME", "AMAZON PRIME", "NETFLIX", "PEACOCK",
    "USA", "USA NETWORK",
}

SOCCER_BIG_CLUBS = {
    "arsenal", "liverpool", "manchester city", "manchester united",
    "chelsea", "tottenham", "tottenham hotspur", "newcastle", "newcastle united",
    "aston villa", "real madrid", "barcelona", "atletico madrid", "atlético madrid",
    "inter", "inter milan", "ac milan", "juventus", "napoli", "as roma", "atalanta",
    "bayern munich", "borussia dortmund", "bayer leverkusen", "rb leipzig",
    "paris saint-germain", "psg", "marseille", "monaco", "lyon",
}

SHARP_BOOK_KEYS = ["pinnacle", "lowvig", "betonlineag", "fanduel", "draftkings", "betmgm"]

ESPN_ENDPOINTS = {
    "NBA": {
        "scoreboard": "https://site.api.espn.com/apis/site/v2/sports/basketball/nba/scoreboard",
        "news": "https://site.api.espn.com/apis/site/v2/sports/basketball/nba/news",
        "injuries": "https://site.api.espn.com/apis/site/v2/sports/basketball/nba/injuries",
    },
    "NHL": {
        "scoreboard": "https://site.api.espn.com/apis/site/v2/sports/hockey/nhl/scoreboard",
        "news": "https://site.api.espn.com/apis/site/v2/sports/hockey/nhl/news",
        "injuries": "https://site.api.espn.com/apis/site/v2/sports/hockey/nhl/injuries",
    },
    "NCAAM": {
        "scoreboard": "https://site.api.espn.com/apis/site/v2/sports/basketball/mens-college-basketball/scoreboard",
        "news": "https://site.api.espn.com/apis/site/v2/sports/basketball/mens-college-basketball/news",
    },
    "CFB": {
        "scoreboard": "https://site.api.espn.com/apis/site/v2/sports/football/college-football/scoreboard",
        "news": "https://site.api.espn.com/apis/site/v2/sports/football/college-football/news",
    },
    "NFL": {
        "scoreboard": "https://site.api.espn.com/apis/site/v2/sports/football/nfl/scoreboard",
        "news": "https://site.api.espn.com/apis/site/v2/sports/football/nfl/news",
        "injuries": "https://site.api.espn.com/apis/site/v2/sports/football/nfl/injuries",
    },
    "EPL": {
        "scoreboard": "https://site.api.espn.com/apis/site/v2/sports/soccer/eng.1/scoreboard",
        "news": "https://site.api.espn.com/apis/site/v2/sports/soccer/eng.1/news",
    },
    "UCL": {
        "scoreboard": "https://site.api.espn.com/apis/site/v2/sports/soccer/uefa.champions/scoreboard",
        "news": "https://site.api.espn.com/apis/site/v2/sports/soccer/uefa.champions/news",
    },
    "UEL": {
        "scoreboard": "https://site.api.espn.com/apis/site/v2/sports/soccer/uefa.europa/scoreboard",
        "news": "https://site.api.espn.com/apis/site/v2/sports/soccer/uefa.europa/news",
    },
    "LALIGA": {
        "scoreboard": "https://site.api.espn.com/apis/site/v2/sports/soccer/esp.1/scoreboard",
        "news": "https://site.api.espn.com/apis/site/v2/sports/soccer/esp.1/news",
    },
    "SERIEA": {
        "scoreboard": "https://site.api.espn.com/apis/site/v2/sports/soccer/ita.1/scoreboard",
        "news": "https://site.api.espn.com/apis/site/v2/sports/soccer/ita.1/news",
    },
    "BUNDESLIGA": {
        "scoreboard": "https://site.api.espn.com/apis/site/v2/sports/soccer/ger.1/scoreboard",
        "news": "https://site.api.espn.com/apis/site/v2/sports/soccer/ger.1/news",
    },
    "LIGUE1": {
        "scoreboard": "https://site.api.espn.com/apis/site/v2/sports/soccer/fra.1/scoreboard",
        "news": "https://site.api.espn.com/apis/site/v2/sports/soccer/fra.1/news",
    },
}

YOUTUBE_CHANNELS = [
    {"name": "SportsLine", "url": "https://www.youtube.com/@SportsLine/videos"},
    {"name": "BettingPros", "url": "https://www.youtube.com/@BettingPros/videos"},
    {"name": "The Action Network", "url": "https://www.youtube.com/@ActionNetworkHQ/videos"},
    {"name": "WagerTalk TV", "url": "https://www.youtube.com/@WagerTalk/videos"},
    {"name": "OddsShopper Sports Betting", "url": "https://www.youtube.com/@OddsShopper/videos"},
    {"name": "VSiN", "url": "https://www.youtube.com/@VSiNLive/videos"},
    {"name": "CashKeg", "url": "https://www.youtube.com/@CashKeg/videos"},
    {"name": "Circles Off", "url": "https://www.youtube.com/@CirclesOffHQ/videos"},
    {"name": "Bet the Process", "url": "https://www.youtube.com/@BetTheProcess/videos"},
    {"name": "Deep Dive Podcast", "url": "https://www.youtube.com/@DeepDivePodcast/videos"},
    {"name": "Shane Huang", "url": "https://www.youtube.com/@ShaneHuang88/videos"},
    {"name": "OddsJam", "url": "https://www.youtube.com/@OddsJam/videos"},
    {"name": "Josh Pate CFB", "url": "https://www.youtube.com/@JoshPateCFB/videos"},
    {"name": "Land Your Bets", "url": "https://www.youtube.com/@LandYourBets/videos"},
]


def american_to_implied(odds):
    if odds < 0:
        return abs(odds) / (abs(odds) + 100.0)
    return 100.0 / (odds + 100.0)


def american_to_decimal(odds):
    if odds < 0:
        return 1.0 + (100.0 / abs(odds))
    return 1.0 + (odds / 100.0)


def power_devig_prob(imp_target, imp_opp):
    """
    Power (Shin-style) devigging: solves for exponent k >= 1.0 such that imp_target^k + imp_opp^k = 1.0.
    Corrects for the Favorite-Longshot Bias where bookmakers pack disproportionate vig into underdogs.
    """
    if imp_target <= 0 or imp_opp <= 0 or (imp_target + imp_opp) <= 1.0:
        tot = imp_target + imp_opp
        return (imp_target / tot) if tot > 0 else 0.0
    lo, hi = 1.0, 5.0
    for _ in range(25):
        mid = (lo + hi) / 2.0
        val = (imp_target ** mid) + (imp_opp ** mid)
        if val > 1.0:
            lo = mid
        else:
            hi = mid
    k = (lo + hi) / 2.0
    return imp_target ** k


def compute_novig_ev(hr_price, sharp_price_target, sharp_price_opp):
    """Strips vig from sharp 2-way line via Power Devigging and calculates exact EV% and Quarter-Kelly%."""
    imp_target = american_to_implied(sharp_price_target)
    imp_opp = american_to_implied(sharp_price_opp)
    if (imp_target + imp_opp) <= 0:
        return 0.0, 0.0, 0.0
    fair_prob = power_devig_prob(imp_target, imp_opp)
    hr_dec = american_to_decimal(hr_price)
    ev_pct = ((fair_prob * hr_dec) - 1.0) * 100.0
    # Quarter Kelly fraction: 0.25 * ((b * p - q) / b)
    b = hr_dec - 1.0
    q = 1.0 - fair_prob
    full_kelly = ((b * fair_prob) - q) / b if b > 0 else 0.0
    q_kelly_pct = max(0.0, full_kelly * 0.25 * 100.0)
    return round(fair_prob * 100.0, 1), round(ev_pct, 2), round(q_kelly_pct, 1)


def get_docs_service():
    scopes = [
        "https://www.googleapis.com/auth/documents",
        "https://www.googleapis.com/auth/drive",
    ]
    if GCP_SA_JSON:
        creds_dict = json.loads(GCP_SA_JSON)
        creds = Credentials.from_service_account_info(creds_dict, scopes=scopes)
    else:
        creds = Credentials.from_service_account_file("credentials.json", scopes=scopes)
    return build("docs", "v1", credentials=creds)


def _select_tentpole_adjusted_line(entry):
    """
    For Tentpole Postseason Events (CFP Playoffs, Big Bowls, NFL Playoffs, NBA/NHL Playoffs & Cup,
    March Madness, Conference/Cup Championships), finds the highest-cash-flow directionally aligned
    adjusted/alternate line when standard main lines are too tightly priced to clear our regular floor.

    1. First scans live Hard Rock Bet `alt_rungs` (from OddsPapi at 0 extra credits) priced between -165 and +115
       (cash-flow sweet spot -130 to -160, avoiding heavy -190/-225 vig traps that erase 2+ wins on a loss),
       aligning with our top quant directional lean (Spread/ML side or Over/Under total) and ranking by
       Pinnacle no-vig EV%, football key-number crossings (3, 7, 10), and disciplined win probability.
    2. Falls back to mathematically stepping our highest-confidence quant candidate by a clean cash-flow cushion
       (+3.0pt football/basketball spread or ±3.0pt total at ~-150; ±0.5pt NHL/Soccer) tagged [ALT LINE]
       when live alt rungs aren't in the feed.
    """
    label = str(entry.get("label", "") or "").upper()
    a_name = str(entry.get("a_name", "") or "").strip()
    h_name = str(entry.get("h_name", "") or "").strip()
    cands = entry.get("candidates") or []
    alt_rungs = entry.get("alt_rungs") or []
    is_fb = label in ("CFB", "NFL")
    is_bball = label in ("NBA", "NCAAM")
    is_low_scoring = label == "NHL" or label in SOCCER_LABELS

    # Determine directional leans from our top quant candidates (even sub-threshold ones!)
    lean_team = None
    lean_team_score = 0
    lean_team_reasons = ""
    lean_tot_side = None
    lean_tot_score = 0
    lean_tot_reasons = ""

    for c in cands:
        sc = int(c.get("score", 0) or 0)
        pk = str(c.get("pick", "") or "")
        mkt = str(c.get("market", "") or "").lower()
        rs = str(c.get("reasons", "") or "")
        if "prop" in mkt:
            continue
        if "total" in mkt or re.match(r"^(?:over|under)\s+\d", pk, flags=re.I):
            m_td = re.match(r"^(Over|Under)\b", pk, flags=re.I)
            if m_td and sc > lean_tot_score:
                lean_tot_side = m_td.group(1).title()
                lean_tot_score = sc
                lean_tot_reasons = rs
        else:
            if sc > lean_team_score:
                low_pk = pk.lower()
                if h_name and h_name.lower() in low_pk:
                    lean_team = h_name
                elif a_name and a_name.lower() in low_pk:
                    lean_team = a_name
                if lean_team:
                    lean_team_score = sc
                    lean_team_reasons = rs

    # 1. Scan LIVE Hard Rock Bet alternate spreads & totals (-165 to +115 cash-flow band)
    best_live = None
    best_live_rank = (-999.0, -999.0)
    best_live_relaxed = None
    best_live_relaxed_rank = (-999.0, -999.0)
    main_sp_h = entry.get("main_spread")  # home spread float or None
    main_tot = entry.get("main_total")    # total float or None

    for rung in alt_rungs:
        r_kind = rung.get("kind")  # "spreads" or "totals"
        r_side = str(rung.get("side", "") or "").strip()
        r_pt = rung.get("point")
        r_price = rung.get("hr_price")
        if r_pt is None or r_price is None:
            continue
        # Cash-flow optimized alt band: -165 max juice (break-even <= 62.3%) to +115
        if r_price < -165 or r_price > 115:
            continue

        # Check alignment with our quant directional lean (prefer alt lines that BUY safety in our lean's direction)
        aligned = False
        safety_pts = 0.0
        lean_sc = 64
        lean_rs = ""

        if r_kind == "spreads":
            if lean_team and r_side.lower() == lean_team.lower():
                aligned = True
                lean_sc = max(64, lean_team_score)
                lean_rs = lean_team_reasons
            elif not lean_team and r_price <= -130:
                aligned = True
            if main_sp_h is not None:
                base_pt = main_sp_h if (h_name and r_side.lower() == h_name.lower()) else -main_sp_h
                safety_pts = float(r_pt) - float(base_pt)
            # Only buy safety (positive points cushion) or small favorite discount
            if safety_pts < 1.0 and r_price < -140:
                continue
            if safety_pts < 0.5 and not (lean_team and lean_team_score >= 70):
                continue
        elif r_kind == "totals":
            if lean_tot_side and r_side.lower() == lean_tot_side.lower():
                aligned = True
                lean_sc = max(64, lean_tot_score)
                lean_rs = lean_tot_reasons
            elif not lean_tot_side and r_price <= -130:
                aligned = True
            if main_tot is not None:
                safety_pts = (float(main_tot) - float(r_pt)) if r_side.lower() == "over" else (float(r_pt) - float(main_tot))
            if safety_pts < 1.0 and not is_low_scoring and r_price < -140:
                continue
            if safety_pts < 0.5 and not (lean_tot_side and lean_tot_score >= 70):
                continue
        else:
            continue

        if not aligned:
            continue

        # Implied & Pinnacle fair win probability
        hr_imp = (abs(r_price) / (abs(r_price) + 100.0)) if r_price < 0 else (100.0 / (r_price + 100.0))
        pin_fp = rung.get("pin_fair_prob")  # 0..1 or None
        ev_pct = rung.get("ev_pct")         # float % or None
        est_prob = float(pin_fp) if pin_fp is not None else min(0.66, hr_imp * 0.975)
        if est_prob < 0.54:
            continue
        # Reject extreme negative-EV alt traps when Pinnacle fair odds are available
        if ev_pct is not None and float(ev_pct) < -4.0:
            continue

        # Score the adjusted line for positive cash-flow compounding (EV% & key numbers first, not raw heavy juice)
        key_bonus = 0.0
        if is_fb and r_kind == "spreads" and main_sp_h is not None:
            base_pt = main_sp_h if (h_name and r_side.lower() == h_name.lower()) else -main_sp_h
            for kn in (-7.0, -3.0, 0.0, 3.0, 7.0, 10.0):
                if base_pt < kn < float(r_pt):
                    key_bonus += 3.0

        ev_val = float(ev_pct) if ev_pct is not None else -1.5
        ev_bonus = max(-6.0, min(8.0, ev_val))
        # Sweet spot: -130 to -160 balances high hit rate with ~0.63U-0.77U return per win
        if -160 <= r_price <= -130:
            odds_pref = 3.5
        elif -129 <= r_price <= 115:
            odds_pref = 2.0
        else:  # -165 to -161
            odds_pref = 1.0
        prob_term = (est_prob - 0.54) * 35.0
        rank_val = (ev_bonus * 4.0) + key_bonus + odds_pref + prob_term + (lean_sc - 65) * 0.45

        conf_sc = max(78, min(89, int(round(72 + (est_prob - 0.54) * 75 + min(4.0, key_bonus) + max(0.0, ev_bonus * 0.8)))))
        if r_kind == "spreads":
            pt_fmt = f"{float(r_pt):+g}"
            pick_str = f"{r_side} {pt_fmt} ({r_price:+d})"
            mkt_lbl = "Alt Spread [ALT LINE]"
        else:
            pick_str = f"{r_side} {float(r_pt):g} ({r_price:+d})"
            mkt_lbl = "Alt Total [ALT LINE]"
        r_parts = [f"HRB Live Alt Line ({safety_pts:+.1f}pt cushion)" if safety_pts > 0 else "HRB Live Alt Line"]
        if pin_fp is not None:
            r_parts.append(f"Pinnacle Fair {pin_fp*100:.1f}%")
        if ev_pct is not None and ev_pct >= -2.5:
            r_parts.append(f"EV {ev_pct:+.1f}%")
        if key_bonus > 0:
            r_parts.append("Crosses Football Key Number(s)")
        if lean_rs:
            r_parts.append(f"Aligned Quant Lean: {lean_rs[:110]}")
        cand_obj = {
            "score": conf_sc,
            "pick": pick_str,
            "market": mkt_lbl,
            "reasons": ", ".join(r_parts),
            "is_alt_line": True,
        }

        is_clean_ev = (ev_pct is None) or (float(ev_pct) >= -2.5)
        if is_clean_ev:
            if (rank_val, est_prob) > best_live_rank:
                best_live_rank = (rank_val, est_prob)
                best_live = cand_obj
        else:
            if (rank_val, est_prob) > best_live_relaxed_rank:
                best_live_relaxed_rank = (rank_val, est_prob)
                best_live_relaxed = cand_obj

    if best_live is not None:
        return best_live
    if best_live_relaxed is not None:
        return best_live_relaxed

    # 2. Deterministic Stepped Alternate-Line Fallback (when OddsPapi alt rungs weren't available for this event)
    # Choose the stronger directional lean (Side vs Total) and step by a cash-flow cushion (~ -150 fair range)
    use_total = (lean_tot_side is not None) and (lean_tot_score >= lean_team_score) and (main_tot is not None)
    if not use_total and lean_team and main_sp_h is not None:
        base_pt = main_sp_h if (h_name and lean_team.lower() == h_name.lower()) else -main_sp_h
        step_pts = 3.0 if is_fb else (3.0 if is_bball else 0.5)
        # Snap to .5 hook so alt spread never pushes
        alt_pt = round((base_pt + step_pts) * 2.0) / 2.0
        if alt_pt == int(alt_pt):
            alt_pt += 0.5
        est_odds = -150 if is_fb else (-155 if is_bball else -150)
        pick_str = f"{lean_team} {alt_pt:+g} ({est_odds:+d})"
        r_str = f"Tentpole Adjusted Spread (+{alt_pt - base_pt:.1f}pt cushion vs {base_pt:+g}; verify exact HRB alt price)"
        if lean_team_reasons:
            r_str += f", {lean_team_reasons[:110]}"
        return {
            "score": max(78, min(85, lean_team_score + 8)),
            "pick": pick_str,
            "market": "Alt Spread [ALT LINE]",
            "reasons": r_str,
            "is_alt_line": True,
        }

    if main_tot is not None:
        t_side = lean_tot_side or "Under"
        step_pts = 3.0 if is_fb else (3.0 if is_bball else 0.5)
        alt_tot = (float(main_tot) - step_pts) if t_side == "Over" else (float(main_tot) + step_pts)
        alt_tot = round(alt_tot * 2.0) / 2.0
        if alt_tot == int(alt_tot):
            alt_tot += 0.5 if t_side == "Under" else -0.5
        est_odds = -150 if is_fb else -155
        pick_str = f"{t_side} {alt_tot:g} ({est_odds:+d})"
        r_str = f"Tentpole Adjusted Total ({step_pts:+.1f}pt cushion vs {float(main_tot):g}; verify exact HRB alt price)"
        if lean_tot_reasons:
            r_str += f", {lean_tot_reasons[:110]}"
        return {
            "score": max(78, min(85, max(70, lean_tot_score) + 8)),
            "pick": pick_str,
            "market": "Alt Total [ALT LINE]",
            "reasons": r_str,
            "is_alt_line": True,
        }

    # Final fallback: pick best available candidate if lines were ML-only
    if cands:
        top_c = max(cands, key=lambda c: int(c.get("score", 0) or 0))
        return {
            "score": max(78, int(top_c.get("score", 78) or 78)),
            "pick": top_c["pick"],
            "market": f"{top_c.get('market', 'Best Market')} [ALT LINE]",
            "reasons": f"Tentpole Top Market, {top_c.get('reasons', '')}".strip(", "),
            "is_alt_line": True,
        }
    return None


def _build_marquee_best_bet_lines(marquee_meta):
    """
    For every detected marquee/primetime game, pick the single highest-confidence bet across
    ALL scanned markets (Full-Game ML/Spread/Total, 1H Spread/Total, Player Props, and Prop Steam).
    - Emits [MARQUEE BEST BET] ONLY if a candidate clears its calibrated market floor:
      * Spread / Game Total backed by proven winning pillar (HRB Stale Line / L5 Form / Sharp Steam): >= 74%
      * Moneyline / Other: >= 78%
      * Player Prop: >= 80% (Pinnacle/HRB sharp discrepancy) or >= 86% (ESPN-only L10 prop)
    - For Tentpole Postseason Events (CFP Playoffs, Big Bowls, NFL/NBA/NHL Playoffs, March Madness,
      Championships & Cup Finals), if no main market clears the floor, automatically dials in the
      highest-confidence directionally aligned adjusted/alternate line ([ALT LINE]) so every big event
      always delivers a confident wager instead of skipping.
    - Otherwise emits [MARQUEE SKIP] so the curator omits regular-season coin flips cleanly.
    """
    best_lines = []
    for entry in (marquee_meta or {}).values():
        cands = entry.get("candidates") or []
        label = entry.get("label", "")
        slot_tag = entry.get("slot_tag", "[WINDOW 5: 6:30-9:00 PM PRIMETIME]")
        time_est = entry.get("time_est", "TBD EST")
        matchup = entry.get("matchup", "")
        reason = entry.get("reason", "Marquee")
        rec_str = entry.get("rec_str", "")
        odds_summary = entry.get("odds_summary", "")
        is_tentpole = bool(entry.get("is_tentpole"))
        tentpole_badge = str(entry.get("tentpole_badge", "") or "").strip()

        def _cand_min_floor(c):
            mkt_s = str(c.get("market", "") or "")
            is_p = "prop" in mkt_s.lower()
            is_sp = is_p and bool(quant_signals.SHARP_PROP_BACKED_RE.search(str(c.get("reasons", "") or "")))
            return quant_signals.get_min_conf_floor(
                c.get("pick", ""),
                reasons_txt=c.get("reasons", ""),
                is_prop=is_p,
                is_sharp_prop=is_sp,
                sport=label,
            )

        qualified = [c for c in cands if int(c.get("score", 0)) >= _cand_min_floor(c)]
        chosen = None
        if qualified:
            chosen = max(
                qualified,
                key=lambda c: (
                    int(c.get("score", 0)) - _cand_min_floor(c),
                    int(c.get("score", 0)),
                    1 if c.get("market") in ("Full Game", "Game Total") else 0,
                ),
            )
        elif is_tentpole:
            chosen = _select_tentpole_adjusted_line(entry)

        if chosen:
            b_score = int(chosen.get("score", 0))
            sc_val, sc_bar, sc_tier = _format_confidence_meter(b_score, min_floor=_cand_min_floor(chosen))
            gl_parts = [p for p in (rec_str, odds_summary) if p]
            gl_str = " | ".join(gl_parts) if gl_parts else matchup
            badge_str = f" [{tentpole_badge}]" if tentpole_badge else ""
            alt_str = " [ALT LINE]" if chosen.get("is_alt_line") else ""
            best_lines.append(
                f"- [MARQUEE BEST BET] [{label}] {slot_tag} ({time_est}) {matchup} ({reason}) -> "
                f"{chosen['pick']} [{chosen.get('market', 'Best Market')}]{badge_str}{alt_str} "
                f"[CONFIDENCE METER: {sc_val}% | {sc_bar} | {sc_tier} -> Top Play: {chosen['pick']} ({chosen.get('reasons', 'Top Marquee Market')})] "
                f"| Game & Line: {gl_str}"
            )
        elif not cands:
            best_lines.append(
                f"- [MARQUEE SKIP] [{label}] ({time_est}) {matchup} ({reason}) -> No playable market cleared calibrated floor — SKIP"
            )
        else:
            best = max(cands, key=lambda c: int(c.get("score", 0)))
            b_score = int(best.get("score", 0))
            req_f = _cand_min_floor(best)
            best_lines.append(
                f"- [MARQUEE SKIP] [{label}] ({time_est}) {matchup} ({reason}) -> "
                f"Highest market ({best.get('pick', 'N/A')}) scored {b_score}% (<{req_f}% calibrated floor) — SKIP"
            )
    return best_lines


def _format_est_slot_and_time(iso_utc_str):
    """Converts an ISO UTC commence_time string into (slot_tag, time_est_str) matching ESPN quant formatting."""
    est_tz = datetime.timezone(datetime.timedelta(hours=-5))
    time_est_str = "TBD EST"
    slot_tag = "[WINDOW 5: 6:30-9:00 PM PRIMETIME]"
    if not iso_utc_str:
        return slot_tag, time_est_str
    try:
        dt_utc = datetime.datetime.fromisoformat(str(iso_utc_str).replace("Z", "+00:00"))
        dt_est = dt_utc.astimezone(est_tz)
        time_est_str = dt_est.strftime("%I:%M %p EST").lstrip("0")
        hr_dec = dt_est.hour + dt_est.minute / 60.0
        if hr_dec < 9.5:
            slot_tag = "[WINDOW 1: 7:30 AM EARLY MORNING]"
        elif hr_dec < 11.75:
            slot_tag = "[WINDOW 2: 10:00 AM LATE MORNING]"
        elif hr_dec < 14.75:
            slot_tag = "[WINDOW 3: 12:00-2:30 PM EARLY AFTERNOON]"
        elif hr_dec < 18.25:
            slot_tag = "[WINDOW 4: 3:00-6:00 PM LATE AFTERNOON]"
        elif hr_dec < 21.25:
            slot_tag = "[WINDOW 5: 6:30-9:00 PM PRIMETIME]"
        else:
            slot_tag = "[WINDOW 6: 9:30 PM+ LATE NIGHT]"
    except Exception:
        pass
    return slot_tag, time_est_str


def _norm_player_key(name):
    """Canonical lowercase alphanumeric player name key (handles 'Last, First' and strips Jr/Sr/II/III/IV)."""
    s = str(name or "").strip()
    if "," in s:
        parts = [p.strip() for p in s.split(",", 1)]
        if parts[0] and parts[1]:
            s = f"{parts[1]} {parts[0]}"
    s = s.lower()
    s = re.sub(r"\b(jr|sr|ii|iii|iv|v)\b\.?", "", s)
    return " ".join(re.findall(r"[a-z0-9]+", s))


_DISTINCTIVE_SCHOOL_TOKENS = {
    "state", "tech", "central", "southern", "northern", "eastern", "western",
    "international", "atlantic", "coast", "coastal", "pacific", "christian",
    "methodist", "baptist", "lutheran", "poly", "valley", "city", "metro",
}


def _team_pair_match_score(espn_toks, hrb_toks):
    """Returns Jaccard overlap score (>0) if team token sets plausibly refer to the same team, else 0.0."""
    if not espn_toks or not hrb_toks:
        return 0.0
    common = espn_toks & hrb_toks
    if not common:
        return 0.0
    # Prevent college collisions like "Michigan" vs "Michigan State" or "Oklahoma" vs "Oklahoma State"
    for dt in _DISTINCTIVE_SCHOOL_TOKENS:
        if (dt in espn_toks) != (dt in hrb_toks):
            return 0.0
    return len(common) / float(len(espn_toks | hrb_toks))


def _lookup_hrb_game_odds(hrb_game_map, label, a_name, h_name):
    """Matches an ESPN game (label, away, home) to its live Hard Rock Bet bulk odds entry."""
    if not hrb_game_map:
        return None
    entries = hrb_game_map.get(str(label or "").upper()) or []
    if not entries:
        return None
    a_toks = _norm_team_key(a_name)
    h_toks = _norm_team_key(h_name)
    if not a_toks or not h_toks:
        return None
    best_entry = None
    best_score = 0.0
    for ent in entries:
        sa = _team_pair_match_score(a_toks, ent["a_toks"])
        sh = _team_pair_match_score(h_toks, ent["h_toks"])
        if sa > 0.0 and sh > 0.0:
            comb = sa + sh
            if comb > best_score:
                best_score = comb
                best_entry = ent
    return best_entry


def _extract_hrb_game_entry(g, hr_book):
    """Extracts live Hard Rock Bet ML, Spread, and Total numbers from a single Odds API game object."""
    home = g.get("home_team") or ""
    away = g.get("away_team") or ""
    h_toks = _norm_team_key(home)
    a_toks = _norm_team_key(away)
    entry = {
        "home": home,
        "away": away,
        "h_toks": h_toks,
        "a_toks": a_toks,
        "h_ml": None,
        "a_ml": None,
        "d_ml": None,
        "h_sp": None,
        "h_sp_odds": None,
        "a_sp_odds": None,
        "t_line": None,
        "t_over_odds": None,
        "t_under_odds": None,
    }
    for m in hr_book.get("markets", []) or []:
        mk = m.get("key")
        outs = m.get("outcomes", []) or []
        if mk == "h2h":
            for o in outs:
                nm = o.get("name", "")
                pr = _safe_int_odds(o.get("price"))
                if pr is None:
                    continue
                if nm == home or (nm != away and nm.lower() != "draw" and _team_pair_match_score(h_toks, _norm_team_key(nm)) > 0):
                    entry["h_ml"] = pr
                elif nm == away or (nm.lower() != "draw" and _team_pair_match_score(a_toks, _norm_team_key(nm)) > 0):
                    entry["a_ml"] = pr
                elif nm.lower() == "draw":
                    entry["d_ml"] = pr
        elif mk == "spreads":
            for o in outs:
                nm = o.get("name", "")
                pt = _safe_float_line(o.get("point"))
                pr = _safe_int_odds(o.get("price"))
                if nm == home or (nm != away and _team_pair_match_score(h_toks, _norm_team_key(nm)) > 0):
                    if pt is not None:
                        entry["h_sp"] = pt
                    if pr is not None:
                        entry["h_sp_odds"] = pr
                elif nm == away or _team_pair_match_score(a_toks, _norm_team_key(nm)) > 0:
                    if pt is not None and entry["h_sp"] is None:
                        entry["h_sp"] = -pt
                    if pr is not None:
                        entry["a_sp_odds"] = pr
        elif mk == "totals":
            for o in outs:
                nm = str(o.get("name", "")).strip().lower()
                pt = _safe_float_line(o.get("point"))
                pr = _safe_int_odds(o.get("price"))
                if pt is not None and entry["t_line"] is None:
                    entry["t_line"] = pt
                if nm == "over" and pr is not None:
                    entry["t_over_odds"] = pr
                elif nm == "under" and pr is not None:
                    entry["t_under_odds"] = pr
    return entry


ODDS_API_CACHE_PATH = os.path.join(os.path.dirname(os.path.abspath(__file__)), "odds_api_cache.json")
ODDS_API_DAILY_PACE_CREDITS = 15
PRIMETIME_US_SPORTS = (
    "basketball_nba",
    "icehockey_nhl",
    "americanfootball_nfl",
    "americanfootball_ncaaf",
)


def _load_odds_api_cache():
    try:
        if os.path.exists(ODDS_API_CACHE_PATH):
            with open(ODDS_API_CACHE_PATH, "r", encoding="utf-8") as cf:
                data = json.load(cf)
                if isinstance(data, dict):
                    return data
    except Exception:
        pass
    return {}


def _save_odds_api_cache(cache_obj):
    try:
        with open(ODDS_API_CACHE_PATH, "w", encoding="utf-8") as cf:
            json.dump(cache_obj, cf)
    except Exception:
        pass


def _days_remaining_in_utc_month(now_utc):
    days_in_month = calendar.monthrange(now_utc.year, now_utc.month)[1]
    return max(1, days_in_month - now_utc.day)


def _rebuild_hrb_game_map_from_bulk(bulk_cache):
    hrb_game_map = {}
    for _sport_key, sport_lbl, games in bulk_cache or []:
        for g in games or []:
            books = g.get("bookmakers", []) or []
            hr_book = next((b for b in books if b.get("key") == "hardrockbet"), None)
            if not hr_book:
                continue
            ent = _extract_hrb_game_entry(g, hr_book)
            hrb_game_map.setdefault(sport_lbl, []).append(ent)
    return hrb_game_map


def _should_run_primetime_odds_api_refresh(cache, now_utc, est_today_str):
    """
    Allows 1 bonus 5PM+ EST refresh of core US primetime sports ONLY when
    remaining monthly credits are strictly ahead of the 15-credit/day pace.
    """
    est_now = now_utc.astimezone(datetime.timezone(datetime.timedelta(hours=-5)))
    if est_now.hour < 17:
        return False
    if cache.get("est_date") != est_today_str:
        return False
    if cache.get("last_primetime_fetch_utc"):
        return False
    rem_c = cache.get("remaining_credits")
    if rem_c is None:
        return False
    days_left = _days_remaining_in_utc_month(now_utc)
    return int(rem_c) > (days_left * ODDS_API_DAILY_PACE_CREDITS + ODDS_API_DAILY_PACE_CREDITS)


def _fetch_hrb_bulk_and_prop_overlay(now_utc, cutoff_utc, est_today_str):
    """
    Runs The Odds API bulk game fetch (bookmakers=hardrockbet + 6 sharp books) with a
    daily local cache (odds_api_cache.json) so 500 free monthly credits last all month:
    - Morning run (1st pull of the EST day): fresh bulk lines across all active sports (~11-17 cr).
    - Midday / settlement-triggered reruns: 0-credit cache hit.
    - 5:00 PM+ EST primetime run: optional refresh of remaining NBA/NHL/NFL/CFB games ONLY
      when remaining_credits > days_left_in_month * 15 + 15.
    - Hybrid split: skips expensive per-event props (7-8 cr/game) whenever ODDSPAPI_API_KEY
      is configured, letting OddsPapi supply 1H & player props at 1 req/fixture instead.
    """
    hrb_game_map = {}
    hrb_prop_map = {}
    bulk_cache = []
    prop_event_cache = []
    fetch_errors = []
    rem_quota = None
    odds_api_meta = {"cached": False, "cache_age_min": 0, "mode": "disabled"}

    if not ODDS_API_KEY:
        return hrb_game_map, hrb_prop_map, bulk_cache, prop_event_cache, rem_quota, fetch_errors, odds_api_meta

    cur_month_utc = now_utc.strftime("%Y-%m")
    cache = _load_odds_api_cache()
    if cache.get("month") != cur_month_utc:
        cache = {"month": cur_month_utc}

    # Short-circuit if we already know this UTC month's Odds API quota is exhausted (resets 1st of month UTC)
    if cache.get("remaining_credits") == 0 and not cache.get("bulk_cache"):
        odds_api_meta["mode"] = "exhausted"
        return hrb_game_map, hrb_prop_map, bulk_cache, prop_event_cache, 0, fetch_errors, odds_api_meta

    have_today_cache = (
        cache.get("est_date") == est_today_str
        and isinstance(cache.get("bulk_cache"), list)
        and len(cache.get("bulk_cache")) > 0
    )
    do_primetime_refresh = have_today_cache and _should_run_primetime_odds_api_refresh(cache, now_utc, est_today_str)

    # 0-credit cache hit for midday / settlement reruns (and evening runs when not ahead of monthly pace)
    if have_today_cache and not do_primetime_refresh:
        bulk_cache = [tuple(x) for x in cache.get("bulk_cache", [])]
        hrb_game_map = _rebuild_hrb_game_map_from_bulk(bulk_cache)
        rem_quota = cache.get("remaining_credits")
        age_min = 0
        last_ts = cache.get("last_primetime_fetch_utc") or cache.get("last_full_fetch_utc") or ""
        if last_ts:
            try:
                age_min = max(0, int((now_utc - datetime.datetime.fromisoformat(last_ts)).total_seconds() // 60))
            except Exception:
                age_min = 0
        odds_api_meta = {"cached": True, "cache_age_min": age_min, "mode": "cached"}
        return hrb_game_map, hrb_prop_map, bulk_cache, prop_event_cache, rem_quota, fetch_errors, odds_api_meta

    if cache.get("remaining_credits") == 0:
        odds_api_meta["mode"] = "exhausted"
        return hrb_game_map, hrb_prop_map, bulk_cache, prop_event_cache, 0, fetch_errors, odds_api_meta

    # Phase 1: Bulk game odds across either all active sports (morning) or core US primetime sports (5PM+ bonus)
    sports_to_scan = list(PRIMETIME_US_SPORTS) if do_primetime_refresh else list(SPORTS_ODDS_KEYS)
    existing_by_sport = {x[0]: tuple(x) for x in cache.get("bulk_cache", [])} if do_primetime_refresh else {}
    per_sport_prop_candidates = []
    quota_exhausted = False

    for sport_key in sports_to_scan:
        sport_lbl = SPORT_KEY_TO_LABEL.get(sport_key, sport_key.upper())
        # 0-credit pre-check: /v4/sports/{sport}/events is FREE in The Odds API and prevents spending credits on off-days
        try:
            ev_check_url = f"https://api.the-odds-api.com/v4/sports/{sport_key}/events"
            ev_check_resp = requests.get(ev_check_url, params={"apiKey": ODDS_API_KEY}, timeout=10)
            if ev_check_resp.status_code == 200:
                upcoming = [
                    e
                    for e in ev_check_resp.json()
                    if e.get("commence_time")
                    and now_utc
                    <= datetime.datetime.fromisoformat(e["commence_time"].replace("Z", "+00:00"))
                    <= cutoff_utc
                ]
                if not upcoming:
                    continue
            elif ev_check_resp.status_code in (404, 422):
                # Sport out of season / unavailable — skip without calling /odds/
                continue
            elif ev_check_resp.status_code in (401, 429):
                err_msg = f"- [{sport_key}] Odds API events auth/quota HTTP {ev_check_resp.status_code}: {str(getattr(ev_check_resp, 'text', ''))[:140]}"
                print(err_msg)
                fetch_errors.append(err_msg)
                if "OUT_OF_USAGE_CREDITS" in str(getattr(ev_check_resp, "text", "")):
                    quota_exhausted = True
                    rem_quota = 0
                break
        except Exception:
            pass

        url = f"https://api.the-odds-api.com/v4/sports/{sport_key}/odds/"
        params = {
            "apiKey": ODDS_API_KEY,
            "markets": MARKETS_BY_SPORT.get(sport_key, "h2h,spreads,totals"),
            "oddsFormat": "american",
            "bookmakers": "hardrockbet," + ",".join(SHARP_BOOK_KEYS),
        }
        try:
            resp = requests.get(url, params=params, timeout=15)
            hdr_rem = resp.headers.get("x-requests-remaining")
            if hdr_rem is not None and str(hdr_rem).strip() != "":
                try:
                    rem_quota = int(float(hdr_rem))
                except Exception:
                    pass
            if resp.status_code != 200:
                err_msg = f"- [{sport_key}] Odds API bulk HTTP {resp.status_code}: {str(getattr(resp, 'text', ''))[:160]}"
                print(err_msg)
                fetch_errors.append(err_msg)
                if resp.status_code in (401, 429):
                    if "OUT_OF_USAGE_CREDITS" in str(getattr(resp, "text", "")):
                        quota_exhausted = True
                        rem_quota = 0
                    break
                continue
            games = resp.json() or []
            if do_primetime_refresh:
                existing_by_sport[sport_key] = (sport_key, sport_lbl, games)
            else:
                bulk_cache.append((sport_key, sport_lbl, games))

            todays_evs = []
            for g in games:
                books = g.get("bookmakers", []) or []
                hr_book = next((b for b in books if b.get("key") == "hardrockbet"), None)
                if not hr_book:
                    continue
                ent = _extract_hrb_game_entry(g, hr_book)
                if not do_primetime_refresh:
                    hrb_game_map.setdefault(sport_lbl, []).append(ent)

                commence = g.get("commence_time", "")
                event_id = g.get("id")
                home = g.get("home_team", "")
                away = g.get("away_team", "")
                if commence and event_id and sport_key in PROP_MARKETS_BY_SPORT:
                    try:
                        c_dt = datetime.datetime.fromisoformat(commence.replace("Z", "+00:00"))
                        if now_utc <= c_dt <= cutoff_utc:
                            c_est_str = c_dt.astimezone(datetime.timezone(datetime.timedelta(hours=-5))).strftime("%Y-%m-%d")
                            is_today_est = (c_est_str == est_today_str)
                            slot_tag, time_est_str = _format_est_slot_and_time(commence)
                            sp_abs = abs(ent["h_sp"]) if ent["h_sp"] is not None else 9.0
                            prio = (100 if is_today_est else 0) + (20 if "WINDOW 5" in slot_tag else 0) - sp_abs
                            todays_evs.append((prio, event_id, away, home, slot_tag, time_est_str, is_today_est))
                    except Exception:
                        pass

            if todays_evs:
                todays_evs.sort(key=lambda x: x[0], reverse=True)
                per_sport_prop_candidates.append((sport_key, sport_lbl, todays_evs))
        except Exception as exc:
            fetch_errors.append(f"- [{sport_key}] Odds fetch error: {exc}")

    if do_primetime_refresh:
        bulk_cache = list(existing_by_sport.values())
        hrb_game_map = _rebuild_hrb_game_map_from_bulk(bulk_cache)
        cache["bulk_cache"] = [list(x) for x in bulk_cache]
        cache["last_primetime_fetch_utc"] = now_utc.isoformat()
        if rem_quota is not None:
            cache["remaining_credits"] = rem_quota
        _save_odds_api_cache(cache)
        odds_api_meta = {"cached": False, "cache_age_min": 0, "mode": "primetime"}
    else:
        if bulk_cache:
            cache = {
                "month": cur_month_utc,
                "est_date": est_today_str,
                "last_full_fetch_utc": now_utc.isoformat(),
                "last_primetime_fetch_utc": "",
                "remaining_credits": rem_quota,
                "bulk_cache": [list(x) for x in bulk_cache],
            }
            _save_odds_api_cache(cache)
            odds_api_meta = {"cached": False, "cache_age_min": 0, "mode": "morning"}
        elif quota_exhausted:
            cache = {
                "month": cur_month_utc,
                "est_date": est_today_str,
                "last_full_fetch_utc": now_utc.isoformat(),
                "last_primetime_fetch_utc": "",
                "remaining_credits": 0,
                "bulk_cache": [],
            }
            _save_odds_api_cache(cache)
            odds_api_meta = {"cached": False, "cache_age_min": 0, "mode": "exhausted"}

    # Phase 2: Per-event 1H & Player Props on The Odds API ONLY when OddsPapi is NOT configured
    # (when ODDSPAPI_API_KEY is set, hybrid mode fetches all 1H & player props from OddsPapi to save 45-75 cr/run)
    if not ODDSPAPI_API_KEY and rem_quota is not None and rem_quota > 80:
        for sport_key, sport_lbl, todays_evs in per_sport_prop_candidates:
            if rem_quota <= 80:
                break
            max_scan = 4 if rem_quota > 250 else 3
            for _prio, ev_id, away, home, ev_slot_tag, ev_time_est, ev_is_today_est in todays_evs[:max_scan]:
                if rem_quota <= 80:
                    break
                ev_url = f"https://api.the-odds-api.com/v4/sports/{sport_key}/events/{ev_id}/odds"
                ev_params = {
                    "apiKey": ODDS_API_KEY,
                    "markets": PROP_MARKETS_BY_SPORT[sport_key],
                    "oddsFormat": "american",
                    "bookmakers": "hardrockbet,pinnacle,fanduel,draftkings",
                }
                try:
                    p_resp = requests.get(ev_url, params=ev_params, timeout=15)
                    p_hdr_rem = p_resp.headers.get("x-requests-remaining")
                    if p_hdr_rem is not None and str(p_hdr_rem).strip() != "":
                        try:
                            rem_quota = int(float(p_hdr_rem))
                        except Exception:
                            pass
                    if p_resp.status_code != 200:
                        err_msg = f"- [{sport_key} PROP] Odds API event HTTP {p_resp.status_code}: {str(getattr(p_resp, 'text', ''))[:140]}"
                        print(err_msg)
                        fetch_errors.append(err_msg)
                        if p_resp.status_code in (401, 429):
                            rem_quota = 0
                            break
                        continue
                    p_data = p_resp.json() or {}
                    prop_event_cache.append((sport_key, sport_lbl, ev_id, away, home, ev_slot_tag, ev_time_est, ev_is_today_est, p_data))

                    ev_books = p_data.get("bookmakers", []) or []
                    hr_p = next((b for b in ev_books if b.get("key") == "hardrockbet"), None)
                    if not hr_p:
                        continue
                    for m in hr_p.get("markets", []) or []:
                        espn_pname = ODDS_API_PROP_TO_ESPN.get(m.get("key"))
                        if not espn_pname:
                            continue
                        for o in m.get("outcomes", []) or []:
                            player = o.get("description", "")
                            side = str(o.get("name", "")).strip().lower()
                            pt = _safe_float_line(o.get("point"))
                            pr = _safe_int_odds(o.get("price"))
                            pkey = _norm_player_key(player)
                            if not pkey or pt is None or pr is None:
                                continue
                            rec = hrb_prop_map.setdefault((sport_lbl, pkey, espn_pname), {})
                            if side == "over":
                                rec["over_line"] = pt
                                rec["over_odds"] = pr
                            elif side == "under":
                                rec["under_line"] = pt
                                rec["under_odds"] = pr
                except Exception:
                    continue

    return hrb_game_map, hrb_prop_map, bulk_cache, prop_event_cache, rem_quota, fetch_errors, odds_api_meta


def fetch_hardrock_odds_and_props():
    game_lines = []
    prop_lines = []
    now_utc = datetime.datetime.now(datetime.timezone.utc)
    cutoff_utc = now_utc + datetime.timedelta(hours=36)
    est_today_str = now_utc.astimezone(datetime.timezone(datetime.timedelta(hours=-5))).strftime("%Y-%m-%d")
    pillar_weights, _ = quant_signals.load_shadow_pillar_weights()

    # 1. Fetch live Hard Rock Bet bulk game lines (cached 1x/day morning + pace-guarded 5PM primetime refresh)
    #    so every ESPN quant matchup, total, and player prop is scored & priced on ACTUAL Hard Rock Bet odds.
    hrb_game_map, hrb_prop_map, bulk_cache, prop_event_cache, rem_quota, fetch_errors, odds_api_meta = _fetch_hrb_bulk_and_prop_overlay(
        now_utc, cutoff_utc, est_today_str
    )
    provider = "the-odds-api"
    oddspapi_meta = None
    primary_error = ""

    # 1b. Hybrid Split & Fallback with $0 OddsPapi v4:
    #     - When The Odds API succeeded for bulk game lines AND OddsPapi is configured, pull 1H + Player Props
    #       from OddsPapi (1 req/fixture vs 7-8 Odds API credits/game) while keeping The Odds API's 6-book bulk lines.
    #     - When The Odds API is disabled, at 0 credits, or returned 0 games, fall back fully to OddsPapi.
    if ODDSPAPI_API_KEY:
        if not hrb_game_map and not bulk_cache:
            primary_error = fetch_errors[0].lstrip("- ").strip() if fetch_errors else ""
            op_games, op_props, op_bulk, op_prop_evs, op_meta, op_errors = oddspapi_client.fetch_oddspapi_bulk_and_prop_overlay(
                api_key=ODDSPAPI_API_KEY,
                now_utc=now_utc,
                cutoff_utc=cutoff_utc,
                est_today_str=est_today_str,
                extract_hrb_entry_fn=_extract_hrb_game_entry,
                format_slot_fn=_format_est_slot_and_time,
            )
            provider = "oddspapi"
            oddspapi_meta = op_meta
            hrb_game_map = op_games
            hrb_prop_map = op_props
            bulk_cache = op_bulk
            prop_event_cache = op_prop_evs
            rem_quota = op_meta.get("remaining_requests") if isinstance(op_meta, dict) else None
            fetch_errors = op_errors
        elif not prop_event_cache:
            _op_games, op_props, _op_bulk, op_prop_evs, op_meta, op_errors = oddspapi_client.fetch_oddspapi_bulk_and_prop_overlay(
                api_key=ODDSPAPI_API_KEY,
                now_utc=now_utc,
                cutoff_utc=cutoff_utc,
                est_today_str=est_today_str,
                extract_hrb_entry_fn=_extract_hrb_game_entry,
                format_slot_fn=_format_est_slot_and_time,
            )
            provider = "hybrid"
            oddspapi_meta = op_meta
            hrb_prop_map = op_props
            prop_event_cache = op_prop_evs
            if op_errors:
                fetch_errors.extend(op_errors)

    # 2. Run ESPN Quantitative & Marquee/Primetime Detector with Live Hard Rock Bet Odds Overlay
    overlay_stats = {"games_matched": 0, "props_matched": 0}
    espn_quant_games, espn_quant_props, marquee_meta = fetch_espn_quant_matchups_and_props(
        return_marquee_meta=True,
        hrb_game_map=hrb_game_map,
        hrb_prop_map=hrb_prop_map,
        overlay_stats=overlay_stats,
    )

    # 3. Emit visible Odds provider quota & live Hard Rock Bet overlay coverage banner
    hrb_total_games = sum(len(v) for v in hrb_game_map.values())
    if provider == "oddspapi" and isinstance(oddspapi_meta, dict):
        op_rem = oddspapi_meta.get("remaining_requests")
        op_lim = oddspapi_meta.get("monthly_limit", oddspapi_client.ODDSPAPI_MONTHLY_LIMIT)
        cache_tag = f" cached {oddspapi_meta.get('cache_age_min', 0)}m" if oddspapi_meta.get("cached") else ""
        quota_banner = (
            f"- [ODDSPAPI QUOTA: {op_rem}/{op_lim} req remaining{cache_tag} | HRB Live Overlay: "
            f"{overlay_stats['games_matched']}/{hrb_total_games} games matched, "
            f"{overlay_stats['props_matched']}/{len(hrb_prop_map)} props matched]"
        )
    elif provider == "hybrid" and isinstance(oddspapi_meta, dict):
        quota_str = str(rem_quota) if rem_quota is not None else "unknown"
        oa_cache_tag = f" cached {odds_api_meta.get('cache_age_min', 0)}m" if odds_api_meta.get("cached") else (
            " primetime refresh" if odds_api_meta.get("mode") == "primetime" else ""
        )
        op_rem = oddspapi_meta.get("remaining_requests")
        op_lim = oddspapi_meta.get("monthly_limit", oddspapi_client.ODDSPAPI_MONTHLY_LIMIT)
        op_cache_tag = f" cached {oddspapi_meta.get('cache_age_min', 0)}m" if oddspapi_meta.get("cached") else ""
        quota_banner = (
            f"- [HYBRID QUOTA: OddsAPI {quota_str} cr{oa_cache_tag} + OddsPapi {op_rem}/{op_lim} req{op_cache_tag} | "
            f"HRB Live Overlay: {overlay_stats['games_matched']}/{hrb_total_games} games matched, "
            f"{overlay_stats['props_matched']}/{len(hrb_prop_map)} props matched]"
        )
    else:
        quota_str = str(rem_quota) if rem_quota is not None else ("disabled" if not ODDS_API_KEY else "unknown")
        oa_cache_tag = f" cached {odds_api_meta.get('cache_age_min', 0)}m" if odds_api_meta.get("cached") else ""
        quota_banner = (
            f"- [ODDS API QUOTA: {quota_str} remaining{oa_cache_tag} | HRB Live Overlay: "
            f"{overlay_stats['games_matched']}/{hrb_total_games} games matched, "
            f"{overlay_stats['props_matched']}/{len(hrb_prop_map)} props matched]"
        )
    print(quota_banner)
    game_lines.append(quota_banner)
    game_lines.extend(fetch_errors)
    try:
        est_now_str = now_utc.astimezone(datetime.timezone(datetime.timedelta(hours=-5))).strftime("%Y-%m-%d %I:%M %p EST")
        status_payload = {
            "updated_at": est_now_str,
            "provider": provider,
            "key_configured": bool(ODDS_API_KEY or ODDSPAPI_API_KEY),
            "odds_api_configured": bool(ODDS_API_KEY),
            "oddspapi_configured": bool(ODDSPAPI_API_KEY),
            "remaining_credits": rem_quota,
            "odds_api_cached": bool(odds_api_meta.get("cached")) if isinstance(odds_api_meta, dict) else False,
            "odds_api_mode": odds_api_meta.get("mode", "") if isinstance(odds_api_meta, dict) else "",
            "oddspapi_requests_used": int(oddspapi_meta.get("requests_used", 0)) if isinstance(oddspapi_meta, dict) else None,
            "oddspapi_monthly_limit": int(oddspapi_meta.get("monthly_limit", oddspapi_client.ODDSPAPI_MONTHLY_LIMIT)) if isinstance(oddspapi_meta, dict) else None,
            "oddspapi_cached": bool(oddspapi_meta.get("cached")) if isinstance(oddspapi_meta, dict) else False,
            "games_matched": int(overlay_stats.get("games_matched", 0)),
            "games_total": int(hrb_total_games),
            "props_matched": int(overlay_stats.get("props_matched", 0)),
            "props_total": int(len(hrb_prop_map)),
            "last_error": fetch_errors[0].lstrip("- ").strip() if fetch_errors else "",
            "primary_error": primary_error,
            "banner": quota_banner.lstrip("- ").strip(),
        }
        with open(".odds_api_status.json", "w", encoding="utf-8") as sf:
            json.dump(status_payload, sf, indent=2)
    except Exception:
        pass

    # 4. Score cached Odds API Bulk Sharp +EV / Stale Line / Marquee candidates (0 extra network calls)
    for sport_key, sport_lbl, games in bulk_cache:
        for g in games:
            home = g.get("home_team")
            away = g.get("away_team")
            commence = g.get("commence_time", "")
            event_id = g.get("id")
            books = g.get("bookmakers", [])

            hr_book = next((b for b in books if b["key"] == "hardrockbet"), None)
            sharp_books = [b for b in books if b["key"] in SHARP_BOOK_KEYS]
            sharp_book = next((b for b in books if b["key"] == "pinnacle"), None) or (
                sharp_books[0] if sharp_books else None
            )
            if not hr_book:
                continue

            mq_entry = _find_marquee_entry(marquee_meta, sport_key, away, home)
            slot_tag, time_est_str = _format_est_slot_and_time(commence)
            is_today_slate = False
            is_today_est = False
            if commence and event_id:
                try:
                    c_dt = datetime.datetime.fromisoformat(commence.replace("Z", "+00:00"))
                    c_est_str = c_dt.astimezone(datetime.timezone(datetime.timedelta(hours=-5))).strftime("%Y-%m-%d")
                    is_today_est = (c_est_str == est_today_str)
                    if now_utc <= c_dt <= cutoff_utc:
                        is_today_slate = True
                except Exception:
                    pass

            # Multi-book sharp lookup for consensus No-Vig devigging & stale line outlier detection
            hr_summary = []
            ev_tags = []
            best_sharp_game = None
            has_pinnacle_bulk = any(b["key"] == "pinnacle" for b in sharp_books)
            for m in hr_book.get("markets", []):
                m_key = m["key"]
                # Capture live HRB + Pinnacle alternate line rungs for Tentpole Postseason events (0 extra API calls)
                if m_key in ("alt_spreads", "alt_totals"):
                    if mq_entry is not None and mq_entry.get("is_tentpole"):
                        base_kind = m_key.replace("alt_", "", 1)
                        pin_rungs_by_pt = {}
                        for sb in sharp_books:
                            sb_alt = next((sm for sm in sb.get("markets", []) if sm["key"] == m_key), None)
                            if not sb_alt:
                                continue
                            for s_rung in sb_alt.get("rungs", []):
                                if len(s_rung) != 2:
                                    continue
                                for idx_s, s_o in enumerate(s_rung):
                                    opp_o = s_rung[1 - idx_s]
                                    k_pt = (str(s_o.get("name", "")).lower(), s_o.get("point"))
                                    if k_pt not in pin_rungs_by_pt:
                                        pin_rungs_by_pt[k_pt] = (s_o.get("price"), opp_o.get("price"))
                        alt_out = mq_entry.setdefault("alt_rungs", [])
                        for h_rung in m.get("rungs", []):
                            if len(h_rung) != 2:
                                continue
                            for h_o in h_rung:
                                h_side = str(h_o.get("name", "") or "").strip()
                                h_pt = h_o.get("point")
                                h_pr = h_o.get("price")
                                if h_pt is None or h_pr is None:
                                    continue
                                pin_pair = pin_rungs_by_pt.get((h_side.lower(), h_pt))
                                pin_fp = None
                                ev_v = None
                                if pin_pair and pin_pair[0] is not None and pin_pair[1] is not None:
                                    fp_pct, ev_pct_v, _ = compute_novig_ev(h_pr, pin_pair[0], pin_pair[1])
                                    if fp_pct > 0:
                                        pin_fp = fp_pct / 100.0
                                        ev_v = ev_pct_v
                                alt_out.append({
                                    "kind": base_kind,
                                    "side": h_side,
                                    "point": h_pt,
                                    "hr_price": h_pr,
                                    "pin_fair_prob": pin_fp,
                                    "ev_pct": ev_v,
                                })
                    continue

                outcomes_str = []

                for o in m.get("outcomes", []):
                    o_name = o["name"]
                    o_pt = o.get("point")
                    o_price = o["price"]
                    outcomes_str.append(f"{o_name} {o_pt if o_pt is not None else ''} ({o_price:+d})".strip())

                    if o_price < -160:
                        continue

                    # Collect matching 2-way fair probabilities across all available sharp books
                    fair_probs = []
                    stale_diffs = []
                    for sb in sharp_books:
                        sb_m = next((sm for sm in sb.get("markets", []) if sm["key"] == m_key), None)
                        if not sb_m or len(sb_m.get("outcomes", [])) != 2:
                            continue
                        s_outs = sb_m["outcomes"]
                        s_same_side = next((x for x in s_outs if x["name"] == o_name), None)
                        s_other = next((x for x in s_outs if x["name"] != o_name), None)
                        if not s_same_side or not s_other:
                            continue

                        s_pt = s_same_side.get("point")
                        if s_pt == o_pt:
                            fp, _, _ = compute_novig_ev(o_price, s_same_side["price"], s_other["price"])
                            if fp > 0:
                                fair_probs.append(fp / 100.0)
                        elif o_pt is not None and s_pt is not None and o_price >= -125:
                            # Detect Stale Hard Rock Line Outlier vs Sharp Consensus
                            if m_key == "spreads" and o_pt > s_pt:
                                stale_diffs.append(f"{sb['key']}:{s_pt}")
                            elif m_key == "totals" and (
                                (o_name == "Over" and o_pt < s_pt) or (o_name == "Under" and o_pt > s_pt)
                            ):
                                stale_diffs.append(f"{sb['key']}:{s_pt}")

                    ev_pct_val = 0.0
                    if fair_probs:
                        avg_fp = sum(fair_probs) / len(fair_probs)
                        hr_dec = american_to_decimal(o_price)
                        ev_pct_val = round(((avg_fp * hr_dec) - 1.0) * 100.0, 2)
                        b_dec = hr_dec - 1.0
                        full_k = ((b_dec * avg_fp) - (1.0 - avg_fp)) / b_dec if b_dec > 0 else 0.0
                        q_kelly = round(max(0.0, full_k * 0.25 * 100.0), 1)
                        if ev_pct_val >= 1.5:
                            ev_tags.append(
                                f"[+EV ({len(fair_probs)}B Consensus): {m_key.upper()} {o_name} {o_pt if o_pt is not None else ''} @ {o_price:+d} | "
                                f"FairWin: {round(avg_fp*100,1)}% | EV: +{ev_pct_val}% | 1/4-Kelly: {q_kelly}%]"
                            )
                    if len(stale_diffs) >= 2:
                        ev_tags.append(
                            f"[🔥 STALE LINE: {m_key.upper()} {o_name} {o_pt} ({o_price:+d}) on HRB vs Sharp ({', '.join(stale_diffs[:3])})]"
                        )

                    # Score EVERY full-game Hard Rock Bet vs. Pinnacle/Sharp +EV & Stale Line candidate
                    if ev_pct_val >= 1.5 or len(stale_diffs) >= 1:
                        max_lay = -7.5 if sport_key == "americanfootball_ncaaf" else -6.5
                        if not (m_key == "spreads" and o_pt is not None and o_pt < max_lay):
                            c_score, c_reasons = _score_market_candidate_confidence(
                                ev_pct=ev_pct_val,
                                has_line_edge=len(stale_diffs) >= 1,
                                stale_book_count=len(stale_diffs),
                                is_pinnacle=has_pinnacle_bulk,
                                n_sharp_books=max(len(fair_probs), len(stale_diffs)),
                                hr_price=o_price,
                                sport_label=sport_lbl,
                                market_key=m_key,
                                line_pt=o_pt,
                                pillar_weights=pillar_weights,
                            )
                            if c_score > 0:
                                if m_key == "h2h":
                                    pick_lbl = f"{o_name} ML ({o_price:+d})"
                                    mkt_lbl = "Sharp ML"
                                elif m_key == "spreads":
                                    pick_lbl = f"{o_name} {o_pt:+.1f} ({o_price:+d})"
                                    mkt_lbl = "Sharp Spread"
                                else:
                                    pick_lbl = f"{o_name} {o_pt} ({o_price:+d})"
                                    mkt_lbl = "Sharp Total"
                                if mq_entry is not None:
                                    mq_entry["candidates"].append({
                                        "score": c_score,
                                        "pick": pick_lbl,
                                        "market": mkt_lbl,
                                        "reasons": ", ".join(c_reasons),
                                    })
                                if is_today_est and c_score >= 65:
                                    if best_sharp_game is None or c_score > best_sharp_game["score"]:
                                        best_sharp_game = {
                                            "score": c_score,
                                            "pick": pick_lbl,
                                            "market": mkt_lbl,
                                            "reasons": ", ".join(c_reasons),
                                        }

                hr_summary.append(f"{m_key.upper()}: [{', '.join(outcomes_str)}]")

            if not is_today_slate and not ev_tags:
                continue

            ev_banner = (" -> " + " ".join(ev_tags)) if ev_tags else ""
            sharp_label = sharp_book["key"] if sharp_book else "none"
            mq_prefix = f"[MARQUEE: {mq_entry['reason']}] " if mq_entry else ""
            game_lines.append(
                f"- [{sport_key}] {mq_prefix}{away} @ {home} ({commence}) [SharpRef: {sharp_label}] -> {' ; '.join(hr_summary)}{ev_banner}"
            )
            if best_sharp_game is not None:
                bg_floor = quant_signals.get_min_conf_floor(
                    best_sharp_game["pick"],
                    reasons_txt=best_sharp_game["reasons"],
                    is_prop=False,
                    sport=sport_lbl,
                )
                sc_v, sc_b, sc_t = _format_confidence_meter(best_sharp_game["score"], min_floor=bg_floor)
                game_lines.append(
                    f"- [{sport_lbl} SHARP QUANT] {slot_tag} ({time_est_str}) {away} @ {home} -> "
                    f"[HRB LIVE] HRB {best_sharp_game['market']} vs {sharp_label} -> "
                    f"[CONFIDENCE METER: {sc_v}% | {sc_b} | {sc_t} -> Top Play: {best_sharp_game['pick']} ({best_sharp_game['reasons']})]"
                )

    # 5. Score cached per-event 1H & Player Prop Sharp +EV / Stale Line / Marquee candidates (0 extra calls)
    for sport_key, sport_lbl, _ev_id, away, home, ev_slot_tag, ev_time_est, ev_is_today_est, p_data in prop_event_cache:
        matchup = f"{away} @ {home}"
        mq_entry = _find_marquee_entry(marquee_meta, sport_key, away, home)
        ev_books = p_data.get("bookmakers", [])
        hr_p = next((b for b in ev_books if b["key"] == "hardrockbet"), None)
        ref_books = [b for b in ev_books if b["key"] in ("pinnacle", "fanduel", "draftkings")]
        ref_p = (
            next((b for b in ref_books if b["key"] == "pinnacle"), None)
            or next((b for b in ref_books if b["key"] == "fanduel"), None)
            or next((b for b in ref_books if b["key"] == "draftkings"), None)
        )
        if not hr_p or not ref_p:
            continue

        # Build per-book lookup so we can compute multi-book sharp consensus + Pinnacle priority
        ref_lookups = {}
        for rb in ref_books:
            lk = {}
            for rm in rb.get("markets", []):
                for ro in rm.get("outcomes", []):
                    lk[(rm["key"], ro.get("description", ""), ro.get("name", ""))] = (
                        ro.get("point"),
                        ro.get("price"),
                    )
            ref_lookups[rb["key"]] = lk

        for m in hr_p.get("markets", []):
            m_key = m["key"]
            m_disp = PROP_MARKET_LABELS.get(m_key, m_key)
            if m_key in ("spreads_h1", "totals_h1"):
                for o in m.get("outcomes", []):
                    o_name = o.get("name", "")
                    o_pt = o.get("point")
                    o_price = o.get("price")
                    if o_pt is None or o_price is None or o_price < -155 or o_price > 130:
                        continue
                    h1_fps = []
                    h1_stale = 0
                    h1_has_pin = False
                    for rb in ref_books:
                        s_outs = [
                            ro for rm in rb.get("markets", []) if rm["key"] == m_key for ro in rm.get("outcomes", [])
                        ]
                        if len(s_outs) != 2:
                            continue
                        s_same = next((x for x in s_outs if x.get("name") == o_name), None)
                        s_other = next((x for x in s_outs if x.get("name") != o_name), None)
                        if not s_same or not s_other:
                            continue
                        if s_same.get("point") == o_pt:
                            fp, _, _ = compute_novig_ev(o_price, s_same["price"], s_other["price"])
                            if fp > 0:
                                h1_fps.append(fp / 100.0)
                                if rb["key"] == "pinnacle":
                                    h1_has_pin = True
                        elif s_same.get("point") is not None and o_price >= -125:
                            sp_ref = s_same.get("point")
                            if (m_key == "spreads_h1" and o_pt > sp_ref) or (
                                m_key == "totals_h1"
                                and ((o_name == "Over" and o_pt < sp_ref) or (o_name == "Under" and o_pt > sp_ref))
                            ):
                                h1_stale += 1
                                if rb["key"] == "pinnacle":
                                    h1_has_pin = True
                    h1_ev = 0.0
                    fair_p = 0.0
                    q_kelly = 0.0
                    if h1_fps:
                        avg_fp = sum(h1_fps) / len(h1_fps)
                        hr_dec = american_to_decimal(o_price)
                        fair_p = round(avg_fp * 100.0, 1)
                        h1_ev = round(((avg_fp * hr_dec) - 1.0) * 100.0, 2)
                        b_dec = hr_dec - 1.0
                        full_k = ((b_dec * avg_fp) - (1.0 - avg_fp)) / b_dec if b_dec > 0 else 0.0
                        q_kelly = round(max(0.0, full_k * 0.25 * 100.0), 1)
                    if h1_ev >= 1.5 or h1_stale >= 1:
                        c_score, c_reasons = _score_market_candidate_confidence(
                            ev_pct=h1_ev,
                            has_line_edge=h1_stale >= 1,
                            stale_book_count=h1_stale,
                            is_pinnacle=h1_has_pin,
                            n_sharp_books=max(len(h1_fps), h1_stale),
                            hr_price=o_price,
                            sport_label=sport_lbl,
                            market_key=m_key,
                            line_pt=o_pt,
                            pillar_weights=pillar_weights,
                        )
                        cm_str = ""
                        pt_fmt = f"{o_pt:+.1f}" if m_key == "spreads_h1" else f"{o_pt}"
                        h1_pick = f"{o_name} {pt_fmt} 1H ({o_price:+d})" if m_key == "spreads_h1" else f"1H {o_name} {pt_fmt} ({o_price:+d})"
                        if c_score >= 65:
                            h1_floor = quant_signals.get_min_conf_floor(
                                h1_pick,
                                reasons_txt=", ".join(c_reasons),
                                is_prop=False,
                                sport=sport_lbl,
                            )
                            sc_v, sc_b, sc_t = _format_confidence_meter(c_score, min_floor=h1_floor)
                            cm_str = f" [CONFIDENCE METER: {sc_v}% | {sc_b} | {sc_t}]"
                            if ev_is_today_est:
                                game_lines.append(
                                    f"- [{sport_lbl} SHARP QUANT] {ev_slot_tag} ({ev_time_est}) {matchup} -> "
                                    f"[HRB LIVE] HRB {m_disp} vs Sharp -> "
                                    f"[CONFIDENCE METER: {sc_v}% | {sc_b} | {sc_t} -> Top Play: {h1_pick} ({', '.join(c_reasons)})]"
                                )
                        game_lines.append(
                            f"- [{sport_key} 1H] {matchup} -> {m_disp} {o_name} {pt_fmt} ({o_price:+d}) "
                            f"| FairWin: {fair_p}% | EV: +{h1_ev}% | 1/4-Kelly: {q_kelly}%{cm_str}"
                        )
                        if mq_entry is not None and c_score > 0:
                            mq_entry["candidates"].append({
                                "score": c_score,
                                "pick": h1_pick,
                                "market": m_disp,
                                "reasons": ", ".join(c_reasons),
                            })
                continue

            for o in m.get("outcomes", []):
                player = o.get("description", "")
                side = o.get("name", "")
                opp_side = "Under" if side == "Over" else "Over"
                hr_pt = o.get("point")
                hr_price = o.get("price")
                if hr_pt is None or hr_price is None or hr_price < -155 or hr_price > 130:
                    continue

                p_fps = []
                stale_books = []
                has_pin_prop = False
                best_ref_label = ref_p["key"]
                best_ref_pt = None
                best_ref_price = None

                for rb_key, lk in ref_lookups.items():
                    rv = lk.get((m_key, player, side))
                    ro_opp = lk.get((m_key, player, opp_side))
                    if not rv or rv[0] is None or rv[1] is None:
                        continue
                    r_pt, r_pr = rv
                    # Market Width (Hold) Filter: reject wide/illiquid sharp markets (> 9.5% total hold)
                    if ro_opp and ro_opp[1] is not None:
                        if (american_to_implied(r_pr) + american_to_implied(ro_opp[1])) > 1.095:
                            continue
                    if best_ref_pt is None or rb_key == "pinnacle":
                        best_ref_label = rb_key
                        best_ref_pt = r_pt
                        best_ref_price = r_pr

                    if hr_pt == r_pt and ro_opp and ro_opp[0] == hr_pt and ro_opp[1] is not None:
                        fp, _, _ = compute_novig_ev(hr_price, r_pr, ro_opp[1])
                        if fp > 0:
                            p_fps.append(fp / 100.0)
                            if rb_key == "pinnacle":
                                has_pin_prop = True
                    elif (
                        ((side == "Over" and hr_pt < r_pt) or (side == "Under" and hr_pt > r_pt))
                        and hr_price >= (r_pr - 25)
                    ):
                        stale_books.append(f"{rb_key}:{r_pt}")
                        if rb_key == "pinnacle":
                            has_pin_prop = True

                if best_ref_pt is None:
                    continue

                prop_ev = 0.0
                ev_str = ""
                if p_fps:
                    avg_fp = sum(p_fps) / len(p_fps)
                    hr_dec = american_to_decimal(hr_price)
                    prop_ev = round(((avg_fp * hr_dec) - 1.0) * 100.0, 2)
                    b_dec = hr_dec - 1.0
                    full_k = ((b_dec * avg_fp) - (1.0 - avg_fp)) / b_dec if b_dec > 0 else 0.0
                    q_kelly = round(max(0.0, full_k * 0.25 * 100.0), 1)
                    if prop_ev >= 2.0:
                        ev_str = f" | FairWin: {round(avg_fp*100,1)}% | EV: +{prop_ev}% | 1/4-Kelly: {q_kelly}%"

                has_line_edge = len(stale_books) >= 1
                if has_line_edge or prop_ev >= 2.0:
                    c_score, c_reasons = _score_market_candidate_confidence(
                        ev_pct=prop_ev,
                        has_line_edge=has_line_edge,
                        stale_book_count=len(stale_books),
                        is_pinnacle=has_pin_prop,
                        n_sharp_books=max(len(p_fps), len(stale_books)),
                        hr_price=hr_price,
                        sport_label=sport_lbl,
                        market_key=m_key,
                        line_pt=hr_pt,
                        pillar_weights=pillar_weights,
                    )
                    # Severe outdoor NFL weather adjustment for Passing Props
                    if (
                        c_score > 0
                        and sport_key == "americanfootball_nfl"
                        and m_key in ("player_pass_yds", "player_pass_tds")
                        and mq_entry is not None
                        and (mq_entry.get("weather") or {}).get("severe")
                    ):
                        if side == "Over":
                            c_score = max(25, c_score - 8)
                            c_reasons.append("Severe Weather Wind/Precip (-8)")
                        elif side == "Under":
                            c_score = min(96, c_score + 6)
                            c_reasons.append("Severe Weather Wind/Precip (+6)")
                    cm_str = ""
                    prop_pick = f"{player} {side} {hr_pt} {m_disp} ({hr_price:+d})"
                    if c_score >= 65:
                        sp_floor = quant_signals.get_min_conf_floor(
                            prop_pick,
                            reasons_txt=", ".join(c_reasons),
                            is_prop=True,
                            is_sharp_prop=True,
                            sport=sport_lbl,
                        )
                        sc_v, sc_b, sc_t = _format_confidence_meter(c_score, min_floor=sp_floor)
                        cm_str = f" [CONFIDENCE METER: {sc_v}% | {sc_b} | {sc_t}]"
                        if ev_is_today_est:
                            prop_lines.append(
                                f"- [{sport_lbl} SHARP PROP QUANT] {ev_slot_tag} ({ev_time_est}) {matchup} -> "
                                f"[HRB LIVE] HRB vs {best_ref_label} {best_ref_pt} ({best_ref_price:+d}){ev_str} -> "
                                f"[CONFIDENCE METER: {sc_v}% | {sc_b} | {sc_t} -> Top Play: {prop_pick} ({', '.join(c_reasons)})]"
                            )
                    prop_lines.append(
                        f"- [{sport_key} PROP] {player} ({matchup}) {m_disp} {side} {hr_pt} ({hr_price:+d}) "
                        f"vs {best_ref_label} {best_ref_pt} ({best_ref_price:+d}){ev_str}{cm_str}"
                    )
                    if mq_entry is not None and c_score > 0:
                        mq_entry["candidates"].append({
                            "score": c_score,
                            "pick": prop_pick,
                            "market": f"Player Prop ({m_disp})",
                            "reasons": ", ".join(c_reasons),
                        })

    # Emit Marquee / Primetime Full-Market Best Bets (strictly >= 78% Tier 1 & Tier 2; <78% skipped) at the top
    marquee_summary_lines = _build_marquee_best_bet_lines(marquee_meta)
    final_game_lines = marquee_summary_lines + game_lines + espn_quant_games
    final_prop_lines = prop_lines + espn_quant_props

    return (
        final_game_lines or ["- No active lines found for today's slate."],
        final_prop_lines or ["- No positive-EV player prop discrepancies detected on today's slate."],
    )


def _safe_int_odds(val):
    if val is None:
        return None
    s = str(val).strip().upper()
    if s == "EVEN":
        return 100
    try:
        return int(float(s.replace("+", "")))
    except Exception:
        return None


def _safe_float_line(val):
    if val is None:
        return None
    s = re.sub(r"^[ouOU]", "", str(val).strip())
    try:
        return float(s)
    except Exception:
        return None


def _format_confidence_meter(score, min_floor=78):
    score = max(25, min(99, int(round(score))))
    filled = max(1, min(10, int(round(score / 10.0))))
    bar = "█" * filled + "░" * (10 - filled)
    floor_i = int(round(min_floor)) if min_floor is not None else 78
    if score >= 88 and score >= floor_i:
        tier = "🔥 TIER 1: MAX HAMMER"
    elif score >= 78 and score >= floor_i:
        tier = "💎 TIER 2: STRONG CONVICTION"
    elif score >= floor_i:
        tier = "✅ TIER 3: CALIBRATED EDGE"
    else:
        tier = f"⛔ PASS (<{floor_i}% Floor)"
    return score, bar, tier


def _parse_rec_wins_losses(rec_str):
    if not rec_str:
        return 0, 0
    m = re.match(r"(\d+)-(\d+)", str(rec_str).strip())
    if m:
        return int(m.group(1)), int(m.group(2))
    return 0, 0


def _extract_major_tv_networks(comp):
    """Extract national TV broadcast labels (NBC, CBS, FOX, ABC, ESPN, TNT, Prime Video, Netflix, etc.)."""
    found = []
    seen = set()
    raw_names = []
    for b in comp.get("broadcasts", []) or []:
        for n in b.get("names", []) or []:
            if n:
                raw_names.append(str(n).strip())
    for gb in comp.get("geoBroadcasts", []) or []:
        short_n = (gb.get("media") or {}).get("shortName")
        if short_n:
            raw_names.append(str(short_n).strip())
    for raw in raw_names:
        up = raw.upper().strip()
        # Exclude streaming-only minor tiers like ESPN+ / ESPNU / ESPNEWS
        if up in ("ESPN+", "ESPNU", "ESPNEWS", "ACCX", "SECN+", "BTN+"):
            continue
        matched = None
        if up in MAJOR_TV_NETWORKS:
            matched = raw
        elif up.startswith("PRIME") or "AMAZON PRIME" in up:
            matched = "Prime Video"
        elif up.startswith("TNT"):
            matched = "TNT"
        elif up.startswith("NBC") and up != "NBCSN":
            matched = "NBC"
        elif up in ("ESPN", "ESPN2"):
            matched = up
        if matched and matched.upper() not in seen:
            seen.add(matched.upper())
            found.append(matched)
    return found


def _detect_tentpole_event(label, event, comp, dt_est=None):
    """
    Auto-detects tentpole postseason / championship / big tournament events where we ALWAYS want
    to surface a confident wager (even via an adjusted/alternate line when standard lines are sharp):
    - CFB: College Football Playoff (CFP First Round / Quarterfinals / Semifinals / National Championship),
      Conference Championships, and Bowl Games (ESPN season.type == 3 or bowl/playoff note headline).
    - NFL: Playoffs (Wild Card, Divisional, Conference Championship, Super Bowl; season.type == 3).
    - NBA / NHL: Playoffs, Play-In, NBA Finals, Stanley Cup, NBA Cup Knockout/Championship.
    - NCAAM: March Madness / NCAA Tournament, NIT Finals, Power Conference Tournaments (season.type == 3 or tournament note).
    - Soccer: UCL/UEL Knockout Rounds (Round of 16 / Quarterfinal / Semifinal / Final) & Major Cup Finals.
    Returns (is_tentpole: bool, badge: str, reason: str).
    """
    lbl = str(label or "").upper()
    ev = event or {}
    cp = comp or {}
    season_type = int((ev.get("season") or {}).get("type", 0) or 0)

    # Collect all descriptive headlines/notes from ESPN event + competition
    note_texts = []
    for n in (cp.get("notes") or []):
        h = str(n.get("headline", "") or "").strip()
        if h:
            note_texts.append(h)
    ev_name = str(ev.get("name", "") or "").strip()
    ev_short = str(ev.get("shortName", "") or "").strip()
    comp_type_txt = str((cp.get("type") or {}).get("text", "") or "").strip()
    blob = " | ".join(p for p in (note_texts + [ev_name, ev_short, comp_type_txt]) if p)
    low = blob.lower()
    headline = note_texts[0] if note_texts else ""

    if lbl == "CFB":
        if any(k in low for k in ("college football playoff", "cfp ", "cfp-", "national championship", "first round", "quarterfinal", "semifinal")):
            return True, "CFP PLAYOFF", headline or "College Football Playoff"
        if "championship" in low:
            return True, "CHAMPIONSHIP", headline or "CFB Championship"
        if "bowl" in low or season_type == 3:
            return True, "BOWL GAME", headline or "CFB Bowl Game"
        return False, "", ""

    if lbl == "NFL":
        if "super bowl" in low:
            return True, "SUPER BOWL", headline or "Super Bowl"
        if season_type == 3 or any(k in low for k in ("wild card", "divisional", "conference championship", "afc championship", "nfc championship", "playoff")):
            return True, "NFL PLAYOFF", headline or "NFL Playoff"
        return False, "", ""

    if lbl == "NBA":
        if "nba finals" in low:
            return True, "NBA FINALS", headline or "NBA Finals"
        if "nba cup" in low or "in-season tournament" in low or "emirates nba cup" in low:
            if any(k in low for k in ("quarterfinal", "semifinal", "championship", "final", "knockout")):
                return True, "NBA CUP", headline or "NBA Cup Knockout"
        if season_type == 3 or any(k in low for k in ("playoff", "play-in", "conference finals", "conference semifinals", "first round")):
            return True, "NBA PLAYOFF", headline or "NBA Playoffs"
        return False, "", ""

    if lbl == "NHL":
        if "stanley cup" in low:
            return True, "STANLEY CUP", headline or "Stanley Cup"
        if season_type == 3 or any(k in low for k in ("playoff", "conference final", "first round", "second round")):
            return True, "NHL PLAYOFF", headline or "NHL Playoffs"
        return False, "", ""

    if lbl == "NCAAM":
        if any(k in low for k in ("ncaa tournament", "march madness", "first four", "sweet 16", "elite 8", "elite eight", "final four", "national championship")):
            return True, "MARCH MADNESS", headline or "NCAA Tournament"
        if season_type == 3 or any(k in low for k in ("tournament", "championship", "semifinal", "quarterfinal")):
            if any(k in low for k in ("acc", "sec", "big ten", "big 12", "big east", "ncaa", "championship", "final")):
                return True, "TOURNAMENT", headline or "Conference / Postseason Tournament"
        return False, "", ""

    if lbl in ("UCL", "UEL"):
        if any(k in low for k in ("round of 16", "quarterfinal", "quarter-final", "semifinal", "semi-final", "final", "knockout", "playoff")):
            return True, f"{lbl} KNOCKOUT", headline or f"{lbl} Knockout Stage"
        return False, "", ""

    if any(k in low for k in ("final", "championship", "semifinal", "semi-final", "world cup", "knockout")):
        return True, "CHAMPIONSHIP", headline or "Championship Match"
    return False, "", ""


def _detect_marquee_game(label, event, comp, home, away, dt_est=None):
    """
    Auto-detect major / primetime games across leagues:
    - NFL: Standalone non-Sunday (TNF/Black Friday/Sat/MNF), Sunday 4:05/4:25 PM national window or 8:20 PM SNF,
      morning international games, or Sunday matchups where both teams are >= .500 with 4+ wins.
    - CFB / NCAAM: AP Top-25 vs Top-25 ranked matchup, Top-15 team on major national TV, or non-Saturday CFB on national TV.
    - NBA / NHL: Major national TV broadcast (ABC/NBC/ESPN/TNT/Prime/CBS/FOX/TBS/truTV/Netflix) or elite matchup (both >= .600 with 10+ GP).
    - UCL: All UEFA Champions League matches.
    - EPL / LALIGA: Big-club headliner (two big clubs) or national TV (NBC/USA/ABC/ESPN).
    Returns (is_marquee: bool, reason: str).
    """
    lbl = str(label or "").upper()
    tv_nets = _extract_major_tv_networks(comp or {})
    primary_tv = tv_nets[0] if tv_nets else ""
    tier1_tv = [n for n in tv_nets if n.upper() != "ESPN2"]
    h_name = (home.get("team") or {}).get("displayName", "")
    a_name = (away.get("team") or {}).get("displayName", "")
    h_rec = next((r.get("summary", "") for r in (home.get("records") or []) if r.get("type") == "total"), "")
    a_rec = next((r.get("summary", "") for r in (away.get("records") or []) if r.get("type") == "total"), "")
    hw, hl = _parse_rec_wins_losses(h_rec)
    aw, al = _parse_rec_wins_losses(a_rec)

    h_rank = int((home.get("curatedRank") or {}).get("current", 99) or 99)
    a_rank = int((away.get("curatedRank") or {}).get("current", 99) or 99)

    if lbl == "NFL":
        if dt_est is not None:
            wd = dt_est.weekday()  # 6 = Sunday
            hr = dt_est.hour + dt_est.minute / 60.0
            if wd != 6:
                net_tag = f" ({primary_tv})" if primary_tv else ""
                return True, f"NFL Standalone Primetime{net_tag}"
            if hr >= 19.5:
                return True, f"NFL Sunday Night ({primary_tv or 'NBC'})"
            if hr >= 15.75:
                return True, f"NFL Late National Window ({primary_tv or 'CBS/FOX'})"
            if hr < 11.5:
                return True, f"NFL International Window ({primary_tv or 'NFLN'})"
        if hw >= 4 and aw >= 4 and hw >= hl and aw >= al:
            return True, f"NFL Winning Matchup ({a_rec} vs {h_rec})"
        return False, ""

    if lbl in ("CFB", "NCAAM"):
        if 1 <= a_rank <= 25 and 1 <= h_rank <= 25:
            return True, f"AP Top-25 Matchup (#{a_rank} vs #{h_rank})"
        best_rank = min(a_rank, h_rank)
        if 1 <= best_rank <= 15 and tv_nets:
            return True, f"Top-15 National TV (#{best_rank} on {primary_tv})"
        if lbl == "CFB" and dt_est is not None and dt_est.weekday() != 5 and tier1_tv:
            return True, f"CFB Standalone National TV ({tier1_tv[0]})"
        return False, ""

    if lbl in ("NBA", "NHL"):
        if tier1_tv:
            return True, f"National TV ({tier1_tv[0]})"
        if (hw + hl) >= 10 and (aw + al) >= 10 and (hw / (hw + hl)) >= 0.60 and (aw / (aw + al)) >= 0.60:
            return True, f"Contender Matchup ({a_rec} vs {h_rec})"
        return False, ""

    if lbl in ("UCL", "UEL"):
        return True, "UEFA Champions League" if lbl == "UCL" else "UEFA Europa League"

    if lbl in ("EPL", "LALIGA", "SERIEA", "BUNDESLIGA", "LIGUE1"):
        h_low = h_name.lower()
        a_low = a_name.lower()
        h_big = any(c in h_low for c in SOCCER_BIG_CLUBS)
        a_big = any(c in a_low for c in SOCCER_BIG_CLUBS)
        if h_big and a_big:
            return True, f"{lbl} Big-Club Headliner"
        if tier1_tv:
            return True, f"{lbl} National TV ({tier1_tv[0]})"
        return False, ""

    return False, ""


def _score_market_candidate_confidence(
    ev_pct=0.0,
    has_line_edge=False,
    stale_book_count=0,
    is_pinnacle=False,
    n_sharp_books=1,
    hr_price=-110,
    steam_shift=0.0,
    sport_label="",
    market_key="",
    line_pt=None,
    pillar_weights=None,
):
    """
    Deterministic 0-99 Confidence Meter for Odds API 1H, Totals, Spreads, ML, and Player Props.
    Calibrated strictly so ONLY genuine high-conviction sharp edges reach Tier 2 (>=78%) or Tier 1 (>=88%).
    Returns (score: int, reasons: list[str]).
    """
    if hr_price is None or hr_price < -155 or hr_price > 130:
        return 0, []

    pw = pillar_weights or {}

    def _w(pts, key):
        return int(round(pts * float(pw.get(key, 1.0))))

    score = 50
    reasons = []
    has_edge_driver = False

    if ev_pct >= 6.0:
        pts = _w(24, "sharp_novig_ev")
        score += pts
        reasons.append(f"Sharp No-Vig +{ev_pct:.1f}% EV (+{pts})")
        has_edge_driver = True
    elif ev_pct >= 4.0:
        pts = _w(20, "sharp_novig_ev")
        score += pts
        reasons.append(f"Sharp No-Vig +{ev_pct:.1f}% EV (+{pts})")
        has_edge_driver = True
    elif ev_pct >= 2.5:
        pts = _w(15, "sharp_novig_ev")
        score += pts
        reasons.append(f"Sharp No-Vig +{ev_pct:.1f}% EV (+{pts})")
        has_edge_driver = True
    elif ev_pct >= 1.5:
        pts = _w(10, "sharp_novig_ev")
        score += pts
        reasons.append(f"Sharp No-Vig +{ev_pct:.1f}% EV (+{pts})")
        has_edge_driver = True

    if stale_book_count >= 2:
        pts = _w(16, "hrb_stale_line")
        score += pts
        reasons.append(f"HRB Stale Line vs {stale_book_count} Sharp Books (+{pts})")
        has_edge_driver = True
    elif has_line_edge or stale_book_count == 1:
        pts = _w(12, "hrb_stale_line")
        score += pts
        reasons.append(f"HRB Stale Line Edge (+{pts})")
        has_edge_driver = True

    if steam_shift >= 7.0:
        score += 14
        reasons.append(f"Sharp Juice Steam +{steam_shift:.1f}% (+14)")
        has_edge_driver = True
    elif steam_shift >= 4.5:
        score += 10
        reasons.append(f"Sharp Juice Steam +{steam_shift:.1f}% (+10)")
        has_edge_driver = True

    if not has_edge_driver:
        return 0, []

    if is_pinnacle or n_sharp_books >= 2:
        score += 6
        reasons.append("Pinnacle/Multi-Book Sharp Consensus (+6)")
    elif n_sharp_books == 1:
        score += 3
        reasons.append("Sharp Book Benchmark (+3)")

    if -145 <= hr_price <= 110:
        score += 6
        reasons.append(f"Odds Sweet-Spot {hr_price:+d} (+6)")
    else:
        score += 3
        reasons.append(f"Playable Odds {hr_price:+d} (+3)")

    sp_u = str(sport_label or "").upper()
    if market_key == "spreads" and line_pt is not None and line_pt <= -1.5 and hr_price < 100:
        if sp_u in SOCCER_LABELS:
            score -= 8
            reasons.append("Soccer -1.5 Minus-Money Handicap Penalty (-8)")
        elif sp_u == "NHL":
            score -= 6
            reasons.append("NHL -1.5 Minus-Money Juice Penalty (-6)")

    return max(25, min(96, int(round(score)))), reasons


def _norm_team_key(name):
    toks = [t for t in re.findall(r"[a-z0-9]+", str(name or "").lower()) if len(t) >= 3 and t not in ("the", "fc", "cf", "sc", "afc", "club")]
    return set(toks)


def _find_marquee_entry(marquee_meta, sport_key, away, home):
    if not marquee_meta:
        return None
    target_lbl = SPORT_KEY_TO_LABEL.get(sport_key, "").upper()
    a_toks = _norm_team_key(away)
    h_toks = _norm_team_key(home)
    if not a_toks or not h_toks:
        return None
    for entry in marquee_meta.values():
        if target_lbl and entry.get("label") != target_lbl:
            continue
        ea = _norm_team_key(entry.get("a_name"))
        eh = _norm_team_key(entry.get("h_name"))
        if (a_toks & ea) and (h_toks & eh):
            return entry
    return None


def _compute_matchup_confidence(
    label,
    a_abbr,
    h_abbr,
    a_rec,
    h_rec,
    a_ml,
    h_ml,
    h_sp,
    a_sp_odds,
    h_sp_odds,
    a_bpi,
    h_bpi,
    l5_parsed,
    tags,
    extra_signals=None,
    pillar_weights=None,
):
    """
    Deterministic 0-99 Confidence Meter across Core + Multi-Model Quantitative Pillars:
    1. TrueWin Probability & Odds Sweet-Spot (+14 Moderate Fav, +8 Light Fav/Even, -10 Dog without 2+ signals, -25 Cap)
    2. Model & Market +EV% Edge (ESPN BPI/FPI for NBA/NFL/CFB; Bart Torvik AdjEff Log5+HCA for NCAAM)
    3. Last-5-Games Form & Scoring Margin + Season Net Differential & Regression Guard
    4. Sharp Line Movement & Timing (+10 Early Sharp Steam, -30 Late Chased Steam Auto-Kill, -15 Reverse Steam)
    5. Situational & Matchup Mismatch (0d-Rest B2B, 3-in-4 Fatigue, Home/Road Splits, Key Injuries, NHL Goalie SV%/GSAx & MoneyPuck 5v5 xGF%)
    6. Multi-Signal Confluence Bonus (+8 for 3+ aligned pillars, +4 for 2 aligned pillars)
    Optional `pillar_weights` applies bounded [0.65, 1.25] self-calibrated multipliers from `Shadow Grading Log`.
    """
    tags_joined = " ".join(tags)
    max_fav_cap = -7.5 if label == "CFB" else -6.5
    a_sp = (-h_sp) if h_sp is not None else None
    ex = extra_signals or {}
    pw = pillar_weights or {}

    def _w(pts, key):
        return int(round(pts * float(pw.get(key, 1.0))))

    split_info = ex.get("split_info") or {}
    injury_info = ex.get("injury_info") or {}
    net_diff_info = ex.get("net_diff_info") or {}
    torvik_probs = ex.get("torvik_probs") or (None, None)
    moneypuck_info = ex.get("moneypuck_info") or {}
    density_info = ex.get("density_info") or {}

    mkt_a = mkt_h = None
    if a_ml is not None and h_ml is not None:
        imp_a = american_to_implied(a_ml)
        imp_h = american_to_implied(h_ml)
        if (imp_a + imp_h) > 0:
            mkt_a = power_devig_prob(imp_a, imp_h) * 100.0
            mkt_h = power_devig_prob(imp_h, imp_a) * 100.0

    best_score = -999
    best_pick_label = "No Playable Side"
    best_reasons = []

    sides = [
        (False, a_abbr, h_abbr, a_rec, h_rec, a_ml, a_sp, a_sp_odds, a_bpi, mkt_a, torvik_probs[0]),
        (True, h_abbr, a_abbr, h_rec, a_rec, h_ml, h_sp, h_sp_odds, h_bpi, mkt_h, torvik_probs[1]),
    ]

    for is_home, s_abbr, o_abbr, s_rec, o_rec, s_ml, s_sp, s_sp_odds, s_bpi, s_mkt, s_torv in sides:
        score = 50
        pillars = 0
        indep_edges = 0
        is_chased_steam = False
        reasons = []

        # Determine best playable straight market for this side (strongly prefer Moneyline sweet-spot over steeper spreads)
        pick_str = None
        mkt_tier = None  # "mod_ml" | "even_ml" | "small_sp" | "mid_sp" | "short_dog_sp" | "plus_dog" | "blocked"

        if s_ml is not None and -155 <= s_ml <= -110:
            pick_str = f"{s_abbr} ML ({s_ml:+d})"
            mkt_tier = "mod_ml"
        elif s_ml is not None and -109 <= s_ml <= 105:
            pick_str = f"{s_abbr} ML ({s_ml:+d})"
            mkt_tier = "even_ml"
        elif s_sp is not None and s_sp_odds is not None and -3.5 <= s_sp <= -0.5 and -130 <= s_sp_odds <= 110:
            pick_str = f"{s_abbr} {s_sp:+.1f} ({s_sp_odds:+d})"
            mkt_tier = "small_sp"
        elif s_sp is not None and s_sp_odds is not None and max_fav_cap <= s_sp < -3.5 and -130 <= s_sp_odds <= 110:
            pick_str = f"{s_abbr} {s_sp:+.1f} ({s_sp_odds:+d})"
            mkt_tier = "mid_sp"
        elif s_sp is not None and s_sp_odds is not None and 0.5 <= s_sp <= 3.5 and -125 <= s_sp_odds <= 110:
            pick_str = f"{s_abbr} {s_sp:+.1f} ({s_sp_odds:+d})"
            mkt_tier = "short_dog_sp"
        elif s_ml is not None and 106 <= s_ml <= 130:
            pick_str = f"{s_abbr} ML ({s_ml:+d})"
            mkt_tier = "plus_dog"
        elif s_sp is not None and s_sp_odds is not None and 3.5 < s_sp <= 7.5 and -125 <= s_sp_odds <= 110:
            pick_str = f"{s_abbr} {s_sp:+.1f} ({s_sp_odds:+d})"
            mkt_tier = "plus_dog"
        elif s_sp is not None and s_sp < max_fav_cap:
            pick_str = f"{s_abbr} {s_sp:+.1f} (EXCEEDS {max_fav_cap} CAP — PIVOT 1H/TOTAL OR PASS)"
            mkt_tier = "blocked"
        elif s_ml is not None:
            pick_str = f"{s_abbr} ML ({s_ml:+d})"
            if s_ml < -155 or s_ml > 130:
                mkt_tier = "blocked"
            else:
                mkt_tier = "even_ml"
        else:
            continue

        # Pillar 1: Market & Odds Sweet-Spot (equal footing for ML & sharp spreads; stop inflating -155 chalk over spreads/short dogs)
        if mkt_tier == "mod_ml":
            pts = _w(8, "mod_ml")
            score += pts
            pillars += 1
            reasons.append(f"ModFav ML Sweet-Spot (+{pts})")
        elif mkt_tier == "even_ml":
            score += 7
            pillars += 1
            reasons.append("Even/LightFav ML (+7)")
        elif mkt_tier == "small_sp":
            if label == "NHL" and s_sp is not None and s_sp <= -1.5:
                if s_sp_odds is not None and s_sp_odds < 100:
                    score -= 6
                    reasons.append("NHL -1.5 Minus-Money Juice Penalty (-6)")
                else:
                    score += 2
                    reasons.append("NHL -1.5 Plus-Money Puckline (+2)")
            elif label in SOCCER_LABELS and s_sp is not None and s_sp <= -1.5:
                if s_sp_odds is not None and s_sp_odds < 100:
                    score -= 8
                    reasons.append("Soccer -1.5 Minus-Money Handicap Penalty (-8)")
                else:
                    score += 1
                    reasons.append("Soccer -1.5 Plus-Money Handicap (+1)")
            else:
                score += 8
                pillars += 1
                reasons.append("Small Fav Spread <=3.5 (+8)")
        elif mkt_tier == "mid_sp":
            score += 4
            reasons.append("Mid Fav Spread (+4)")
        elif mkt_tier == "short_dog_sp":
            score += 7
            pillars += 1
            reasons.append("Short Dog Spread (+7)")
        elif mkt_tier == "blocked":
            score -= 25
            reasons.append("Outside Odds/Spread Cap (-25)")

        # Pillar 2A: ESPN BPI/FPI Model & Market +EV% Edge (NBA/NFL/CFB — reduced base until positive shadow ROI proven)
        if s_bpi is not None and s_mkt is not None and s_ml is not None and label in ("NBA", "NFL", "CFB"):
            dec_o = american_to_decimal(s_ml)
            ev_pct = ((s_bpi / 100.0) * dec_o - 1.0) * 100.0
            if ev_pct >= 5.0 and (s_bpi - s_mkt) >= 3.5:
                pts = _w(8, "bpi_ev")
                score += pts
                pillars += 1
                indep_edges += 1
                reasons.append(f"BPI/FPI +{ev_pct:.1f}% EV (+{pts})")
            elif ev_pct >= 2.5 and (s_bpi - s_mkt) >= 2.0:
                pts = _w(5, "bpi_ev")
                score += pts
                pillars += 1
                indep_edges += 1
                reasons.append(f"BPI/FPI +{ev_pct:.1f}% EV (+{pts})")
            elif (s_bpi - s_mkt) <= -4.0:
                score -= 12
                reasons.append("Model Disagrees (-12)")

        # Pillar 2B: Bart Torvik NCAAM Adjusted Efficiency (Barthag Log5 + HCA) vs Market
        if label == "NCAAM" and s_torv is not None and s_mkt is not None and s_ml is not None:
            dec_o = american_to_decimal(s_ml)
            t_ev = ((s_torv / 100.0) * dec_o - 1.0) * 100.0
            if t_ev >= 5.0 and (s_torv - s_mkt) >= 4.0:
                pts = _w(13, "torvik_ev")
                score += pts
                pillars += 1
                indep_edges += 1
                reasons.append(f"Torvik AdjEff +{t_ev:.1f}% EV (+{pts})")
            elif t_ev >= 2.5 and (s_torv - s_mkt) >= 2.5:
                pts = _w(8, "torvik_ev")
                score += pts
                pillars += 1
                indep_edges += 1
                reasons.append(f"Torvik AdjEff +{t_ev:.1f}% EV (+{pts})")
            elif (s_torv - s_mkt) <= -5.0:
                score -= 10
                reasons.append("Torvik Disagrees (-10)")

        # Pillar 3: Last-5-Games Form & Scoring Margin (proven #2 shadow ROI pillar)
        if f"FORM EDGE: {s_abbr}" in tags_joined:
            pts = _w(12, "l5_form")
            score += pts
            pillars += 1
            indep_edges += 1
            reasons.append(f"Major L5 Form Edge (+{pts})")
        elif s_abbr in l5_parsed and o_abbr in l5_parsed:
            sw, sl, sm = l5_parsed[s_abbr]
            ow, ol, om = l5_parsed[o_abbr]
            if sw > ow and sm > om:
                pts = _w(7, "l5_form")
                score += pts
                pillars += 1
                indep_edges += 1
                reasons.append(f"L5 Edge {sw}-{sl} ({sm:+.1f}) (+{pts})")
            elif sw <= 1 and sl >= 4:
                score -= 10
                reasons.append(f"Cold L5 {sw}-{sl} (-10)")
            elif sw >= 4 and sm >= 3.0:
                pts = _w(5, "l5_form")
                score += pts
                indep_edges += 1
                reasons.append(f"Hot L5 {sw}-{sl} (+{pts})")

        # Pillar 3B: Season Scoring / Net Differential & Lucky-Record Regression Guard
        if net_diff_info.get("edge_side") == s_abbr and net_diff_info.get("edge_pts", 0) > 0:
            pts = _w(net_diff_info["edge_pts"], "net_diff")
            score += pts
            pillars += 1
            indep_edges += 1
            reasons.append(f"Season Net-Diff Edge (+{pts})")
        if s_abbr in (net_diff_info.get("regression_sides") or set()):
            score -= 6
            reasons.append("Regression Risk Neg NetDiff (-6)")

        # Pillar 4: Sharp Line Movement & Timing (hard auto-kill on Late Chased Steam; base 12 requires fundamental backup to reach 78%)
        if "ALREADY STEAMED" in tags_joined and f"toward {s_abbr}" in tags_joined:
            score -= 30
            is_chased_steam = True
            reasons.append("Late Chased Steam Auto-Kill (-30)")
        elif ("SPREAD STEAM: Moved" in tags_joined and f"toward {s_abbr}" in tags_joined) or (
            f"ML STEAM: Sharp action steamed {s_abbr}" in tags_joined
        ):
            pts = _w(12, "sharp_steam")
            score += pts
            pillars += 1
            indep_edges += 1
            reasons.append(f"Sharp Steam (+{pts})")
        elif ("SPREAD STEAM: Moved" in tags_joined and f"toward {o_abbr}" in tags_joined) or (
            f"ML STEAM: Sharp action steamed {o_abbr}" in tags_joined
        ):
            score -= 15
            reasons.append("Fighting Reverse Steam (-15)")

        # Pillar 5A: Schedule Fatigue (0d-Rest B2B + 3-in-4 Nights Density)
        has_b2b_signal = False
        if f"FATIGUE EDGE: {o_abbr} on" in tags_joined:
            pts = _w(12, "b2b_fatigue")
            score += pts
            pillars += 1
            indep_edges += 1
            has_b2b_signal = True
            reasons.append(f"Vs {o_abbr} 0d-Rest B2B (+{pts})")
        elif f"FATIGUE EDGE: {s_abbr} on" in tags_joined:
            score -= 15
            has_b2b_signal = True
            reasons.append("On 0d-Rest B2B (-15)")

        if not has_b2b_signal and density_info:
            s_3in4 = bool(density_info.get(s_abbr))
            o_3in4 = bool(density_info.get(o_abbr))
            if o_3in4 and not s_3in4:
                pts = _w(7, "b2b_fatigue")
                score += pts
                pillars += 1
                indep_edges += 1
                reasons.append(f"Vs {o_abbr} 3-in-4 Fatigue (+{pts})")
            elif s_3in4 and not o_3in4:
                score -= 8
                reasons.append("On 3-in-4 Fatigue (-8)")

        # Pillar 5B: NHL Goalie SV% Mismatch + MoneyPuck 5v5 xGF% & Goalie GSAx
        goalie_pts_added = 0
        if f"GOALIE MISMATCH EDGE: {s_abbr}" in tags_joined:
            pts = _w(12, "goalie_edge")
            score += pts
            goalie_pts_added += pts
            pillars += 1
            indep_edges += 1
            reasons.append(f"NHL Goalie Mismatch (+{pts})")

        if label == "NHL" and moneypuck_info:
            xgf_map = moneypuck_info.get("xgf") or {}
            s_xgf = xgf_map.get(s_abbr)
            o_xgf = xgf_map.get(o_abbr)
            if s_xgf is not None and o_xgf is not None:
                if (s_xgf - o_xgf) >= 4.5:
                    pts = _w(9, "moneypuck_xgf")
                    score += pts
                    pillars += 1
                    indep_edges += 1
                    reasons.append(f"MoneyPuck xGF% Edge ({s_xgf:.1f}% vs {o_xgf:.1f}%) (+{pts})")
                elif (s_xgf - o_xgf) <= -4.5:
                    score -= 7
                    reasons.append(f"MoneyPuck xGF% Deficit ({s_xgf:.1f}% vs {o_xgf:.1f}%) (-7)")

            gsax_map = moneypuck_info.get("gsax") or {}
            s_gsax = gsax_map.get(s_abbr)
            o_gsax = gsax_map.get(o_abbr)
            if s_gsax is not None and o_gsax is not None:
                if (s_gsax - o_gsax) >= 5.0:
                    raw_g = _w(8, "goalie_edge")
                    g_pts = max(0, min(raw_g, 16 - goalie_pts_added))
                    if g_pts > 0:
                        score += g_pts
                        if goalie_pts_added == 0:
                            pillars += 1
                            indep_edges += 1
                        goalie_pts_added += g_pts
                        reasons.append(f"Goalie GSAx Edge ({s_gsax:+.1f} vs {o_gsax:+.1f}) (+{g_pts})")
                elif (s_gsax - o_gsax) <= -5.0:
                    score -= 7
                    reasons.append(f"Goalie GSAx Deficit ({s_gsax:+.1f} vs {o_gsax:+.1f}) (-7)")

        # Pillar 5C: Home vs. Away Split Profile Edge
        if split_info.get("edge_side") == s_abbr and split_info.get("edge_pts", 0) > 0:
            pts = _w(split_info["edge_pts"], "home_road_split")
            split_lbl = "Home/Road Split" if is_home else "Road Warrior Split"
            score += pts
            pillars += 1
            indep_edges += 1
            reasons.append(f"{split_lbl} (+{pts})")
        elif split_info.get("edge_side") == o_abbr and split_info.get("opp_penalty", 0) < 0:
            pen = int(split_info["opp_penalty"])
            score += pen
            reasons.append(f"Poor Split Profile ({pen})")

        # Pillar 5D: Per-Game Key Injury Auto-Adjustment
        inj_pen = int((injury_info.get("penalties") or {}).get(s_abbr, 0))
        inj_bst = int((injury_info.get("boosts") or {}).get(s_abbr, 0))
        if inj_pen < 0:
            score += inj_pen
            reasons.append(f"Key Injury Penalty ({inj_pen})")
        if inj_bst > 0:
            score += inj_bst
            if inj_bst >= 4:
                pillars += 1
                indep_edges += 1
            reasons.append(f"Opp Key Injury Edge (+{inj_bst})")

        # Modest supporting record ties only (already largely priced into Vegas odds)
        sw_rec, sl_rec = _parse_rec_wins_losses(s_rec)
        ow_rec, ol_rec = _parse_rec_wins_losses(o_rec)
        if is_home and sw_rec > sl_rec:
            score += 2
            reasons.append("Home Winning Rec (+2)")
        if (sw_rec - sl_rec) - (ow_rec - ol_rec) >= 4:
            score += 1
            reasons.append("Record Superiority (+1)")

        # Plus-Money Underdog Penalty (unless 2+ independent signals align)
        if mkt_tier == "plus_dog" and indep_edges < 2:
            score -= 10
            reasons.append("Unconfirmed Underdog (-10)")

        # Pillar 6: Multi-Signal Confluence Bonus (requires genuinely independent signals)
        if pillars >= 3 and indep_edges >= 2:
            score += 8
            reasons.append(f"{pillars}-Pillar Confluence (+8)")
        elif pillars >= 2 and indep_edges >= 1:
            score += 4
            reasons.append("2-Pillar Confluence (+4)")

        # Sport-Specific Variance Haircuts (NHL goalie/OT & Soccer 3-way draw variance require deeper edge confluence)
        if label == "NHL":
            score -= 5
            reasons.append("NHL High-Variance Haircut (-5)")
        elif label in SOCCER_LABELS:
            score -= 5
            reasons.append("Soccer 3-Way Draw Variance Haircut (-5)")

        # Hard Rock Price Tax: downgrade plays where Hard Rock Bet's actual line/juice is materially worse than ESPN/sharp consensus
        hrb_tax = ex.get("hrb_tax") or {}
        if hrb_tax.get("matched"):
            if " ML " in f" {pick_str} ":
                ml_worse = float((hrb_tax.get("ml_worse_pct") or {}).get(s_abbr, 0.0) or 0.0)
                if ml_worse >= 3.0:
                    score -= 6
                    reasons.append(f"Hard Rock Price Tax +{ml_worse:.1f}% Vig (-6)")
            else:
                sp_worse_pts = float((hrb_tax.get("sp_worse_pts") or {}).get(s_abbr, 0.0) or 0.0)
                sp_worse_pct = float((hrb_tax.get("sp_worse_pct") or {}).get(s_abbr, 0.0) or 0.0)
                if sp_worse_pts >= 0.5 or sp_worse_pct >= 3.0:
                    score -= 6
                    reasons.append("Hard Rock Price Tax (-6)")

        # Guardrails: no high tier without an independent edge, and chased steam is strictly PASS
        if indep_edges == 0 and score > 73:
            score = 73
        if is_chased_steam and score > 62:
            score = 62

        if score > best_score:
            best_score = score
            best_pick_label = pick_str
            best_reasons = reasons

    g_floor = quant_signals.get_min_conf_floor(best_pick_label, reasons_txt=", ".join(best_reasons), is_prop=False, sport=label)
    final_score, bar, tier = _format_confidence_meter(best_score, min_floor=g_floor)
    return f"[CONFIDENCE METER: {final_score}% | {bar} | {tier} -> Top Play: {best_pick_label} ({', '.join(best_reasons)})]"


def _compute_total_confidence(
    label,
    a_abbr,
    h_abbr,
    t_open,
    t_close,
    t_over_odds,
    t_under_odds,
    l5_totals,
    net_diff_info=None,
    weather_info=None,
    density_info=None,
    b2b_teams=None,
    a_name="",
    h_name="",
    parsed_goalies=None,
    moneypuck_info=None,
    injury_info=None,
    tags=None,
    hrb_tax=None,
    pillar_weights=None,
):
    """
    Deterministic 0-99 Confidence Meter for Full-Game Totals (Over / Under) across NBA, NCAAM, NFL, CFB, NHL & Soccer.
    Combines independent quantitative signals:
    1. Sharp Total Line Steam (Open vs Close O/U; auto-kill chased totals)
    2. Combined L5 Game-Total Scoring Pace vs Posted O/U
    3. Season Scoring Tempo Confirmation (avg PF + PA vs Posted O/U)
    4. Situational Totals Drivers (Outdoor NFL/CFB Weather, Dual B2B/3-in-4 Fatigue, NHL Goalie Duel SV%/GSAx, Key Offensive Outs)
    5. Odds Sweet-Spot & Multi-Signal Confluence (requires >= 2 independent signals to clear 74%).
    Returns (best_score: int, best_pick: str, best_reasons: list[str]) or (0, "", []).
    """
    if t_close is None or t_close <= 0:
        return 0, "", []

    pw = pillar_weights or {}

    def _tw(pts, key):
        return int(round(pts * float(pw.get(key, 1.0))))

    lbl = str(label or "").upper()
    is_low_scoring = lbl == "NHL" or lbl in SOCCER_LABELS
    is_fb = lbl in ("NFL", "CFB")
    o_odds = t_over_odds if t_over_odds is not None else -110
    u_odds = t_under_odds if t_under_odds is not None else -110

    exp_l5 = None
    if l5_totals and a_abbr in l5_totals and h_abbr in l5_totals:
        exp_l5 = round((float(l5_totals[a_abbr]) + float(l5_totals[h_abbr])) / 2.0, 1)
    season_tot = (net_diff_info or {}).get("season_tot_avg")

    w_info = weather_info or {}
    dens = density_info or {}
    b2b = b2b_teams or set()
    inj = injury_info or {}
    pg = parsed_goalies or {}
    mp_gsax = (moneypuck_info or {}).get("gsax") or {}

    best_score = 0
    best_pick = ""
    best_reasons = []

    for side_lbl, s_odds in (("Over", o_odds), ("Under", u_odds)):
        if s_odds < -155 or s_odds > 130:
            continue
        is_over = side_lbl == "Over"
        score = 50
        pillars = 0
        indep_edges = 0
        is_chased = False
        reasons = []

        # Pillar T1: Sharp Total Line Steam (Open vs Close)
        if t_open is not None:
            delta = t_close - t_open
            mag = abs(delta)
            aligned = (delta > 0 and is_over) or (delta < 0 and not is_over)
            chase_cap = 1.0 if is_low_scoring else (3.5 if is_fb else 4.5)
            steam_min = 0.5 if is_low_scoring else (1.0 if is_fb else 1.5)
            if mag >= chase_cap and aligned:
                score -= 25
                is_chased = True
                reasons.append(f"Late Chased Total Steam {t_open:g}->{t_close:g} (-25)")
            elif mag >= steam_min:
                if aligned:
                    pts = _tw(14, "sharp_steam")
                    score += pts
                    pillars += 1
                    indep_edges += 1
                    reasons.append(f"Sharp Total Steam {t_open:g}->{t_close:g} (+{pts})")
                else:
                    score -= 12
                    reasons.append(f"Fighting Reverse Total Steam {t_open:g}->{t_close:g} (-12)")

        # Pillar T2: Combined L5 Game-Total Scoring Pace vs Posted O/U
        if exp_l5 is not None:
            pace_diff = (exp_l5 - t_close) if is_over else (t_close - exp_l5)
            hi_th = 0.85 if is_low_scoring else (6.0 if is_fb else 9.0)
            mid_th = 0.45 if is_low_scoring else (3.5 if is_fb else 5.5)
            if pace_diff >= hi_th:
                pts = _tw(12, "l5_form")
                score += pts
                pillars += 1
                indep_edges += 1
                reasons.append(f"L5 Total Pace {exp_l5:.1f} vs {t_close:g} (+{pts})")
            elif pace_diff >= mid_th:
                pts = _tw(8, "l5_form")
                score += pts
                pillars += 1
                indep_edges += 1
                reasons.append(f"L5 Total Pace {exp_l5:.1f} vs {t_close:g} (+{pts})")
            elif pace_diff <= -mid_th:
                score -= 8
                reasons.append(f"L5 Pace Opposes {side_lbl} ({exp_l5:.1f}) (-8)")

        # Pillar T3: Season Scoring Tempo Confirmation (avg PF + PA vs O/U)
        if season_tot is not None:
            s_diff = (season_tot - t_close) if is_over else (t_close - season_tot)
            s_th = 0.45 if is_low_scoring else (4.0 if is_fb else 6.0)
            if s_diff >= s_th:
                score += 8
                pillars += 1
                indep_edges += 1
                reasons.append(f"Season Pace {season_tot:.1f} vs {t_close:g} (+8)")
            elif s_diff <= -s_th:
                score -= 6
                reasons.append(f"Season Pace Opposes ({season_tot:.1f}) (-6)")

        # Pillar T4A: NFL/CFB Severe Outdoor Weather
        if is_fb and w_info.get("severe"):
            if not is_over:
                score += 12
                pillars += 1
                indep_edges += 1
                reasons.append("Severe Outdoor Weather Under (+12)")
            else:
                score -= 10
                reasons.append("Severe Outdoor Weather (-10)")

        # Pillar T4B: Dual Schedule Fatigue (NBA/NCAAM both teams tired legs -> Under)
        if lbl in ("NBA", "NCAAM"):
            a_tired = (a_name in b2b) or bool(dens.get(a_abbr))
            h_tired = (h_name in b2b) or bool(dens.get(h_abbr))
            if a_tired and h_tired and not is_over:
                score += 7
                pillars += 1
                indep_edges += 1
                reasons.append("Dual Fatigue Heavy Legs Under (+7)")

        # Pillar T4C: NHL Goalie Duel (Both Elite SV%/GSAx -> Under; Both Leaky -> Over)
        if lbl == "NHL":
            g_a = pg.get(a_abbr)
            g_h = pg.get(h_abbr)
            sv_a = g_a[1] if isinstance(g_a, (tuple, list)) and len(g_a) >= 2 else (g_a.get("sv") if isinstance(g_a, dict) else None)
            sv_h = g_h[1] if isinstance(g_h, (tuple, list)) and len(g_h) >= 2 else (g_h.get("sv") if isinstance(g_h, dict) else None)
            gsax_a = mp_gsax.get(a_abbr)
            gsax_h = mp_gsax.get(h_abbr)
            comb_gsax = (gsax_a + gsax_h) if (gsax_a is not None and gsax_h is not None) else None
            if (sv_a is not None and sv_h is not None and sv_a >= 0.915 and sv_h >= 0.915) or (comb_gsax is not None and comb_gsax >= 8.0):
                if not is_over:
                    score += 10
                    pillars += 1
                    indep_edges += 1
                    reasons.append("Elite NHL Goalie Duel Under (+10)")
                else:
                    score -= 8
                    reasons.append("Elite NHL Goalie Duel (-8)")
            elif (sv_a is not None and sv_h is not None and sv_a <= 0.895 and sv_h <= 0.895) or (comb_gsax is not None and comb_gsax <= -8.0):
                if is_over:
                    score += 10
                    pillars += 1
                    indep_edges += 1
                    reasons.append("Leaky NHL Goalie Matchup Over (+10)")
                else:
                    score -= 8
                    reasons.append("Leaky NHL Goalie Matchup (-8)")

        # Pillar T4D: Offensive Injury Suppression (QB out or both teams shorthanded -> Under)
        a_outs = len((inj.get("outs") or {}).get(a_abbr) or [])
        h_outs = len((inj.get("outs") or {}).get(h_abbr) or [])
        qb_out_any = any("QB OUT/DOUBTFUL" in tg for tg in (inj.get("tags") or []))
        if not is_over and (qb_out_any or (lbl in ("NBA", "NCAAM") and a_outs >= 2 and h_outs >= 2)):
            score += 7
            pillars += 1
            indep_edges += 1
            reasons.append("Key Offensive Injuries Under (+7)")

        # Pillar T5: Odds Sweet-Spot & Confluence
        if -130 <= s_odds <= 115:
            score += 5
            reasons.append(f"Total Odds Sweet-Spot ({s_odds:+d}) (+5)")
        elif -155 <= s_odds < -130:
            score += 2
            reasons.append(f"Playable Odds ({s_odds:+d}) (+2)")

        if pillars >= 3 and indep_edges >= 2:
            score += 8
            reasons.append(f"{pillars}-Pillar Total Confluence (+8)")
        elif pillars >= 2 and indep_edges >= 2:
            score += 4
            reasons.append("2-Pillar Total Confluence (+4)")

        # Hard Rock Price Tax: downgrade totals where HRB's actual line is >=0.5 pts worse or juice is >=3% worse
        ht = hrb_tax or {}
        if ht.get("matched"):
            w_pts = float(ht.get("tot_over_worse_pts" if is_over else "tot_under_worse_pts", 0.0) or 0.0)
            w_pct = float(ht.get("tot_over_worse_pct" if is_over else "tot_under_worse_pct", 0.0) or 0.0)
            if w_pts >= 0.5 or w_pct >= 3.0:
                score -= 6
                reasons.append("Hard Rock Price Tax (-6)")

        # Guardrails: strictly require >= 2 independent signals to clear calibrated Spread/Total floor (>=74%)
        if indep_edges < 2 and score > 73:
            score = 73
        if is_chased and score > 62:
            score = 62

        score = max(25, min(95, int(round(score))))
        if score > best_score:
            best_score = score
            best_pick = f"{side_lbl} {t_close:g} ({s_odds:+d})"
            best_reasons = reasons

    return best_score, best_pick, best_reasons


def fetch_espn_quant_matchups_and_props(
    return_marquee_meta=False,
    hrb_game_map=None,
    hrb_prop_map=None,
    overlay_stats=None,
):
    """
    100% Free Unlimited Quantitative Engine via ESPN API:
    - Live Spreads, Moneylines, Totals + Opening-to-Current Steam Moves
    - ESPN BPI / FPI Pre-Game Win Probability vs. No-Vig Market Implied Win% (+EV% & 1/4-Kelly)
    - Automated Back-to-Back (0-Days Rest) & Road Fatigue Detection
    - NHL Confirmed/Expected Starting Goalies + Season SV% & GAA
    - ESPN Core API Player Prop Steam Move Detection (Open vs. Current Prop Movement)
    - Marquee / Primetime Game Detection (National TV, AP Top-25, NFL Standalone, UCL, Soccer Big-6)
    """
    quant_games = []
    quant_props = []
    marquee_meta = {}
    est_tz = datetime.timezone(datetime.timedelta(hours=-5))
    now_est = datetime.datetime.now(est_tz)
    today_ymd = now_est.strftime("%Y%m%d")
    yesterday_ymd = (now_est - datetime.timedelta(days=1)).strftime("%Y%m%d")

    all_league_configs = [
        ("EPL", "soccer", "eng.1", None),
        ("UCL", "soccer", "uefa.champions", None),
        ("UEL", "soccer", "uefa.europa", None),
        ("LALIGA", "soccer", "esp.1", None),
        ("SERIEA", "soccer", "ita.1", None),
        ("BUNDESLIGA", "soccer", "ger.1", None),
        ("LIGUE1", "soccer", "fra.1", None),
        ("CFB", "football", "college-football", "80"),  # Division I FBS
        ("CFB", "football", "college-football", "81"),  # Division I FCS (lined games)
        ("NFL", "football", "nfl", None),
        ("NBA", "basketball", "nba", None),
        ("NHL", "hockey", "nhl", None),
        ("NCAAM", "basketball", "mens-college-basketball", "50"),
    ]
    soccer_labels = SOCCER_LABELS

    # Always scan ALL active leagues 7 days a week — never block a sport on weekends
    league_configs = all_league_configs
    quant_games.append("- [SLATE MODE] ALL-LEAGUE BEST-EV MODE ACTIVE (Scanning CFB FBS/FCS, NFL, NBA, NHL, NCAAM, EPL, UCL, UEL, La Liga, Serie A, Bundesliga, Ligue 1)")

    athlete_cache = {}
    seen_event_ids = set()

    # Load self-calibrated pillar weights from Shadow Grading Log (gracefully neutral 1.00x if <25 plays)
    pillar_weights, cal_note = quant_signals.load_shadow_pillar_weights()
    quant_games.append(f"- [CALIBRATION] {cal_note}")

    # Pre-fetch free external efficiency models once per scrape (fail safely to empty dicts if unreachable)
    active_labels = {c[0] for c in league_configs}
    torvik_ratings = quant_signals.fetch_barttorvik_ratings(now_est) if "NCAAM" in active_labels else {}
    moneypuck_data = quant_signals.fetch_moneypuck_nhl(now_est) if "NHL" in active_labels else {"teams": {}, "goalies": {}}

    for label, sport, league, groups in league_configs:
        base_sb = f"https://site.api.espn.com/apis/site/v2/sports/{sport}/{league}/scoreboard"
        # 1. Identify Back-to-Back (0d rest) & 3-in-4 Nights schedule density for NBA/NHL/NCAAM
        b2b_teams = set()
        games_in_3d = {}
        if label in ("NBA", "NHL", "NCAAM"):
            try:
                b2b_teams, games_in_3d = quant_signals.fetch_recent_schedule_density(
                    base_sb, now_est, groups=groups, lookback_days=3
                )
            except Exception:
                pass

        # 2. Fetch Today's Games & Odds
        try:
            t_params = {"dates": today_ymd, "limit": 200}
            if groups:
                t_params["groups"] = groups
            events = requests.get(base_sb, params=t_params, timeout=12).json().get("events", [])
        except Exception:
            continue

        max_events = 65 if label == "CFB" else (80 if label == "NCAAM" else (25 if label in ("NFL", *soccer_labels) else 25))
        eligible_events = []
        for e in events:
            eid = str(e.get("id", ""))
            if not eid or eid in seen_event_ids:
                continue
            if e.get("status", {}).get("type", {}).get("state", "") in ("in", "post"):
                continue
            # Strictly keep events whose EST kickoff/tipoff date is today (ESPN CFB Bowl Week ignores single-day dates=)
            raw_ev_dt = e.get("date", "")
            if raw_ev_dt:
                try:
                    ev_dt_est = datetime.datetime.fromisoformat(raw_ev_dt.replace("Z", "+00:00")).astimezone(est_tz)
                    if ev_dt_est.strftime("%Y%m%d") != today_ymd:
                        continue
                except Exception:
                    pass
            # Skip unlined FCS / mid-major NCAAM games so we only score bettable markets
            if groups in ("81", "50") and not ((e.get("competitions") or [{}])[0].get("odds")):
                continue
            eligible_events.append(e)
            if len(eligible_events) >= max_events:
                break

        pre_ids = [str(e.get("id", "")) for e in eligible_events if e.get("id")]
        summary_cache = quant_signals.prefetch_espn_summaries(sport, league, pre_ids, max_workers=8, timeout=10)

        for ev in eligible_events:
            ev_id = str(ev.get("id", ""))
            seen_event_ids.add(ev_id)
            status_state = ev.get("status", {}).get("type", {}).get("state", "")
            # Skip already-finished OR already-live games so curator only picks upcoming playable slots
            if status_state in ("in", "post"):
                continue

            # Parse exact EST kickoff/tipoff time & assign Sequential Time-Slot Window
            time_est_str = "TBD EST"
            slot_tag = "[WINDOW 5: 6:30-9:00 PM PRIMETIME]"
            dt_est = None
            raw_date = ev.get("date", "")
            if raw_date:
                try:
                    dt_utc = datetime.datetime.fromisoformat(raw_date.replace("Z", "+00:00"))
                    dt_est = dt_utc.astimezone(est_tz)
                    time_est_str = dt_est.strftime("%I:%M %p EST").lstrip("0")
                    hr_dec = dt_est.hour + dt_est.minute / 60.0
                    if hr_dec < 9.5:
                        slot_tag = "[WINDOW 1: 7:30 AM EARLY MORNING]"
                    elif hr_dec < 11.75:
                        slot_tag = "[WINDOW 2: 10:00 AM LATE MORNING]"
                    elif hr_dec < 14.75:
                        slot_tag = "[WINDOW 3: 12:00-2:30 PM EARLY AFTERNOON]"
                    elif hr_dec < 18.25:
                        slot_tag = "[WINDOW 4: 3:00-6:00 PM LATE AFTERNOON]"
                    elif hr_dec < 21.25:
                        slot_tag = "[WINDOW 5: 6:30-9:00 PM PRIMETIME]"
                    else:
                        slot_tag = "[WINDOW 6: 9:30 PM+ LATE NIGHT]"
                except Exception:
                    pass

            comps = ev.get("competitions", [])
            if not comps:
                continue
            comp = comps[0]
            competitors = comp.get("competitors", [])
            if len(competitors) < 2:
                continue

            home = next((c for c in competitors if c.get("homeAway") == "home"), None)
            away = next((c for c in competitors if c.get("homeAway") == "away"), None)
            if not home or not away:
                continue

            h_name = home.get("team", {}).get("displayName", "")
            a_name = away.get("team", {}).get("displayName", "")
            h_abbr = home.get("team", {}).get("abbreviation", h_name)
            a_abbr = away.get("team", {}).get("abbreviation", a_name)
            matchup = f"{a_name} @ {h_name}"
            is_marquee, mq_reason = _detect_marquee_game(label, ev, comp, home, away, dt_est)
            is_tentpole, tentpole_badge, tentpole_reason = _detect_tentpole_event(label, ev, comp, dt_est)
            if is_tentpole:
                is_marquee = True
                mq_reason = tentpole_reason or mq_reason or tentpole_badge

            # Extract Overall / Home / Road records (+ Soccer 5-match form string if present)
            h_rec = next((r.get("summary", "") for r in home.get("records", []) if r.get("type") == "total"), "")
            a_rec = next((r.get("summary", "") for r in away.get("records", []) if r.get("type") == "total"), "")
            rec_str = f"({a_abbr} {a_rec} @ {h_abbr} {h_rec})" if (h_rec or a_rec) else ""

            tags = []
            odds_summary = []

            # Home vs. Away Split Profile (Zero extra requests — directly inside scoreboard records)
            split_info = quant_signals.extract_home_away_splits(home, away, h_abbr, a_abbr)
            if split_info.get("summary_str"):
                odds_summary.append(split_info["summary_str"])
            if split_info.get("tag"):
                tags.append(split_info["tag"])

            # European Soccer (EPL / UCL / La Liga) 5-match form string directly from scoreboard (e.g. "WWDLW")
            if label in soccer_labels:
                a_form = str(away.get("form", "") or "").upper()
                h_form = str(home.get("form", "") or "").upper()
                if a_form and h_form:
                    a_w = a_form.count("W")
                    h_w = h_form.count("W")
                    a_pts = a_w * 3 + a_form.count("D")
                    h_pts = h_w * 3 + h_form.count("D")
                    tags.append(f"[{label} L5 Form: {a_abbr} {a_form} ({a_pts}pts) vs {h_abbr} {h_form} ({h_pts}pts)]")
                    if (h_pts - a_pts) >= 5:
                        tags.append(f"[📈 FORM EDGE: {h_abbr} L5 {h_form} ({h_pts}pts) vs {a_abbr} L5 {a_form} ({a_pts}pts)]")
                    elif (a_pts - h_pts) >= 5:
                        tags.append(f"[📈 FORM EDGE: {a_abbr} L5 {a_form} ({a_pts}pts) vs {h_abbr} L5 {h_form} ({h_pts}pts)]")

            # Back-to-Back (0d rest) & 3-in-4 Nights Schedule Density Fatigue Flags
            a_b2b = a_name in b2b_teams
            h_b2b = h_name in b2b_teams
            density_info = {}
            if a_b2b and not h_b2b:
                tags.append(f"[⚠️ FATIGUE EDGE: {a_abbr} on Road Back-to-Back (0d rest) vs Rested {h_abbr}]")
            elif h_b2b and not a_b2b:
                tags.append(f"[⚠️ FATIGUE EDGE: {h_abbr} on Back-to-Back (0d rest) vs Rested {a_abbr}]")
            elif label in ("NBA", "NHL", "NCAAM") and games_in_3d:
                a_3in4 = games_in_3d.get(a_name, 0) >= 2
                h_3in4 = games_in_3d.get(h_name, 0) >= 2
                density_info = {a_abbr: a_3in4, h_abbr: h_3in4}
                if a_3in4 and not h_3in4:
                    tags.append(f"[⚠️ 3-IN-4 FATIGUE: {a_abbr} playing 3rd game in 4 nights vs Rested {h_abbr}]")
                elif h_3in4 and not a_3in4:
                    tags.append(f"[⚠️ 3-IN-4 FATIGUE: {h_abbr} playing 3rd game in 4 nights vs Rested {a_abbr}]")

            # Extract Odds & Opening-to-Current Steam Movement from Scoreboard
            odds_list = comp.get("odds", [])
            h_ml_close = a_ml_close = d_ml_close = None
            h_sp_close = None
            h_sp_odds = a_sp_odds = None
            t_open = t_close = t_over_odds = t_under_odds = None
            h_bpi = a_bpi = None
            l5_parsed = {}
            l5_totals = {}
            parsed_goalies = {}
            injury_info = {}
            weather_info = {}
            net_diff_info = {}
            torvik_probs = (None, None)
            moneypuck_info = {}
            hrb_tax = {}
            if odds_list:
                od = odds_list[0]
                details = od.get("details", "")
                ou = od.get("overUnder", "")
                if details or ou:
                    odds_summary.append(f"Spread: {details} | O/U: {ou}")

                # Moneyline close vs open (plus 3-way Draw odds for Soccer)
                ml = od.get("moneyline", {})
                h_ml_close = _safe_int_odds(ml.get("home", {}).get("close", {}).get("odds"))
                a_ml_close = _safe_int_odds(ml.get("away", {}).get("close", {}).get("odds"))
                d_ml_close = _safe_int_odds(ml.get("draw", {}).get("close", {}).get("odds"))
                h_ml_open = _safe_int_odds(ml.get("home", {}).get("open", {}).get("odds"))
                if h_ml_close is not None and a_ml_close is not None:
                    draw_str = f" / Draw ({d_ml_close:+d})" if d_ml_close is not None else ""
                    odds_summary.append(f"ML: {a_abbr} ({a_ml_close:+d}) / {h_abbr} ({h_ml_close:+d}){draw_str}")
                if h_ml_open is not None and h_ml_close is not None:
                    imp_diff = (american_to_implied(h_ml_close) - american_to_implied(h_ml_open)) * 100.0
                    if abs(imp_diff) >= 8.0:
                        steamed_team = h_abbr if imp_diff > 0 else a_abbr
                        tags.append(
                            f"[⚠️ ML ALREADY STEAMED ({imp_diff:+.1f}% implied prob shift toward {steamed_team}) — DO NOT CHASE LATE]"
                        )
                    elif abs(imp_diff) >= 3.5:
                        steamed_team = h_abbr if imp_diff > 0 else a_abbr
                        tags.append(f"[🔥 ML STEAM: Sharp action steamed {steamed_team} ML ({imp_diff:+.1f}% implied prob shift)]")

                # Point Spread close vs open
                ps = od.get("pointSpread", {})
                h_sp_close = _safe_float_line(ps.get("home", {}).get("close", {}).get("line"))
                h_sp_open = _safe_float_line(ps.get("home", {}).get("open", {}).get("line"))
                h_sp_odds = _safe_int_odds(ps.get("home", {}).get("close", {}).get("odds"))
                a_sp_odds = _safe_int_odds(ps.get("away", {}).get("close", {}).get("odds"))
                if h_sp_close is not None and h_sp_odds is not None and a_sp_odds is not None:
                    odds_summary.append(
                        f"Spread Prices: {a_abbr} {-h_sp_close:+.1f} ({a_sp_odds:+d}) / {h_abbr} {h_sp_close:+.1f} ({h_sp_odds:+d})"
                    )
                if h_sp_open is not None and h_sp_close is not None and abs(h_sp_close - h_sp_open) >= 1.0:
                    moved_toward = h_abbr if h_sp_close < h_sp_open else a_abbr
                    delta_sp = abs(h_sp_close - h_sp_open)
                    chased_sp_thresh = 1.0 if (label in soccer_labels or label == "NHL") else 2.5
                    if delta_sp >= chased_sp_thresh:
                        tags.append(
                            f"[⚠️ SPREAD ALREADY STEAMED ({delta_sp:.1f} pts toward {moved_toward}: {h_sp_open:+.1f} -> {h_sp_close:+.1f}) — DO NOT CHASE LATE]"
                        )
                    else:
                        tags.append(
                            f"[🔥 SPREAD STEAM: Moved {delta_sp:.1f} pts toward {moved_toward} (Open {h_abbr} {h_sp_open:+.1f} -> Now {h_sp_close:+.1f})]"
                        )

                # Total close vs open (include Over/Under juice for European soccer totals like o2.5 / u2.5)
                tot = od.get("total", {})
                t_close = _safe_float_line(tot.get("over", {}).get("close", {}).get("line"))
                if t_close is None and ou not in ("", None):
                    t_close = _safe_float_line(ou)
                t_open = _safe_float_line(tot.get("over", {}).get("open", {}).get("line"))
                t_over_odds = _safe_int_odds(tot.get("over", {}).get("close", {}).get("odds"))
                t_under_odds = _safe_int_odds(tot.get("under", {}).get("close", {}).get("odds"))
                if t_close is not None and t_over_odds is not None and t_under_odds is not None and label in soccer_labels:
                    odds_summary.append(f"Total Prices: O{t_close} ({t_over_odds:+d}) / U{t_close} ({t_under_odds:+d})")
                if t_open is not None and t_close is not None and abs(t_close - t_open) >= 1.0:
                    dir_lbl = "OVER" if t_close > t_open else "UNDER"
                    delta_t = abs(t_close - t_open)
                    if delta_t >= 3.5:
                        tags.append(
                            f"[⚠️ TOTAL ALREADY STEAMED ({delta_t:.1f} pts toward {dir_lbl}: {t_open} -> {t_close}) — DO NOT CHASE LATE]"
                        )
                    else:
                        tags.append(f"[🔥 TOTAL STEAM: Moved {delta_t:.1f} pts toward {dir_lbl} (Open {t_open} -> Now {t_close})]")

            # Live Hard Rock Bet Line Overlay (replaces ESPN BET prices BEFORE EV & Confidence scoring)
            hrb_ent = _lookup_hrb_game_odds(hrb_game_map, label, a_name, h_name)
            if hrb_ent:
                if isinstance(overlay_stats, dict):
                    overlay_stats["games_matched"] = int(overlay_stats.get("games_matched", 0)) + 1

                espn_h_ml, espn_a_ml = h_ml_close, a_ml_close
                espn_h_sp, espn_h_sp_odds, espn_a_sp_odds = h_sp_close, h_sp_odds, a_sp_odds
                espn_t_close, espn_t_over_odds, espn_t_under_odds = t_close, t_over_odds, t_under_odds

                if hrb_ent.get("h_ml") is not None:
                    h_ml_close = hrb_ent["h_ml"]
                if hrb_ent.get("a_ml") is not None:
                    a_ml_close = hrb_ent["a_ml"]
                if hrb_ent.get("d_ml") is not None:
                    d_ml_close = hrb_ent["d_ml"]
                if hrb_ent.get("h_sp") is not None:
                    h_sp_close = hrb_ent["h_sp"]
                if hrb_ent.get("h_sp_odds") is not None:
                    h_sp_odds = hrb_ent["h_sp_odds"]
                if hrb_ent.get("a_sp_odds") is not None:
                    a_sp_odds = hrb_ent["a_sp_odds"]
                if hrb_ent.get("t_line") is not None:
                    t_close = hrb_ent["t_line"]
                if hrb_ent.get("t_over_odds") is not None:
                    t_over_odds = hrb_ent["t_over_odds"]
                if hrb_ent.get("t_under_odds") is not None:
                    t_under_odds = hrb_ent["t_under_odds"]

                # Compute per-side Hard Rock Price Tax vs ESPN consensus (positive = HRB is worse for the bettor)
                def _imp_worse(hrb_o, espn_o):
                    if hrb_o is None or espn_o is None:
                        return 0.0
                    return (american_to_implied(hrb_o) - american_to_implied(espn_o)) * 100.0

                hrb_tax = {
                    "matched": True,
                    "ml_worse_pct": {
                        a_abbr: _imp_worse(a_ml_close, espn_a_ml),
                        h_abbr: _imp_worse(h_ml_close, espn_h_ml),
                    },
                    "sp_worse_pts": {
                        a_abbr: (h_sp_close - espn_h_sp) if (h_sp_close is not None and espn_h_sp is not None) else 0.0,
                        h_abbr: (espn_h_sp - h_sp_close) if (h_sp_close is not None and espn_h_sp is not None) else 0.0,
                    },
                    "sp_worse_pct": {
                        a_abbr: _imp_worse(a_sp_odds, espn_a_sp_odds),
                        h_abbr: _imp_worse(h_sp_odds, espn_h_sp_odds),
                    },
                    "tot_over_worse_pts": (t_close - espn_t_close) if (t_close is not None and espn_t_close is not None) else 0.0,
                    "tot_under_worse_pts": (espn_t_close - t_close) if (t_close is not None and espn_t_close is not None) else 0.0,
                    "tot_over_worse_pct": _imp_worse(t_over_odds, espn_t_over_odds),
                    "tot_under_worse_pct": _imp_worse(t_under_odds, espn_t_under_odds),
                }

                # Replace stale ESPN price lines in odds_summary with live Hard Rock Bet prices
                odds_summary = [
                    s for s in odds_summary
                    if not s.startswith(("Spread:", "ML:", "Spread Prices:", "Total Prices:"))
                ]
                hrb_parts = ["[HRB LIVE]"]
                if h_sp_close is not None and h_sp_odds is not None and a_sp_odds is not None:
                    hrb_parts.append(
                        f"Spread: {a_abbr} {-h_sp_close:+.1f} ({a_sp_odds:+d}) / {h_abbr} {h_sp_close:+.1f} ({h_sp_odds:+d})"
                    )
                if h_ml_close is not None and a_ml_close is not None:
                    draw_str = f" / Draw ({d_ml_close:+d})" if d_ml_close is not None else ""
                    hrb_parts.append(f"ML: {a_abbr} ({a_ml_close:+d}) / {h_abbr} ({h_ml_close:+d}){draw_str}")
                if t_close is not None:
                    if t_over_odds is not None and t_under_odds is not None:
                        hrb_parts.append(f"O/U: {t_close:g} (O {t_over_odds:+d} / U {t_under_odds:+d})")
                    else:
                        hrb_parts.append(f"O/U: {t_close:g}")
                odds_summary.append(" | ".join(hrb_parts))

            # Bart Torvik NCAAM Adjusted Efficiency Win Probabilities (Zero per-game network calls!)
            if label == "NCAAM" and torvik_ratings:
                a_loc = away.get("team", {}).get("location", "")
                h_loc = home.get("team", {}).get("location", "")
                a_tr = quant_signals.lookup_torvik_team(torvik_ratings, a_name, a_loc)
                h_tr = quant_signals.lookup_torvik_team(torvik_ratings, h_name, h_loc)
                a_tp, h_tp = quant_signals.compute_torvik_matchup_probs(
                    a_tr, h_tr, is_neutral=bool(comp.get("neutralSite", False))
                )
                if a_tp is not None and h_tp is not None:
                    torvik_probs = (a_tp, h_tp)
                    odds_summary.append(
                        f"Torvik AdjEff: {a_abbr} {a_tp:.1f}% (OE {a_tr['adjoe']:.1f}/DE {a_tr['adjde']:.1f}) vs {h_abbr} {h_tp:.1f}% (OE {h_tr['adjoe']:.1f}/DE {h_tr['adjde']:.1f})"
                    )
                    if h_ml_close is not None and a_ml_close is not None:
                        imp_h = american_to_implied(h_ml_close)
                        imp_a = american_to_implied(a_ml_close)
                        if (imp_h + imp_a) > 0:
                            mkt_h = power_devig_prob(imp_h, imp_a) * 100.0
                            mkt_a = power_devig_prob(imp_a, imp_h) * 100.0
                            if (h_tp - mkt_h) >= 3.5 and -155 <= h_ml_close <= 120:
                                ev_h = round(((h_tp / 100.0) * american_to_decimal(h_ml_close) - 1.0) * 100.0, 2)
                                if ev_h >= 2.5:
                                    tags.append(f"[📊 TORVIK +EV: {h_abbr} ML ({h_ml_close:+d}) | Torvik {h_tp:.1f}% vs Mkt {mkt_h:.1f}% | EV +{ev_h}%]")
                            elif (a_tp - mkt_a) >= 3.5 and -155 <= a_ml_close <= 120:
                                ev_a = round(((a_tp / 100.0) * american_to_decimal(a_ml_close) - 1.0) * 100.0, 2)
                                if ev_a >= 2.5:
                                    tags.append(f"[📊 TORVIK +EV: {a_abbr} ML ({a_ml_close:+d}) | Torvik {a_tp:.1f}% vs Mkt {mkt_a:.1f}% | EV +{ev_a}%]")

            # Fetch Event Summary for ESPN BPI/FPI Predictor, Injuries, Weather, Season NetDiff, L5 Form & NHL Goalies
            try:
                sum_data = summary_cache.get(ev_id)
                if sum_data is None:
                    sum_url = f"https://site.api.espn.com/apis/site/v2/sports/{sport}/{league}/summary?event={ev_id}"
                    sum_data = requests.get(sum_url, timeout=10).json()

                # Per-Game Key Injury Auto-Adjustment (Zero extra calls)
                injury_info = quant_signals.extract_game_injury_impact(sum_data, label, a_abbr, h_abbr, a_name, h_name)
                for itag in injury_info.get("tags") or []:
                    tags.append(itag)

                # Outdoor Weather Impact for NFL & CFB (Zero extra calls)
                weather_info = quant_signals.extract_game_weather(sum_data, label)
                if weather_info.get("tag"):
                    tags.append(weather_info["tag"])

                # Season Scoring / Net Differential & Lucky-Record Regression Guard (Zero extra calls)
                net_diff_info = quant_signals.extract_season_net_differential(
                    sum_data, home, away, label, a_abbr, h_abbr, a_rec, h_rec
                )
                if net_diff_info.get("summary_str"):
                    odds_summary.append(net_diff_info["summary_str"])
                for ntag in net_diff_info.get("tags") or []:
                    tags.append(ntag)

                # ESPN BPI / FPI Model Win Probability vs Power-Devigged Market Implied Probability
                # Restrict BPI/FPI +EV tags to high-information leagues (NBA, NFL, CFB — exclude noisy early-season mid-major CBB)
                # and High-Probability Moderate Favorite / Coin-Flip Sweet Spot (-150 to +110) without fighting reverse steam
                pred = sum_data.get("predictor", {})
                h_proj = pred.get("homeTeam", {}).get("gameProjection")
                a_proj = pred.get("awayTeam", {}).get("gameProjection")
                if h_proj is not None and a_proj is not None:
                    h_bpi = float(h_proj)
                    a_bpi = float(a_proj)
                    odds_summary.append(f"ESPN BPI/FPI WinProb: {a_abbr} {a_bpi:.1f}% / {h_abbr} {h_bpi:.1f}%")
                    if label in ("NBA", "NFL", "CFB") and h_ml_close is not None and a_ml_close is not None:
                        imp_h = american_to_implied(h_ml_close)
                        imp_a = american_to_implied(a_ml_close)
                        if (imp_h + imp_a) > 0:
                            mkt_h = power_devig_prob(imp_h, imp_a) * 100.0
                            mkt_a = power_devig_prob(imp_a, imp_h) * 100.0
                            steam_str = " ".join(tags)
                            if (
                                3.5 <= (h_bpi - mkt_h) <= 18.0
                                and -150 <= h_ml_close <= 110
                                and f"toward {a_abbr}" not in steam_str
                            ):
                                dec_h = american_to_decimal(h_ml_close)
                                ev_h = round(((h_bpi / 100.0) * dec_h - 1.0) * 100.0, 2)
                                if ev_h >= 2.5:
                                    tags.append(
                                        f"[📊 BPI/FPI +EV (Sweet-Spot): {h_abbr} ML ({h_ml_close:+d}) | BPI Win: {h_bpi:.1f}% vs PowerNoVig: {mkt_h:.1f}% | EV: +{ev_h}%]"
                                    )
                            elif (
                                3.5 <= (a_bpi - mkt_a) <= 18.0
                                and -150 <= a_ml_close <= 110
                                and f"toward {h_abbr}" not in steam_str
                            ):
                                dec_a = american_to_decimal(a_ml_close)
                                ev_a = round(((a_bpi / 100.0) * dec_a - 1.0) * 100.0, 2)
                                if ev_a >= 2.5:
                                    tags.append(
                                        f"[📊 BPI/FPI +EV (Sweet-Spot): {a_abbr} ML ({a_ml_close:+d}) | BPI Win: {a_bpi:.1f}% vs PowerNoVig: {mkt_a:.1f}% | EV: +{ev_a}%]"
                                    )

                # Last-5-Games Form, Scoring Margin & Combined Total Pace Extractor (Free inside ESPN summary!)
                l5_blocks = sum_data.get("lastFiveGames", [])
                l5_parsed = {}
                l5_totals = {}
                for tb in l5_blocks:
                    t_info = tb.get("team", {})
                    t_abbr = t_info.get("abbreviation", "")
                    t_id = str(t_info.get("id", ""))
                    evts_5 = tb.get("events", [])[:5]
                    if not t_abbr or not evts_5:
                        continue
                    w5 = 0
                    l5 = 0
                    margins = []
                    comb_tots = []
                    for g5 in evts_5:
                        gr = str(g5.get("gameResult", "")).upper()
                        if gr == "W":
                            w5 += 1
                        elif gr == "L":
                            l5 += 1
                        try:
                            hs = int(g5.get("homeTeamScore", 0) or 0)
                            as_ = int(g5.get("awayTeamScore", 0) or 0)
                            if (hs + as_) > 0:
                                comb_tots.append(hs + as_)
                            if str(g5.get("homeTeamId", "")) == t_id:
                                margins.append(hs - as_)
                            else:
                                margins.append(as_ - hs)
                        except Exception:
                            pass
                    avg_m = round(sum(margins) / len(margins), 1) if margins else 0.0
                    l5_parsed[t_abbr] = (w5, l5, avg_m)
                    if comb_tots:
                        l5_totals[t_abbr] = round(sum(comb_tots) / len(comb_tots), 1)
                if len(l5_parsed) == 2 and a_abbr in l5_parsed and h_abbr in l5_parsed:
                    aw, al, am = l5_parsed[a_abbr]
                    hw, hl, hm = l5_parsed[h_abbr]
                    odds_summary.append(f"L5 Form: {a_abbr} {aw}-{al} ({am:+.1f}) vs {h_abbr} {hw}-{hl} ({hm:+.1f})")
                    margin_thresh = 0.8 if label in soccer_labels else (1.2 if label == "NHL" else 4.5)
                    if (hw - aw) >= 2 and (hm - am) >= margin_thresh:
                        tags.append(f"[📈 FORM EDGE: {h_abbr} L5 {hw}-{hl} ({hm:+.1f} avg margin) vs {a_abbr} L5 {aw}-{al} ({am:+.1f})]")
                    elif (aw - hw) >= 2 and (am - hm) >= margin_thresh:
                        tags.append(f"[📈 FORM EDGE: {a_abbr} L5 {aw}-{al} ({am:+.1f} avg margin) vs {h_abbr} L5 {hw}-{hl} ({hm:+.1f})]")

                # NHL Probable / Confirmed Starting Goalies + Season SV% & GAA + MoneyPuck 5v5 xGF% & Goalie GSAx
                if label == "NHL":
                    goalie_stats_lookup = {}
                    g_block = sum_data.get("goalies")
                    if isinstance(g_block, dict):
                        for side_key in ("homeTeam", "awayTeam"):
                            side_obj = g_block.get(side_key)
                            if not isinstance(side_obj, dict):
                                continue
                            for g_ath in side_obj.get("athletes") or []:
                                gid = str(g_ath.get("id", ""))
                                st_map = {s.get("abbreviation"): s.get("displayValue") for s in g_ath.get("statistics") or []}
                                goalie_stats_lookup[gid] = (
                                    g_ath.get("displayName", ""),
                                    st_map.get("SV%", "N/A"),
                                    st_map.get("GAA", "N/A"),
                                )

                    goalie_notes = []
                    parsed_goalies = {}
                    probable_goalie_names = {}
                    for side_comp, side_abbr, side_ml in ((away, a_abbr, a_ml_close), (home, h_abbr, h_ml_close)):
                        probs = side_comp.get("probables", [])
                        if probs:
                            p0 = probs[0]
                            pid = str(p0.get("playerId", ""))
                            p_name = p0.get("athlete", {}).get("displayName", "Unknown")
                            p_status = p0.get("status", {}).get("name", "Probable")
                            probable_goalie_names[side_abbr] = p_name
                            _, sv_pct, gaa = goalie_stats_lookup.get(pid, (p_name, "N/A", "N/A"))
                            goalie_notes.append(f"{side_abbr}: {p_name} ({p_status}, {sv_pct} SV%, {gaa} GAA)")
                            try:
                                sv_f = float(sv_pct) if sv_pct != "N/A" else None
                                gaa_f = float(gaa) if gaa != "N/A" else None
                                if sv_f and gaa_f:
                                    parsed_goalies[side_abbr] = (p_name, sv_f, gaa_f, side_ml)
                            except Exception:
                                pass
                    if goalie_notes:
                        tags.append(f"[🥅 NHL GOALIES: {' vs '.join(goalie_notes)}]")
                    if len(parsed_goalies) == 2:
                        a_g, h_g = parsed_goalies.get(a_abbr), parsed_goalies.get(h_abbr)
                        if a_g and h_g:
                            if (a_g[1] - h_g[1]) >= 0.025 and a_g[3] is not None and -160 <= a_g[3] <= 135:
                                tags.append(
                                    f"[🎯 GOALIE MISMATCH EDGE: {a_abbr} ML ({a_g[3]:+d}) — {a_g[0]} ({a_g[1]:.3f} SV%, {a_g[2]:.2f} GAA) vs {h_g[0]} ({h_g[1]:.3f} SV%, {h_g[2]:.2f} GAA)]"
                                )
                            elif (h_g[1] - a_g[1]) >= 0.025 and h_g[3] is not None and -160 <= h_g[3] <= 135:
                                tags.append(
                                    f"[🎯 GOALIE MISMATCH EDGE: {h_abbr} ML ({h_g[3]:+d}) — {h_g[0]} ({h_g[1]:.3f} SV%, {h_g[2]:.2f} GAA) vs {a_g[0]} ({a_g[1]:.3f} SV%, {a_g[2]:.2f} GAA)]"
                                )

                    # MoneyPuck 5v5 xGF% + Goalie GSAx overlay
                    mp_teams = moneypuck_data.get("teams") or {}
                    mp_goalies = moneypuck_data.get("goalies") or {}
                    xgf_pair = {}
                    gsax_pair = {}
                    a_mp_t = mp_teams.get(str(a_abbr).upper())
                    h_mp_t = mp_teams.get(str(h_abbr).upper())
                    if a_mp_t and h_mp_t:
                        xgf_pair[a_abbr] = a_mp_t["xgf_pct"]
                        xgf_pair[h_abbr] = h_mp_t["xgf_pct"]
                        odds_summary.append(f"MoneyPuck 5v5 xGF%: {a_abbr} {a_mp_t['xgf_pct']:.1f}% vs {h_abbr} {h_mp_t['xgf_pct']:.1f}%")
                        if (h_mp_t["xgf_pct"] - a_mp_t["xgf_pct"]) >= 4.5:
                            tags.append(f"[🏒 MONEYPUCK xGF% EDGE: {h_abbr} {h_mp_t['xgf_pct']:.1f}% vs {a_abbr} {a_mp_t['xgf_pct']:.1f}%]")
                        elif (a_mp_t["xgf_pct"] - h_mp_t["xgf_pct"]) >= 4.5:
                            tags.append(f"[🏒 MONEYPUCK xGF% EDGE: {a_abbr} {a_mp_t['xgf_pct']:.1f}% vs {h_abbr} {h_mp_t['xgf_pct']:.1f}%]")
                    if a_abbr in probable_goalie_names and h_abbr in probable_goalie_names:
                        a_mg = mp_goalies.get(quant_signals._norm_exact(probable_goalie_names[a_abbr]))
                        h_mg = mp_goalies.get(quant_signals._norm_exact(probable_goalie_names[h_abbr]))
                        if a_mg and h_mg:
                            gsax_pair[a_abbr] = a_mg["gsax"]
                            gsax_pair[h_abbr] = h_mg["gsax"]
                            odds_summary.append(f"Goalie GSAx: {a_abbr} {a_mg['gsax']:+.1f} vs {h_abbr} {h_mg['gsax']:+.1f}")
                            if (h_mg["gsax"] - a_mg["gsax"]) >= 5.0:
                                tags.append(f"[🥅 GOALIE GSAx EDGE: {h_abbr} {h_mg['name']} ({h_mg['gsax']:+.1f}) vs {a_abbr} {a_mg['name']} ({a_mg['gsax']:+.1f})]")
                            elif (a_mg["gsax"] - h_mg["gsax"]) >= 5.0:
                                tags.append(f"[🥅 GOALIE GSAx EDGE: {a_abbr} {a_mg['name']} ({a_mg['gsax']:+.1f}) vs {h_abbr} {h_mg['name']} ({h_mg['gsax']:+.1f})]")
                    if xgf_pair or gsax_pair:
                        moneypuck_info = {"xgf": xgf_pair, "gsax": gsax_pair}

                # Multi-Signal Confluence Detector (2+ independent signals on the same game, excluding DO NOT CHASE warnings)
                edge_signals = [
                    t
                    for t in tags
                    if any(
                        k in t
                        for k in (
                            "FATIGUE EDGE",
                            "3-IN-4 FATIGUE",
                            "FORM EDGE",
                            "🔥 SPREAD STEAM",
                            "🔥 ML STEAM",
                            "BPI/FPI +EV",
                            "TORVIK +EV",
                            "GOALIE MISMATCH",
                            "GOALIE GSAx",
                            "MONEYPUCK xGF%",
                            "HOME/ROAD SPLIT",
                            "ROAD WARRIOR",
                            "INJURY IMPACT",
                            "NET-DIFF EDGE",
                        )
                    )
                ]
                if len(edge_signals) >= 2:
                    tags.append(f"[🏆 A+ CONFLUENCE ({len(edge_signals)} Signals Aligned)]")
            except Exception:
                pass

            # Compute Deterministic 0-99 Confidence Meter across Core + Multi-Model Quantitative Pillars
            extra_signals = {
                "split_info": split_info,
                "injury_info": injury_info,
                "weather_info": weather_info,
                "net_diff_info": net_diff_info,
                "torvik_probs": torvik_probs,
                "moneypuck_info": moneypuck_info,
                "density_info": density_info,
                "hrb_tax": hrb_tax,
            }
            conf_tag = ""
            try:
                conf_tag = _compute_matchup_confidence(
                    label=label,
                    a_abbr=a_abbr,
                    h_abbr=h_abbr,
                    a_rec=a_rec,
                    h_rec=h_rec,
                    a_ml=a_ml_close,
                    h_ml=h_ml_close,
                    h_sp=h_sp_close,
                    a_sp_odds=a_sp_odds,
                    h_sp_odds=h_sp_odds,
                    a_bpi=a_bpi,
                    h_bpi=h_bpi,
                    l5_parsed=l5_parsed,
                    tags=tags,
                    extra_signals=extra_signals,
                    pillar_weights=pillar_weights,
                )
                tags.append(conf_tag)
            except Exception:
                pass

            # Deterministic Full-Game Totals (Over/Under) Confidence Meter
            tot_score = 0
            tot_pick = ""
            tot_reasons = []
            try:
                tot_score, tot_pick, tot_reasons = _compute_total_confidence(
                    label=label,
                    a_abbr=a_abbr,
                    h_abbr=h_abbr,
                    t_open=t_open,
                    t_close=t_close,
                    t_over_odds=t_over_odds,
                    t_under_odds=t_under_odds,
                    l5_totals=l5_totals,
                    net_diff_info=net_diff_info,
                    weather_info=weather_info,
                    density_info=density_info,
                    b2b_teams=b2b_teams,
                    a_name=a_name,
                    h_name=h_name,
                    parsed_goalies=parsed_goalies,
                    moneypuck_info=moneypuck_info,
                    injury_info=injury_info,
                    tags=tags,
                    hrb_tax=hrb_tax,
                    pillar_weights=pillar_weights,
                )
            except Exception:
                tot_score, tot_pick, tot_reasons = 0, "", []

            if is_marquee:
                tags.insert(0, f"[MARQUEE: {mq_reason}]")
                mq_key = f"{label}:{matchup}"
                mq_entry = {
                    "label": label,
                    "matchup": matchup,
                    "a_name": a_name,
                    "h_name": h_name,
                    "a_abbr": a_abbr,
                    "h_abbr": h_abbr,
                    "slot_tag": slot_tag,
                    "time_est": time_est_str,
                    "reason": mq_reason,
                    "is_tentpole": is_tentpole,
                    "tentpole_badge": tentpole_badge,
                    "main_spread": h_sp_close,
                    "main_total": t_close,
                    "rec_str": rec_str,
                    "odds_summary": " | ".join(odds_summary),
                    "weather": weather_info,
                    "candidates": [],
                    "alt_rungs": [],
                }
                tags_blob = " ".join(tags)
                if conf_tag and "DO NOT CHASE LATE" not in tags_blob:
                    m_fg = re.search(
                        r"\[CONFIDENCE METER:\s*(\d{2,3})%\s*\|[^|]+\|\s*([^->]+?)\s*->\s*Top Play:\s*([^\]]+)\]",
                        conf_tag,
                    )
                    if m_fg:
                        fg_score = int(m_fg.group(1))
                        fg_top = m_fg.group(3).strip()
                        fg_pick = fg_top
                        fg_reasons = ""
                        m_pr = re.match(r"^(.+?\([+-]\d{3,4}\))\s*\((.+)\)$", fg_top)
                        if m_pr:
                            fg_pick = m_pr.group(1).strip()
                            fg_reasons = m_pr.group(2).strip()
                        # Expand team abbreviation prefix to full team name for crisp marquee pick display
                        if a_abbr and re.match(rf"^{re.escape(a_abbr)}\b", fg_pick):
                            fg_pick = re.sub(rf"^{re.escape(a_abbr)}\b", a_name, fg_pick, count=1)
                        elif h_abbr and re.match(rf"^{re.escape(h_abbr)}\b", fg_pick):
                            fg_pick = re.sub(rf"^{re.escape(h_abbr)}\b", h_name, fg_pick, count=1)
                        m_fo = re.search(r"\(([+-]\d{3,4})\)", fg_pick)
                        fg_odds = int(m_fo.group(1)) if m_fo else None
                        if fg_odds is not None and -155 <= fg_odds <= 130 and "EXCEEDS" not in fg_pick:
                            mq_entry["candidates"].append({
                                "score": fg_score,
                                "pick": fg_pick,
                                "market": "Full Game",
                                "reasons": fg_reasons,
                            })

                if tot_pick and (tot_score >= 74 or (is_tentpole and tot_score >= 60)):
                    mq_entry["candidates"].append({
                        "score": tot_score,
                        "pick": tot_pick,
                        "market": "Game Total",
                        "reasons": ", ".join(tot_reasons),
                    })

                # Severe Outdoor Weather + Non-Chased UNDER Candidate for Marquee NFL/CFB
                if (
                    label in ("NFL", "CFB")
                    and weather_info.get("severe")
                    and t_close is not None
                    and t_under_odds is not None
                    and -155 <= t_under_odds <= 130
                    and "TOTAL ALREADY STEAMED" not in tags_blob
                ):
                    w_score = 54
                    w_reasons = []
                    w_mph = float(weather_info.get("wind_mph") or 0.0)
                    if w_mph >= 18.0:
                        w_score += 14
                        w_reasons.append(f"Severe Wind {int(round(w_mph))}mph (+14)")
                    elif w_mph >= 15.0:
                        w_score += 10
                        w_reasons.append(f"High Wind {int(round(w_mph))}mph (+10)")
                    else:
                        w_score += 8
                        w_reasons.append("Severe Outdoor Weather (+8)")
                    if weather_info.get("is_precip"):
                        w_score += 6
                        w_reasons.append("Rain/Snow Precip (+6)")
                    if "TOTAL STEAM: Moved" in tags_blob and "toward UNDER" in tags_blob:
                        w_score += 10
                        w_reasons.append("Sharp Under Steam (+10)")
                    if -145 <= t_under_odds <= 110:
                        w_score += 6
                        w_reasons.append(f"Odds Sweet-Spot {t_under_odds:+d} (+6)")
                    else:
                        w_score += 3
                        w_reasons.append(f"Playable Odds {t_under_odds:+d} (+3)")
                    mq_entry["candidates"].append({
                        "score": min(96, w_score),
                        "pick": f"Under {t_close} ({t_under_odds:+d})",
                        "market": "Weather Total",
                        "reasons": ", ".join(w_reasons),
                    })

                marquee_meta[mq_key] = mq_entry

            if odds_summary or tags:
                quant_games.append(
                    f"- [{label} QUANT] {slot_tag} ({time_est_str}) {matchup} {rec_str} -> {' | '.join(odds_summary)}"
                    + ((" -> " + " ".join(tags)) if tags else "")
                )

            if tot_score >= 60 and tot_pick:
                t_floor = quant_signals.get_min_conf_floor(tot_pick, reasons_txt=", ".join(tot_reasons), is_prop=False, sport=label)
                ts_val, ts_bar, ts_tier = _format_confidence_meter(tot_score, min_floor=t_floor)
                quant_games.append(
                    f"- [{label} TOTAL QUANT] {slot_tag} ({time_est_str}) {matchup} {rec_str} -> {' | '.join(odds_summary)} -> "
                    f"[CONFIDENCE METER: {ts_val}% | {ts_bar} | {ts_tier} -> Top Play: {tot_pick} ({', '.join(tot_reasons)})]"
                )

            # 3. Scan ESPN Core API Player Props + Free L10 Game-Log Quant Model (NBA, NHL, and NFL)
            if label in ("NBA", "NHL", "NFL") and ev_id:
                try:
                    pb_items = []
                    for prov_id in (58, 100, 38):
                        pb_url = f"https://sports.core.api.espn.com/v2/sports/{sport}/leagues/{league}/events/{ev_id}/competitions/{ev_id}/odds/{prov_id}/propBets?lang=en&region=us&limit=150"
                        try:
                            r_pb = requests.get(pb_url, timeout=8)
                            if r_pb.status_code == 200:
                                pb_items = r_pb.json().get("items", []) or []
                                if pb_items:
                                    break
                        except Exception:
                            continue
                    allowed_espn_props = {
                        "Total Points",
                        "Total Rebounds",
                        "Total Assists",
                        "Total 3-Point Field Goals",
                        "Total Pts, Reb, & Ast",
                        "Total Shots on Goal",
                        "Total Passing Yards",
                        "Total Rushing Yards",
                        "Total Receiving Yards",
                        "Total Receptions",
                        "Total Passing Touchdowns",
                    }
                    a_tid = str((away.get("team") or {}).get("id", ""))
                    h_tid = str((home.get("team") or {}).get("id", ""))
                    raw_cands = []
                    seen_prop_keys = set()
                    for item in pb_items:
                        prop_name = item.get("type", {}).get("name", "")
                        if prop_name not in allowed_espn_props:
                            continue
                        cur_line = _safe_float_line(item.get("current", {}).get("target", {}).get("value"))
                        open_line = _safe_float_line(item.get("open", {}).get("target", {}).get("value"))
                        over_cur_odds = _safe_int_odds(
                            item.get("current", {}).get("over", {}).get("american")
                            or item.get("odds", {}).get("american", {}).get("value")
                        )
                        over_open_odds = _safe_int_odds(
                            item.get("open", {}).get("over", {}).get("american")
                            or item.get("odds", {}).get("american", {}).get("open")
                        )
                        under_cur_odds = _safe_int_odds(item.get("current", {}).get("under", {}).get("american"))
                        under_open_odds = _safe_int_odds(item.get("open", {}).get("under", {}).get("american"))
                        ath_ref = item.get("athlete", {}).get("$ref", "")
                        if cur_line is None or not ath_ref:
                            continue
                        valid_over = over_cur_odds is not None and -150 <= over_cur_odds <= 120
                        valid_under = under_cur_odds is not None and -150 <= under_cur_odds <= 120
                        if not valid_over and not valid_under:
                            continue
                        m_aid = re.search(r"/athletes/(\d+)", ath_ref)
                        ath_id = m_aid.group(1) if m_aid else ""
                        if not ath_id:
                            continue
                        line_delta = (cur_line - open_line) if open_line is not None else 0.0
                        if abs(line_delta) > 0.5:
                            continue
                        over_imp_shift = (
                            (american_to_implied(over_cur_odds) - american_to_implied(over_open_odds)) * 100.0
                            if (valid_over and over_open_odds is not None)
                            else 0.0
                        )
                        under_imp_shift = (
                            (american_to_implied(under_cur_odds) - american_to_implied(under_open_odds)) * 100.0
                            if (valid_under and under_open_odds is not None)
                            else 0.0
                        )
                        pk_key = (ath_id, prop_name)
                        if pk_key in seen_prop_keys:
                            continue
                        seen_prop_keys.add(pk_key)
                        # Prioritize early moderate steam (3-6.5%) and balanced main-market lines; avoid prioritizing already-chased steam
                        best_early = max(
                            over_imp_shift if 3.0 <= over_imp_shift < 7.0 else 0.0,
                            under_imp_shift if 3.0 <= under_imp_shift < 7.0 else 0.0,
                        )
                        ref_odds = over_cur_odds if valid_over else under_cur_odds
                        prio = (100.0 + best_early) if best_early >= 3.0 else (20.0 - abs(ref_odds + 110) / 10.0)
                        raw_cands.append(
                            (
                                prio,
                                ath_id,
                                ath_ref,
                                prop_name,
                                open_line,
                                cur_line,
                                over_open_odds,
                                over_cur_odds if valid_over else None,
                                over_imp_shift,
                                under_open_odds,
                                under_cur_odds if valid_under else None,
                                under_imp_shift,
                            )
                        )

                    raw_cands.sort(key=lambda x: x[0], reverse=True)
                    top_cands = raw_cands[:25]
                    if top_cands:
                        gamelogs_map = quant_signals.prefetch_espn_player_gamelogs(
                            sport, league, [c[1] for c in top_cands], max_workers=10
                        )
                    else:
                        gamelogs_map = {}

                    scored_props = []
                    for (
                        _prio,
                        ath_id,
                        ath_ref,
                        prop_name,
                        open_line,
                        cur_line,
                        over_open_odds,
                        over_cur_odds,
                        over_imp_shift,
                        under_open_odds,
                        under_cur_odds,
                        under_imp_shift,
                    ) in top_cands:
                        cached_ath = athlete_cache.get(ath_ref)
                        if isinstance(cached_ath, tuple):
                            p_name, p_team_abbr = cached_ath
                        else:
                            p_name = "Player"
                            p_team_abbr = ""
                            try:
                                ath_info = requests.get(ath_ref.replace("http://", "https://"), timeout=6).json()
                                p_name = ath_info.get("displayName", "Player")
                                t_ref = str((ath_info.get("team") or {}).get("$ref", ""))
                                m_tid = re.search(r"/teams/(\d+)", t_ref)
                                tid_s = m_tid.group(1) if m_tid else ""
                                if tid_s and tid_s == a_tid:
                                    p_team_abbr = a_abbr
                                elif tid_s and tid_s == h_tid:
                                    p_team_abbr = h_abbr
                            except Exception:
                                pass
                            athlete_cache[ath_ref] = (p_name, p_team_abbr)
                        if p_name == "Player":
                            continue

                        gl_stats = quant_signals.extract_prop_l10_stats(gamelogs_map.get(ath_id), prop_name)
                        # Overlay live Hard Rock Bet player prop line & odds BEFORE scoring (per-side, strictly within -150..+120)
                        hrb_p = (hrb_prop_map or {}).get((label, _norm_player_key(p_name), prop_name))
                        if hrb_p and isinstance(overlay_stats, dict):
                            overlay_stats["props_matched"] = int(overlay_stats.get("props_matched", 0)) + 1

                        # Strictly score each side with its OWN actual odds & directional shift (never apply Over odds to Under!)
                        side_candidates = []
                        if hrb_p and hrb_p.get("over_line") is not None and hrb_p.get("over_odds") is not None:
                            ho_line, ho_odds = hrb_p["over_line"], hrb_p["over_odds"]
                            if -150 <= ho_odds <= 120:
                                o_tax = 0
                                if (ho_line - cur_line) >= 0.5 or (
                                    over_cur_odds is not None
                                    and (american_to_implied(ho_odds) - american_to_implied(over_cur_odds)) * 100.0 >= 3.0
                                ):
                                    o_tax = -6
                                side_candidates.append(("Over", over_open_odds, ho_odds, ho_line, max(0.0, over_imp_shift), True, o_tax))
                        elif over_cur_odds is not None:
                            side_candidates.append(("Over", over_open_odds, over_cur_odds, cur_line, max(0.0, over_imp_shift), False, 0))

                        if hrb_p and hrb_p.get("under_line") is not None and hrb_p.get("under_odds") is not None:
                            hu_line, hu_odds = hrb_p["under_line"], hrb_p["under_odds"]
                            if -150 <= hu_odds <= 120:
                                u_tax = 0
                                if (cur_line - hu_line) >= 0.5 or (
                                    under_cur_odds is not None
                                    and (american_to_implied(hu_odds) - american_to_implied(under_cur_odds)) * 100.0 >= 3.0
                                ):
                                    u_tax = -6
                                side_candidates.append(("Under", under_open_odds, hu_odds, hu_line, max(0.0, under_imp_shift), True, u_tax))
                        elif under_cur_odds is not None:
                            side_candidates.append(("Under", under_open_odds, under_cur_odds, cur_line, max(0.0, under_imp_shift), False, 0))

                        best_p_sc = 0
                        best_p_res = []
                        best_p_dir = "Over"
                        best_p_ver = False
                        best_open_o = None
                        best_cur_o = None
                        best_cur_line = cur_line
                        best_imp_s = 0.0
                        best_is_hrb = False
                        for d_opt, s_open_o, s_cur_o, s_cur_line, s_imp_s, s_is_hrb, s_tax_pen in side_candidates:
                            sc_i, rs_i, ver_i = quant_signals.score_quant_player_prop(
                                label=label,
                                prop_name=prop_name,
                                dir_side=d_opt,
                                cur_line=s_cur_line,
                                cur_odds=s_cur_o,
                                imp_shift=s_imp_s,
                                gamelog_stats=gl_stats,
                                player_name=p_name,
                                team_abbr=p_team_abbr,
                                injury_info=injury_info,
                                weather_info=weather_info,
                                pillar_weights=pillar_weights,
                            )
                            if s_tax_pen < 0 and sc_i > 0:
                                sc_i = max(25, sc_i + s_tax_pen)
                                rs_i = list(rs_i) + ["Hard Rock Price Tax (-6)"]
                                ver_i = bool(ver_i) and (sc_i >= 86)
                            if sc_i > best_p_sc:
                                best_p_sc = sc_i
                                best_p_res = rs_i
                                best_p_dir = d_opt
                                best_p_ver = ver_i
                                best_open_o = s_open_o
                                best_cur_o = s_cur_o
                                best_cur_line = s_cur_line
                                best_imp_s = s_imp_s
                                best_is_hrb = s_is_hrb

                        # Strict >=86% bar for ESPN-only real-money props; keep 60-85% props as shadow watch lines for calibration
                        if best_cur_o is not None and best_p_sc >= 86 and best_p_ver:
                            scored_props.append((best_p_sc, True, p_name, prop_name, best_p_dir, open_line, best_cur_line, best_open_o, best_cur_o, best_p_res, best_is_hrb))
                        elif best_cur_o is not None and best_p_sc >= 60 and (best_p_ver or 3.0 <= best_imp_s < 7.0 or best_p_sc >= 68):
                            scored_props.append((best_p_sc, False, p_name, prop_name, best_p_dir, open_line, best_cur_line, best_open_o, best_cur_o, best_p_res, best_is_hrb))

                    scored_props.sort(key=lambda x: (1 if x[1] else 0, x[0]), reverse=True)
                    ver_emitted = 0
                    watch_emitted = 0
                    for p_score, is_ver, p_name, prop_name, dir_side, open_line, cur_line, open_odds, cur_odds, p_reasons, is_hrb in scored_props:
                        if is_ver:
                            if ver_emitted >= 3:
                                continue
                            ver_emitted += 1
                        else:
                            if watch_emitted >= 5:
                                continue
                            watch_emitted += 1
                        p_reasons_str = ", ".join(p_reasons)
                        p_is_sharp = bool(quant_signals.SHARP_PROP_BACKED_RE.search(p_reasons_str))
                        p_floor = quant_signals.get_min_conf_floor(
                            f"{p_name} {dir_side} {cur_line:g}",
                            reasons_txt=p_reasons_str,
                            is_prop=True,
                            is_sharp_prop=p_is_sharp,
                            sport=label,
                        )
                        ps_val, ps_bar, ps_tier = _format_confidence_meter(p_score, min_floor=p_floor)
                        clean_pn = prop_name.replace("Total ", "")
                        ver_tag = "[QUANT PROP VERIFIED] " if is_ver else ""
                        open_txt = f"[Open {open_line} ({open_odds:+d}) -> Now {cur_line} ({cur_odds:+d})] " if open_odds is not None else ""
                        hrb_suffix = " [HRB LIVE]" if is_hrb else ""
                        quant_props.append(
                            f"- [{label} PROP STEAM] {slot_tag} ({time_est_str}) {p_name} ({matchup}) {clean_pn} {dir_side} {cur_line:g} ({cur_odds:+d}) "
                            f"{ver_tag}{open_txt}"
                            f"[CONFIDENCE METER: {ps_val}% | {ps_bar} | {ps_tier} -> Top Play: {p_name} {dir_side} {cur_line:g} {clean_pn} ({cur_odds:+d}) ({', '.join(p_reasons)})]{hrb_suffix}"
                        )
                        if is_marquee and is_ver:
                            mq_key = f"{label}:{matchup}"
                            if mq_key in marquee_meta:
                                marquee_meta[mq_key]["candidates"].append({
                                    "score": ps_val,
                                    "pick": f"{p_name} {dir_side} {cur_line:g} {clean_pn} ({cur_odds:+d})",
                                    "market": "Quant Player Prop",
                                    "reasons": ", ".join(p_reasons),
                                })
                except Exception:
                    pass

    if return_marquee_meta:
        return quant_games, quant_props, marquee_meta
    return quant_games, quant_props


def fetch_espn_intel():
    intel_lines = []
    for league, urls in ESPN_ENDPOINTS.items():
        try:
            news_resp = requests.get(urls["news"], timeout=12).json()
            articles = news_resp.get("articles", [])[:6]
            for art in articles:
                headline = art.get("headline", "").strip()
                desc = art.get("description", "").strip()
                if headline:
                    intel_lines.append(f"- [{league} NEWS] {headline}: {desc}")
        except Exception:
            pass

        if "injuries" in urls:
            try:
                inj_resp = requests.get(urls["injuries"], timeout=12).json()
                for team_entry in inj_resp.get("injuries", []):
                    team_name = team_entry.get("team", {}).get("displayName", "Unknown")
                    flagged = []
                    for item in team_entry.get("injuries", []):
                        status = item.get("status", "")
                        if status in ("Out", "Questionable", "Doubtful", "Day-To-Day"):
                            athlete = item.get("athlete", {}).get("displayName", "")
                            pos = item.get("athlete", {}).get("position", {}).get("abbreviation", "")
                            detail = item.get("shortComment", "")
                            flagged.append(f"{athlete} ({pos}) - {status}: {detail}")
                    if flagged:
                        intel_lines.append(f"- [{league} INJURY - {team_name}] " + " | ".join(flagged[:5]))
            except Exception:
                pass
    return intel_lines or ["- No ESPN injury or breaking news items retrieved."]


def fetch_youtube_transcripts():
    cutoff = datetime.datetime.now(datetime.timezone.utc) - datetime.timedelta(hours=26)
    yt_lines = []
    ydl_opts = {
        "quiet": True,
        "extract_flat": True,
        "playlistend": 3,
        "ignoreerrors": True,
    }
    for ch in YOUTUBE_CHANNELS:
        try:
            with yt_dlp.YoutubeDL(ydl_opts) as ydl:
                info = ydl.extract_info(ch["url"], download=False)
                entries = (info or {}).get("entries", [])
                for vid in entries:
                    if not vid:
                        continue
                    vid_id = vid.get("id")
                    title = vid.get("title", "")
                    upload_date = vid.get("upload_date")
                    if upload_date:
                        dt = datetime.datetime.strptime(upload_date, "%Y%m%d").replace(tzinfo=datetime.timezone.utc)
                        if dt < cutoff - datetime.timedelta(days=1):
                            continue
                    try:
                        if hasattr(YouTubeTranscriptApi, "get_transcript"):
                            transcript_list = YouTubeTranscriptApi.get_transcript(vid_id)
                            full_text = " ".join(chunk["text"] for chunk in transcript_list)
                        else:
                            fetched = YouTubeTranscriptApi().fetch(vid_id)
                            full_text = " ".join(
                                (chunk.text if hasattr(chunk, "text") else chunk["text"])
                                for chunk in fetched
                            )
                        condensed = re.sub(r"\s+", " ", full_text)[:1500]
                        yt_lines.append(f"- [{ch['name']}] {title} (https://youtu.be/{vid_id})\n  Transcript Extract: {condensed}")
                    except Exception:
                        yt_lines.append(f"- [{ch['name']}] {title} (https://youtu.be/{vid_id}) [No captions available]")
        except Exception as exc:
            yt_lines.append(f"- [{ch['name']}] Channel check skipped: {exc}")
    return yt_lines or ["- No new YouTube uploads found in the last 24 hours."]


def update_rolling_google_doc(today_str, section_body):
    if not INTEL_DOC_ID or (not GCP_SA_JSON and not os.path.exists("credentials.json")):
        print("Missing INTEL_DOC_ID or Google Service Account credentials; printing output locally.")
        print(section_body)
        return

    service = get_docs_service()
    doc = service.documents().get(documentId=INTEL_DOC_ID).execute()
    content = doc.get("body", {}).get("content", [])

    cutoff_date = (datetime.date.fromisoformat(today_str) - datetime.timedelta(days=7)).isoformat()
    doc_end_idx = content[-1].get("endIndex", 1) - 1

    # Locate each 'YYYY-MM-DD Slate Intel' section header paragraph and its exact start/end indices
    sec_starts = []
    for elem in content:
        para = elem.get("paragraph")
        if not para:
            continue
        t = "".join(r.get("textRun", {}).get("content", "") for r in para.get("elements", []))
        m = re.search(r"(\d{4}-\d{2}-\d{2}) Slate Intel", t)
        if m:
            sec_starts.append((m.group(1), elem.get("startIndex")))

    requests_batch = []
    for i, (sec_date, s_idx) in enumerate(sec_starts):
        e_idx = sec_starts[i + 1][1] if (i + 1) < len(sec_starts) else doc_end_idx
        if (sec_date < cutoff_date or sec_date == today_str) and s_idx and e_idx > s_idx:
            requests_batch.append(
                {
                    "deleteContentRange": {
                        "range": {"startIndex": s_idx, "endIndex": e_idx}
                    }
                }
            )

    if requests_batch:
        # Delete from bottom of document to top so earlier character indices never shift
        requests_batch.sort(key=lambda r: r["deleteContentRange"]["range"]["startIndex"], reverse=True)
        service.documents().batchUpdate(
            documentId=INTEL_DOC_ID, body={"requests": requests_batch}
        ).execute()

    doc = service.documents().get(documentId=INTEL_DOC_ID).execute()
    insert_idx = 1
    for elem in doc.get("body", {}).get("content", []):
        para = elem.get("paragraph")
        if para:
            t = "".join(r.get("textRun", {}).get("content", "") for r in para.get("elements", []))
            if "Rolling Daily Slate Entries" in t:
                insert_idx = elem.get("endIndex", 1)
                break

    service.documents().batchUpdate(
        documentId=INTEL_DOC_ID,
        body={
            "requests": [
                {
                    "insertText": {
                        "location": {"index": insert_idx},
                        "text": f"\n{section_body}\n",
                    }
                }
            ]
        },
    ).execute()
    print(f"Successfully updated Rolling 7-Day Intel Doc for {today_str}.")


def main():
    today_str = datetime.datetime.now(datetime.timezone(datetime.timedelta(hours=-5))).strftime("%Y-%m-%d")
    odds_lines, prop_lines = fetch_hardrock_odds_and_props()
    espn_lines = fetch_espn_intel()
    yt_lines = fetch_youtube_transcripts()

    section_body = (
        f"## {today_str} Slate Intel\n\n"
        f"### 1. Hard Rock Bet vs. Sharp Market Odds (Includes 1H & No-Vig +EV%)\n"
        + "\n".join(odds_lines)
        + "\n\n### 2. +EV Player Prop Discrepancies (Hard Rock vs. Sharp Books)\n"
        + "\n".join(prop_lines)
        + "\n\n### 3. ESPN Breaking News & Injury Alerts\n"
        + "\n".join(espn_lines)
        + "\n\n### 4. Curated YouTube Channel Transcripts & Angles\n"
        + "\n".join(yt_lines)
        + "\n"
    )
    update_rolling_google_doc(today_str, section_body)


if __name__ == "__main__":
    main()
