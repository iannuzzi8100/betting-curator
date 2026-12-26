import os
import sys
import json
import re
import datetime
try:
    from zoneinfo import ZoneInfo
except Exception:
    ZoneInfo = None
from http.server import HTTPServer, BaseHTTPRequestHandler
from dotenv import load_dotenv
import gspread
from google.oauth2.service_account import Credentials
from googleapiclient.discovery import build
import quant_signals

load_dotenv()

SPORTS_DAY_ROLLOVER_HOUR_ET = 4  # Keep late-night SNF/MNF/West Coast games on "Today" until 4:00 AM ET


def _get_et_tz():
    if ZoneInfo is not None:
        try:
            return ZoneInfo("America/New_York")
        except Exception:
            pass
    return datetime.timezone(datetime.timedelta(hours=-5))


def _get_sports_day_dates(now_et=None):
    """Return (now_et, today_str, yesterday_str, week_start_str) using a 4:00 AM ET sports-day cutoff."""
    if now_et is None:
        now_et = datetime.datetime.now(_get_et_tz())
    sports_now = now_et - datetime.timedelta(hours=SPORTS_DAY_ROLLOVER_HOUR_ET)
    today_str = sports_now.strftime("%Y-%m-%d")
    yesterday_str = (sports_now - datetime.timedelta(days=1)).strftime("%Y-%m-%d")
    week_start_str = (sports_now - datetime.timedelta(days=6)).strftime("%Y-%m-%d")
    return now_et, today_str, yesterday_str, week_start_str


def _normalize_iso_date(raw):
    """Normalize sheet date strings (YYYY-MM-DD, M/D/YYYY, YYYY/MM/DD, YYYYMMDD) to YYYY-MM-DD."""
    s = str(raw or "").strip()
    if not s:
        return ""
    m = re.match(r"^(\d{4})[-/](\d{1,2})[-/](\d{1,2})\b", s)
    if m:
        return f"{int(m.group(1)):04d}-{int(m.group(2)):02d}-{int(m.group(3)):02d}"
    m = re.match(r"^(\d{1,2})[-/](\d{1,2})[-/](\d{2,4})\b", s)
    if m:
        yr = int(m.group(3))
        if yr < 100:
            yr += 2000
        return f"{yr:04d}-{int(m.group(1)):02d}-{int(m.group(2)):02d}"
    m = re.match(r"^(\d{4})(\d{2})(\d{2})$", s)
    if m:
        return f"{m.group(1)}-{m.group(2)}-{m.group(3)}"
    return s

GCP_SA_KEY = os.environ.get("GCP_SA_KEY") or os.environ.get("GCP_SERVICE_ACCOUNT_JSON") or ""
INTEL_DOC_ID = os.environ.get("INTEL_DOC_ID") or "1vTMvUyr_DABrrzVBU7ah1A8RYn9-sfO1Uu-0Syk2jnU"
SHEET_ID = (
    os.environ.get("SHEET_ID")
    or os.environ.get("MASTER_SHEET_ID")
    or os.environ.get("SPREADSHEET_ID")
    or os.environ.get("TRACKER_SHEET_ID")
    or os.environ.get("GOOGLE_SHEET_ID")
    or "1TClaBQb82kDz1ddgileMesO3IZ3ePrAp-8G-ScxYkP8"
)
SHEET_NAME = "Betting Tracker & Strategy Log - $100 to $1,000 Challenge"


def _parse_num(val):
    if val is None:
        return 0.0
    s = str(val).replace("$", "").replace(",", "").replace("%", "").strip()
    if s.startswith("(") and s.endswith(")"):
        s = "-" + s[1:-1]
    try:
        return float(s)
    except Exception:
        return 0.0


def _normalize_sport(sport):
    s = str(sport or "").strip()
    u = s.upper()
    if u in ("CBB", "NCAAB", "NCAAM", "MEN'S COLLEGE BASKETBALL", "COLLEGE BASKETBALL"):
        return "NCAAM"
    if u in ("LALIGA", "LA LIGA", "LA_LIGA", "SPANISH LA LIGA", "ESP.1"):
        return "LALIGA"
    if u in ("SERIEA", "SERIE A", "SERIE_A", "ITALIAN SERIE A", "ITA.1"):
        return "SERIEA"
    if u in ("BUNDESLIGA", "GERMAN BUNDESLIGA", "GER.1"):
        return "BUNDESLIGA"
    if u in ("LIGUE1", "LIGUE 1", "LIGUE_1", "FRENCH LIGUE 1", "FRA.1"):
        return "LIGUE1"
    if u in ("UEL", "EUROPA LEAGUE", "UEFA EUROPA LEAGUE", "UEFA.EUROPA"):
        return "UEL"
    if u in ("UCL", "CHAMPIONS LEAGUE", "UEFA CHAMPIONS LEAGUE"):
        return "UCL"
    return s


def _parse_curated_title_fields(title):
    sport = "CFB"
    game_time = ""
    raw_t = title.strip()
    is_marquee = bool(re.search(r"\[MARQUEE\]", raw_t, flags=re.I))
    rest = re.sub(r"\s*\[MARQUEE\]\s*", " ", raw_t, flags=re.I).strip()
    m_br = re.match(r"^\[([^\]]+)\]\s*(.*)$", rest)
    if m_br:
        inside = m_br.group(1)
        rest = m_br.group(2).strip()
        parts = [p.strip() for p in re.split(r"[—–•-]", inside) if p.strip()]
        if len(parts) >= 2:
            game_time = parts[0]
            sport = parts[-1].upper()
        elif len(parts) == 1:
            if re.search(r"\b(?:AM|PM|EST|EDT|CST|PST)\b", parts[0], flags=re.I) or re.search(r"\d:\d{2}", parts[0]):
                game_time = parts[0]
            else:
                sport = parts[0].upper()

    # Handle streamlined format: "[1:30 PM EST] • Away @ Home (League) — Bet" OR "1:30 PM EST • Away @ Home (League) — Bet"
    bet_segment = rest
    matchup_hdr = ""
    m_stream = re.match(
        r"^(?:(\d{1,2}:\d{2}\s*[AP]M(?:\s*[A-Z]{2,4})?)\s*)?[•·]\s*([^—]+?)\s*\(([A-Za-z0-9/ ]{2,10})\)\s*[—–]\s*(.+)$",
        rest,
        flags=re.I,
    )
    if m_stream:
        if m_stream.group(1) and not game_time:
            game_time = m_stream.group(1).strip()
        matchup_hdr = m_stream.group(2).strip()
        sport = m_stream.group(3).strip().upper()
        bet_segment = m_stream.group(4).strip()

    odds = -110
    m_odds = re.search(r"\(([+-]\d{3,4})\)", bet_segment) or re.search(r"\s([+-]\d{3,4})(?:\s|$|—|–)", bet_segment)
    if m_odds:
        try:
            odds = int(m_odds.group(1))
        except Exception:
            odds = -110

    stake = 0.0
    m_stake = re.search(r"\$(\d+(?:\.\d{1,2})?)", bet_segment) or re.search(r"\$(\d+(?:\.\d{1,2})?)", rest)
    if m_stake:
        try:
            stake = float(m_stake.group(1))
        except Exception:
            stake = 0.0

    pick = bet_segment
    if m_odds:
        pick = bet_segment[: m_odds.start()].strip()
    elif "—" in bet_segment:
        pick = bet_segment.split("—", 1)[0].strip()
    if matchup_hdr and re.match(r"^(?:over|under)\s+\d+(?:\.\d+)?\b", pick, flags=re.I):
        pick = f"{matchup_hdr} — {pick}"
    if game_time and pick and game_time not in pick:
        pick = f"{pick} ({game_time})"

    return {
        "sport": _normalize_sport(sport),
        "selection": pick,
        "odds": odds,
        "stake": stake,
        "game_time": game_time,
        "is_marquee": is_marquee,
    }


def get_workbook():
    scopes = [
        "https://www.googleapis.com/auth/spreadsheets",
        "https://www.googleapis.com/auth/drive",
        "https://www.googleapis.com/auth/documents.readonly",
    ]
    if GCP_SA_KEY:
        creds = Credentials.from_service_account_info(json.loads(GCP_SA_KEY), scopes=scopes)
    else:
        creds = Credentials.from_service_account_file("credentials.json", scopes=scopes)
    gc = gspread.authorize(creds)
    try:
        sh = gc.open(SHEET_NAME)
    except Exception:
        sh = gc.open_by_key(SHEET_ID)
    return sh, creds


def _read_intel_quant_lines(creds, today_str=None):
    try:
        docs_service = build("docs", "v1", credentials=creds)
        doc = docs_service.documents().get(documentId=INTEL_DOC_ID).execute()
        chunks = []
        for el in doc.get("body", {}).get("content", []):
            for pe in el.get("paragraph", {}).get("elements", []):
                chunks.append(pe.get("textRun", {}).get("content", ""))
        full_txt = "".join(chunks)
        if today_str and f"## {today_str} Slate Intel" in full_txt:
            start_pos = full_txt.index(f"## {today_str} Slate Intel")
            rest = full_txt[start_pos:]
            next_sec = re.search(r"\n## \d{4}-\d{2}-\d{2} Slate Intel", rest[1:])
            full_txt = rest[: next_sec.start() + 1] if next_sec else rest
        return [ln.strip() for ln in full_txt.splitlines() if "QUANT]" in ln or "PROP STEAM]" in ln]
    except Exception:
        return []


def _read_shadow_stats(sh):
    """
    Reads the 'Shadow Grading Log' worksheet (if present) and aggregates deduplicated model accuracy
    across All Shadow Plays, Curated (Placed/Skipped) vs. Watchlist (Near-Miss/Control), Market splits,
    Sport x Market splits, Confidence Tiers, and Closing Line Value (CLV%).
    """
    empty_bucket = lambda: {"total": 0, "wins": 0, "losses": 0, "pushes": 0, "win_pct": 0.0, "flat_units": 0.0, "flat_roi": 0.0}
    default_out = {
        "total": 0,
        "wins": 0,
        "losses": 0,
        "pushes": 0,
        "win_pct": 0.0,
        "flat_units": 0.0,
        "flat_roi": 0.0,
        "avg_clv": None,
        "clv_count": 0,
        "curated": empty_bucket(),
        "placed": empty_bucket(),
        "skipped": empty_bucket(),
        "watchlist": empty_bucket(),
        "by_market": {
            "Moneyline": empty_bucket(),
            "Spread": empty_bucket(),
            "Player Prop": empty_bucket(),
            "Game Total": empty_bucket(),
            "Other": empty_bucket(),
        },
        "by_tier": [
            {"label": "Tier 1 (88-99%)", **empty_bucket()},
            {"label": "Tier 2 (78-87%)", **empty_bucket()},
            {"label": "Tier 3 (68-77%)", **empty_bucket()},
            {"label": "Watch (<68%)", **empty_bucket()},
        ],
        "by_sport": [],
        "by_sport_market": [],
        "recent": [],
    }
    try:
        ws = sh.worksheet("Shadow Grading Log")
        rows = ws.get_all_values()
    except Exception:
        return default_out

    if not rows or len(rows) < 2:
        return default_out

    dedup_rows = quant_signals._dedup_shadow_rows(rows[1:])

    def _acc(bucket, res_l, flat_pl):
        bucket["total"] += 1
        if res_l == "won":
            bucket["wins"] += 1
        elif res_l == "lost":
            bucket["losses"] += 1
        elif res_l == "push":
            bucket["pushes"] += 1
        bucket["flat_units"] = round(bucket["flat_units"] + flat_pl, 2)

    def _finalize(bucket):
        dec = bucket["wins"] + bucket["losses"]
        bucket["win_pct"] = round((bucket["wins"] / dec) * 100.0, 1) if dec > 0 else 0.0
        bucket["flat_roi"] = round((bucket["flat_units"] / dec) * 100.0, 1) if dec > 0 else 0.0

    clv_vals = []
    parsed_rows = []
    for r in dedup_rows:
        dt = str(r[0]).strip()
        sp = _normalize_sport(r[1]) if len(r) > 1 else ""
        mkt = str(r[2]).strip() if len(r) > 2 else "Other"
        sel = str(r[3]).strip() if len(r) > 3 else ""
        odds = str(r[4]).strip() if len(r) > 4 else ""
        conf_raw = str(r[5]).strip() if len(r) > 5 else ""
        conf_pct = int(round(_parse_num(conf_raw))) if conf_raw else None
        pillars = str(r[6]).strip() if len(r) > 6 else ""
        execution = str(r[7]).strip() if len(r) > 7 else "Skipped"
        res = str(r[8]).strip() if len(r) > 8 else ""
        flat_pl = _parse_num(r[9]) if len(r) > 9 else 0.0
        score_note = str(r[10]).strip() if len(r) > 10 else ""
        graded_at = str(r[11]).strip() if len(r) > 11 else ""
        clv_val = quant_signals._parse_shadow_clv(r)

        res_l = res.lower()
        if res_l not in ("won", "lost", "push"):
            continue
        if clv_val is not None:
            clv_vals.append(clv_val)

        _acc(default_out, res_l, flat_pl)
        ex_l = execution.lower()
        if ex_l == "placed":
            _acc(default_out["placed"], res_l, flat_pl)
            _acc(default_out["curated"], res_l, flat_pl)
            ex_norm = "Placed"
        elif ex_l == "watchlist":
            _acc(default_out["watchlist"], res_l, flat_pl)
            ex_norm = "Watchlist"
        else:
            _acc(default_out["skipped"], res_l, flat_pl)
            _acc(default_out["curated"], res_l, flat_pl)
            ex_norm = "Skipped"

        mkt_key = mkt if mkt in ("Moneyline", "Spread", "Player Prop", "Game Total") else "Other"
        _acc(default_out["by_market"][mkt_key], res_l, flat_pl)

        if conf_pct is not None:
            if conf_pct >= 88:
                _acc(default_out["by_tier"][0], res_l, flat_pl)
            elif conf_pct >= 78:
                _acc(default_out["by_tier"][1], res_l, flat_pl)
            elif conf_pct >= 68:
                _acc(default_out["by_tier"][2], res_l, flat_pl)
            else:
                _acc(default_out["by_tier"][3], res_l, flat_pl)

        parsed_rows.append({
            "date": dt,
            "sport": sp,
            "market": mkt,
            "selection": sel,
            "odds": odds,
            "confidence_pct": conf_pct,
            "pillars": pillars,
            "execution": ex_norm,
            "result": res,
            "flat_pl": round(flat_pl, 2),
            "clv": clv_val,
            "score_note": score_note,
            "graded_at": graded_at,
        })

    _finalize(default_out)
    _finalize(default_out["curated"])
    _finalize(default_out["placed"])
    _finalize(default_out["skipped"])
    _finalize(default_out["watchlist"])
    for bk in default_out["by_market"].values():
        _finalize(bk)
    for tb in default_out["by_tier"]:
        _finalize(tb)
    if clv_vals:
        default_out["avg_clv"] = round(sum(clv_vals) / len(clv_vals), 1)
        default_out["clv_count"] = len(clv_vals)

    # Newest first, cap at 40 recent shadow plays for crisp mobile rendering
    parsed_rows.reverse()
    parsed_rows.sort(key=lambda x: x["date"], reverse=True)
    default_out["recent"] = parsed_rows[:40]
    try:
        default_out["pillar_scorecard"] = quant_signals.compute_pillar_scorecard_from_rows(dedup_rows)
    except Exception:
        default_out["pillar_scorecard"] = {"total_graded": 0, "min_total_graded": 25, "min_pillar_n": 8, "is_active": False, "note": "", "pillars": []}
    try:
        sm = quant_signals.compute_sport_market_scorecard_from_rows(dedup_rows)
        default_out["by_sport"] = sm.get("by_sport") or []
        default_out["by_sport_market"] = sm.get("by_sport_market") or []
    except Exception:
        pass
    return default_out


def fetch_dashboard_data():
    now_est, today_str, yesterday_str, week_start_str = _get_sports_day_dates()

    sh, creds = get_workbook()
    tracker_ws = sh.worksheets()[0]
    feed_ws = sh.worksheet("Curator Feed")

    all_rows = tracker_ws.get_all_values()
    header_idx = next((i for i, r in enumerate(all_rows) if "Bet ID" in r and "Result" in r), 15)

    settled_bankroll = _parse_num(all_rows[4][0]) if len(all_rows) > 4 and all_rows[4] else 100.0
    overall_wins = 0
    overall_losses = 0
    overall_pushes = 0
    total_staked_settled = 0.0
    total_net_pl = 0.0

    today_wins = 0
    today_losses = 0
    today_pushes = 0
    today_pl = 0.0
    today_tickets = []

    yest_wins = 0
    yest_losses = 0
    yest_pushes = 0
    yest_pl = 0.0
    yest_tickets = []

    week_wins = 0
    week_losses = 0
    week_pushes = 0
    week_pl = 0.0
    week_tickets = []

    settled_tickets = []
    pending_tickets = []
    pending_total = 0.0
    equity_curve = [{"label": "START", "bankroll": 100.0}]
    clv_values = []

    def _bet_num(bid):
        try:
            return int(str(bid).strip().split("-")[1])
        except Exception:
            return 0

    bet_entries = []
    for idx_row, r in enumerate(all_rows[header_idx + 1 :], start=header_idx + 2):
        if not r or not r[0].strip().startswith("BET-"):
            continue
        bet_id = r[0].strip()
        bet_entries.append({
            "row_index": idx_row,
            "bet_num": _bet_num(bet_id),
            "bet_id": bet_id,
            "b_date": _normalize_iso_date(r[1]) if len(r) > 1 else "",
            "sport": _normalize_sport(r[2]) if len(r) > 2 else "",
            "b_type": r[3].strip() if len(r) > 3 else "",
            "sel": r[5].strip() if len(r) > 5 else "",
            "odds": r[6].strip() if len(r) > 6 else "",
            "stake": _parse_num(r[8]) if len(r) > 8 else 0.0,
            "payout": _parse_num(r[9]) if len(r) > 9 else 0.0,
            "res": r[10].strip() if len(r) > 10 else "",
            "net_pl": _parse_num(r[12]) if len(r) > 12 else 0.0,
            "run_br": _parse_num(r[13]) if (len(r) > 13 and r[13].strip()) else 0.0,
            "notes": r[14].strip() if len(r) > 14 else "",
        })

    # Chronological order (BET-001 -> latest) for Equity Curve & Settled Bankroll regardless of sheet order
    for e in sorted(bet_entries, key=lambda x: x["bet_num"]):
        clv_match = re.search(r"\[CLV:\s*([+-]?\d+(?:\.\d+)?)%", e["notes"])
        clv_val = float(clv_match.group(1)) if clv_match else None
        if clv_val is not None:
            clv_values.append(clv_val)

        res_l = e["res"].lower()
        if res_l == "won":
            overall_wins += 1
            total_staked_settled += e["stake"]
            total_net_pl += e["net_pl"]
            settled_bankroll = e["run_br"] if e["run_br"] > 0 else round(100.0 + total_net_pl, 2)
            equity_curve.append({
                "label": e["bet_id"],
                "bankroll": round(settled_bankroll, 2),
                "date": e["b_date"],
                "sport": e["sport"],
                "selection": e["sel"],
                "result": "Won",
                "net_pl": round(e["net_pl"], 2),
                "stake": round(e["stake"], 2),
            })
        elif res_l == "lost":
            overall_losses += 1
            total_staked_settled += e["stake"]
            total_net_pl += e["net_pl"]
            settled_bankroll = e["run_br"] if e["run_br"] > 0 else round(100.0 + total_net_pl, 2)
            equity_curve.append({
                "label": e["bet_id"],
                "bankroll": round(settled_bankroll, 2),
                "date": e["b_date"],
                "sport": e["sport"],
                "selection": e["sel"],
                "result": "Lost",
                "net_pl": round(e["net_pl"], 2),
                "stake": round(e["stake"], 2),
            })
        elif res_l == "push":
            overall_pushes += 1
            equity_curve.append({
                "label": e["bet_id"],
                "bankroll": round(settled_bankroll, 2),
                "date": e["b_date"],
                "sport": e["sport"],
                "selection": e["sel"],
                "result": "Push",
                "net_pl": 0.0,
                "stake": round(e["stake"], 2),
            })
        elif res_l in ("adjustment", "bonus", "promo"):
            total_net_pl += e["net_pl"]
            settled_bankroll = e["run_br"] if e["run_br"] > 0 else round(100.0 + total_net_pl, 2)

    def _classify_market(b_type, sel):
        bt = str(b_type or "").lower()
        s = str(sel or "").lower()
        if "parlay" in bt:
            return "Parlay"
        if "sgp" in bt:
            return "SGP"
        if re.search(r"^(over|under)\s+\d{2,3}", s) or re.search(r"\b(over|under)\s+\d{2,3}(?:\.\d+)?\s+total", s):
            return "Game Total"
        if re.search(r"\b(assists?|points?|rebounds?|threes?|3-?point(?:ers?|\s+field\s+goals?)?|3-?pt|3pm|field\s+goals?|shots?|sog|yards?|touchdowns?|hits|strikeouts?|saves|pra|pts|reb|ast|goals\s+over)\b", s):
            return "Player Prop"
        if re.search(r"\b(1h|1st\s*half|first\s*half)\b", s):
            return "1st Half"
        if re.search(r"\b(over|under)\s+\d", s) or re.search(r"\b[ou]\s*\d+(\.\d+)?\b", s):
            return "Game Total"
        if re.search(r"\b(ml|moneyline|to\s+win)\b", s):
            return "Moneyline"
        if re.search(r"[+-]\d+(?:\.\d+)?", s):
            return "Spread"
        return "Other"

    # Newest-first order for Pending, Today, Yesterday, This Week, and full Settled history lists
    for e in sorted(bet_entries, key=lambda x: x["bet_num"], reverse=True):
        clv_match = re.search(r"\[CLV:\s*([+-]?\d+(?:\.\d+)?)%", e["notes"])
        clv_val = float(clv_match.group(1)) if clv_match else None
        mkt_type = _classify_market(e["b_type"], e["sel"])
        res_l = e["res"].lower()

        if res_l == "pending":
            pending_total += e["stake"]
            pending_tickets.append({
                "row_index": e["row_index"],
                "bet_id": e["bet_id"],
                "date": e["b_date"],
                "sport": e["sport"],
                "bet_type": e["b_type"],
                "market_type": mkt_type,
                "selections": e["sel"],
                "odds": e["odds"],
                "stake": round(e["stake"], 2),
                "payout": round(e["payout"], 2),
                "clv": clv_val,
            })
        elif res_l in ("won", "lost", "push"):
            t_obj = {
                "bet_id": e["bet_id"],
                "date": e["b_date"],
                "sport": e["sport"],
                "bet_type": e["b_type"],
                "market_type": mkt_type,
                "selections": e["sel"],
                "odds": e["odds"],
                "stake": round(e["stake"], 2),
                "result": e["res"],
                "net_pl": round(e["net_pl"], 2),
                "clv": clv_val,
                "notes": e["notes"][:240] if e["notes"] else "",
            }
            settled_tickets.append(t_obj)

            if week_start_str <= e["b_date"] <= today_str:
                if res_l == "won":
                    week_wins += 1
                elif res_l == "lost":
                    week_losses += 1
                elif res_l == "push":
                    week_pushes += 1
                week_pl += e["net_pl"]
                week_tickets.append(t_obj)

            if e["b_date"] == today_str:
                if res_l == "won":
                    today_wins += 1
                elif res_l == "lost":
                    today_losses += 1
                elif res_l == "push":
                    today_pushes += 1
                today_pl += e["net_pl"]
                today_tickets.append(t_obj)

            if e["b_date"] == yesterday_str:
                if res_l == "won":
                    yest_wins += 1
                elif res_l == "lost":
                    yest_losses += 1
                elif res_l == "push":
                    yest_pushes += 1
                yest_pl += e["net_pl"]
                yest_tickets.append(t_obj)

    overall_total = overall_wins + overall_losses
    overall_win_pct = round((overall_wins / overall_total) * 100.0, 1) if overall_total > 0 else 0.0
    overall_roi = round((total_net_pl / total_staked_settled) * 100.0, 1) if total_staked_settled > 0 else 0.0

    week_total = week_wins + week_losses
    week_win_pct = round((week_wins / week_total) * 100.0, 1) if week_total > 0 else 0.0

    today_total = today_wins + today_losses
    today_win_pct = round((today_wins / today_total) * 100.0, 1) if today_total > 0 else 0.0

    yest_total = yest_wins + yest_losses
    yest_win_pct = round((yest_wins / yest_total) * 100.0, 1) if yest_total > 0 else 0.0

    # Parse latest Curated Bets from Curator Feed (prefer latest row with numbered plays over audit-only rows)
    feed_vals = feed_ws.get_all_values()
    latest_curated_text = ""
    latest_curated_date = today_str
    fallback_text = ""
    fallback_date = today_str
    for r in reversed(feed_vals):
        if len(r) >= 12 and r[11].strip():
            txt = r[11].strip()
            dt = r[0].strip() or today_str
            if not fallback_text:
                fallback_text = txt
                fallback_date = dt
            if re.search(r"^\s*1\.\s+", txt, flags=re.M):
                latest_curated_date = dt
                latest_curated_text = txt
                break
    if not latest_curated_text:
        latest_curated_text = fallback_text
        latest_curated_date = fallback_date

    intel_quant_lines = _read_intel_quant_lines(creds, today_str=latest_curated_date or today_str)

    curated_plays = []
    if latest_curated_text:
        lines = latest_curated_text.splitlines()
        cur_play = None
        for ln in lines:
            s = ln.strip()
            m = re.match(r"^\d+\.\s*(.+)$", s)
            if m:
                if cur_play:
                    curated_plays.append(cur_play)
                clean_title = m.group(1).replace("*", "").strip()
                is_pass_row = (
                    "⛔" in clean_title
                    or "NO GOOD PLAY" in clean_title.upper()
                    or bool(re.search(r"\bPASS\b(?!\s+(?:YDS?|YARDS?|TDS?|ATT|COMP|INT))", clean_title.upper()))
                )
                # Check if confidence % is already on the trailing badge (e.g. "— [87% 💎]"), never matching "(35% Resulting BR)"
                hm = re.search(r"[—-]\s*\[?(\d{2,3})%\s*([^\]]*)\]?$", clean_title)
                init_cp = None
                if hm and not is_pass_row:
                    trailing_ctx = (hm.group(2) or "").upper()
                    if "BR" not in trailing_ctx and "BANKROLL" not in trailing_ctx and "RESULTING" not in trailing_ctx:
                        init_cp = min(99, int(hm.group(1)))
                # Strip trailing "— 87% 💎" or "— [87% 💎]" from headline since badge shows it on the right
                clean_title = re.sub(r"\s*[—-]\s*\[?\d{2,3}%\s*[^\]]*\]?$", "", clean_title).strip()
                # Streamline verbose "[Window X: ... (8:20 PM EST)]" prefix if present
                clean_title = re.sub(
                    r"^\[Window\s*\d+:[^\]]*?([A-Z]{2,5})\s*\((\d{1,2}:\d{2}\s*[AP]M\s*EST)\)\]\s*",
                    r"[\2 • \1] ",
                    clean_title,
                )
                clean_title = re.sub(r"\s*[—-]\s*Capped at Exposure Limit", "", clean_title, flags=re.I)
                parsed_fields = _parse_curated_title_fields(clean_title)
                cur_play = {
                    "title": clean_title,
                    "is_pass": is_pass_row,
                    "edge": "",
                    "game_line": "",
                    "confidence_math": "",
                    "confidence_pct": init_cp,
                    "confidence_tier": "",
                    **parsed_fields,
                }
            elif cur_play and (s.startswith("- ") or s.startswith("• ")):
                raw_bullet = re.sub(r"^[-•]\s*", "", s).replace("*", "").replace("`", "").strip()
                low_b = raw_bullet.lower()
                if low_b.startswith("confidence math:"):
                    cm_body = re.sub(r"^confidence math:\s*", "", raw_bullet, flags=re.I).strip()
                    cur_play["confidence_math"] = cm_body
                    pm = re.search(r"=\s*(\d{2,3})\s*%", cm_body) or re.search(r"(\d{2,3})\s*%", cm_body)
                    if pm and not cur_play.get("is_pass"):
                        cur_play["confidence_pct"] = min(99, int(pm.group(1)))
                elif low_b.startswith("game & line:") or low_b.startswith("game and line:"):
                    gl_body = re.sub(r"^game\s*(?:&|and)\s*line:\s*", "", raw_bullet, flags=re.I).strip()
                    cur_play["game_line"] = gl_body
                elif low_b.startswith("confidence:"):
                    conf_body = re.sub(r"^confidence:\s*", "", raw_bullet, flags=re.I).strip(" []")
                    pm = re.search(r"(\d{2,3})\s*%", conf_body)
                    if pm:
                        cur_play["confidence_pct"] = int(pm.group(1))
                    parts = [p.strip() for p in conf_body.split("|") if p.strip()]
                    if len(parts) >= 3:
                        cur_play["confidence_tier"] = parts[-1]
                    else:
                        cur_play["confidence_tier"] = conf_body
                else:
                    edge_txt = re.sub(r"^Edge:\s*", "", raw_bullet, flags=re.I).strip()
                    cur_play["edge"] = (cur_play["edge"] + " " + edge_txt).strip()
                    if not cur_play["confidence_math"]:
                        cur_play["confidence_math"] = cur_play["edge"]
        if cur_play:
            curated_plays.append(cur_play)

    # Enrich each curated play from today's scraped Intel Doc if game_line or confidence_math isn't populated yet
    for cp_item in curated_plays:
        if cp_item.get("is_pass"):
            cp_item["confidence_pct"] = None
            cp_item["confidence_tier"] = "PASS WINDOW"
            continue
        if cp_item["confidence_pct"] is not None and not cp_item["confidence_tier"]:
            sc = cp_item["confidence_pct"]
            if sc >= 88:
                cp_item["confidence_tier"] = "TIER 1: MAX HAMMER"
            elif sc >= 78:
                cp_item["confidence_tier"] = "TIER 2: STRONG CONVICTION"
            elif sc >= 68:
                cp_item["confidence_tier"] = "TIER 3: SOLID EDGE"
            else:
                cp_item["confidence_tier"] = "TIER 4: PASS"

        has_generic_window = bool(re.match(r"^\[Window\s*\d+:", cp_item["title"], flags=re.I))
        if (not cp_item["game_line"] or has_generic_window) and intel_quant_lines:
            t_clean = re.sub(r"\[[^\]]*\]", "", cp_item["title"])
            words = [
                w
                for w in re.findall(r"[A-Za-z]{3,}", t_clean)
                if w.upper() not in ("EST", "CFB", "NFL", "NBA", "NHL", "EPL", "UCL", "LALIGA", "CBB", "NCAAM", "NCAAB", "OVER", "UNDER", "RESULTING", "STRAIGHT", "WINDOW")
            ]
            for q_ln in intel_quant_lines:
                if any(w.lower() in q_ln.lower() for w in words[:2]):
                    if has_generic_window:
                        tm_exact = re.search(r"\((\d{1,2}:\d{2}\s*[AP]M\s*EST)\)", q_ln, flags=re.I)
                        if tm_exact:
                            exact_t = tm_exact.group(1).strip()
                            cp_item["title"] = re.sub(
                                r"^\[Window\s*\d+:[^\]]*\]", f"[{exact_t}]", cp_item["title"], flags=re.I
                            )
                            cp_item["game_time"] = exact_t
                            if cp_item.get("selection"):
                                cp_item["selection"] = re.sub(
                                    r"\(Window\s*\d+:[^)]*\)", f"({exact_t})", cp_item["selection"], flags=re.I
                                )
                    if not cp_item["game_line"]:
                        parts_q = q_ln.split("->")
                        if len(parts_q) >= 2:
                            match_hdr = re.sub(r"^-\s*\[[^\]]+\]\s*\[[^\]]+\]\s*", "", parts_q[0]).strip()
                            lines_body = parts_q[1].strip()
                            cp_item["game_line"] = f"{match_hdr} | {lines_body}"
                    if not cp_item["confidence_math"]:
                        cm_m = re.search(r"Top Play:\s*([^]]+)\]", q_ln)
                        if cm_m:
                            cp_item["confidence_math"] = cm_m.group(1).strip()
                    break

    latest_curated_text = _adjust_curated_plays_for_bankroll(
        curated_plays,
        latest_curated_text,
        round(settled_bankroll, 2),
        round(pending_total, 2),
        pending_tickets,
        today_tickets,
        equity_curve=equity_curve,
    )

    shadow_stats = _read_shadow_stats(sh)

    odds_api_status = None
    try:
        if os.path.exists(".odds_api_status.json"):
            with open(".odds_api_status.json", "r", encoding="utf-8") as sf:
                odds_api_status = json.load(sf)
        elif os.path.exists("docs/data.json"):
            with open("docs/data.json", "r", encoding="utf-8") as df_prev:
                odds_api_status = (json.load(df_prev) or {}).get("odds_api_status")
    except Exception:
        odds_api_status = None

    return {
        "updated_at": now_est.strftime("%Y-%m-%d %I:%M %p EST"),
        "odds_api_status": odds_api_status,
        "today": today_str,
        "yesterday": yesterday_str,
        "week_start": week_start_str,
        "bankroll": round(settled_bankroll, 2),
        "pending_total": round(pending_total, 2),
        "available_cash": round(max(0.0, settled_bankroll - pending_total), 2),
        "overall": {
            "wins": overall_wins,
            "losses": overall_losses,
            "pushes": overall_pushes,
            "win_pct": overall_win_pct,
            "net_pl": round(total_net_pl, 2),
            "roi": overall_roi,
            "avg_clv": round(sum(clv_values) / len(clv_values), 2) if clv_values else None,
            "clv_count": len(clv_values),
        },
        "week_stats": {
            "start_date": week_start_str,
            "end_date": today_str,
            "wins": week_wins,
            "losses": week_losses,
            "pushes": week_pushes,
            "win_pct": week_win_pct,
            "net_pl": round(week_pl, 2),
            "tickets": week_tickets,
        },
        "today_stats": {
            "date": today_str,
            "wins": today_wins,
            "losses": today_losses,
            "pushes": today_pushes,
            "win_pct": today_win_pct,
            "net_pl": round(today_pl, 2),
            "tickets": today_tickets,
        },
        "yesterday_stats": {
            "date": yesterday_str,
            "wins": yest_wins,
            "losses": yest_losses,
            "pushes": yest_pushes,
            "win_pct": yest_win_pct,
            "net_pl": round(yest_pl, 2),
            "tickets": yest_tickets,
        },
        "settled_tickets": settled_tickets,
        "pending_tickets": pending_tickets,
        "curated_date": latest_curated_date,
        "curated_plays": curated_plays,
        "curated_raw": latest_curated_text,
        "equity_curve": equity_curve,
        "shadow_stats": shadow_stats,
    }


def _norm_match_text(text):
    s = str(text or "")
    s = (
        s.replace("ø", "o").replace("Ø", "o")
        .replace("æ", "ae").replace("Æ", "ae")
        .replace("ß", "ss")
    )
    import unicodedata
    s = unicodedata.normalize("NFKD", s)
    s = "".join(ch for ch in s if not unicodedata.combining(ch))
    return re.sub(r"\s+", " ", re.sub(r"[^a-z0-9\s]", " ", s.lower())).strip()


def _extract_selection_core(text):
    s = str(text or "").strip()
    s = re.sub(r"^\d+\.\s*", "", s).replace("*", "").strip()
    s = re.sub(r"^\[[^\]]+\]\s*", "", s).strip()
    if "—" in s:
        parts = [p.strip() for p in s.split("—") if p.strip()]
        if len(parts) >= 2 and ("@" in parts[0] or "•" in parts[0] or re.search(r"\b(?:AM|PM)\s+EST\b", parts[0], flags=re.I)):
            s = parts[1]
    core = re.split(
        r"(\s+[+-]\d|\s+ml\b|\s+over\b|\s+under\b|\s+to\s+win\b|\s+1h\b|\s+first\s+half\b|\(|—)",
        s,
        flags=re.I,
    )[0]
    return _norm_match_text(core)


def _expand_play_match_candidates(play):
    title = str(play.get("title", "") or "")
    sel = str(play.get("selection", "") or "")
    core = _extract_selection_core(sel or title)
    cands = []
    if core and len(core) >= 2:
        cands.append(core)

    # If core is a 2-4 char abbreviation (e.g. LAR, SJ, OTT, MIN, COL), resolve against matchup "Away @ Home"
    if core and " " not in core and 2 <= len(core) <= 4:
        m_hdr = re.split(r"[—–]", title)[0] if ("—" in title or "–" in title) else ""
        m_hdr = re.sub(r"^\[[^\]]+\]\s*", "", m_hdr)
        m_hdr = re.sub(r"^\d{1,2}:\d{2}\s*[AP]M(?:\s*EST)?\s*[•·]?\s*", "", m_hdr, flags=re.I)
        m_hdr = re.sub(r"\s*\([A-Za-z0-9/ ]{2,10}\)\s*$", "", m_hdr).strip()
        teams = [t.strip() for t in re.split(r"\s+@\s+|\s+vs\.?\s+", m_hdr, flags=re.I) if t.strip()]
        if len(teams) == 2:
            def _abbr_score(abbr, team_name):
                tn = _norm_match_text(team_name)
                words = [w for w in tn.split() if w]
                if not words:
                    return 0
                initials_all = "".join(w[0] for w in words)
                initials_first2 = "".join(w[0] for w in words[:2])
                if abbr == initials_all or abbr == initials_first2:
                    return 100
                if words[0].startswith(abbr):
                    return 85
                if len(words) >= 2 and (words[0][0] + words[1][: len(abbr) - 1]) == abbr:
                    return 75
                # Ordered subsequence starting on first char (e.g. mtl -> montreal, wsh -> washington)
                joined = "".join(words)
                if joined.startswith(abbr[0]):
                    pos = 0
                    for ch in abbr:
                        idx = joined.find(ch, pos)
                        if idx == -1:
                            return 0
                        pos = idx + 1
                    return 60
                return 0

            s0 = _abbr_score(core, teams[0])
            s1 = _abbr_score(core, teams[1])
            matched_team = teams[0] if (s0 > s1 and s0 >= 60) else (teams[1] if (s1 > s0 and s1 >= 60) else "")
            if matched_team:
                tn = _norm_match_text(matched_team)
                words = [w for w in tn.split() if w]
                cands.append(tn)
                if len(words) >= 2 and len(words[-1]) >= 4:
                    cands.append(words[-1])
                if len(words) >= 2 and len(words[0]) >= 4:
                    cands.append(words[0])
    return list(dict.fromkeys(c for c in cands if len(c) >= 2))


def _match_curated_play_to_ticket(play, ticket_list):
    if not play or not ticket_list:
        return None
    p_sport = _normalize_sport(play.get("sport", "")).upper()
    cands = _expand_play_match_candidates(play)
    if not cands:
        return None
    for t in ticket_list:
        t_sport = _normalize_sport(t.get("sport", "")).upper()
        if (
            p_sport
            and t_sport
            and p_sport not in ("MULTI-SPORT", "OTHER")
            and t_sport not in ("MULTI-SPORT", "OTHER")
            and p_sport != t_sport
        ):
            continue
        norm_sel = _norm_match_text(t.get("selections", ""))
        if not norm_sel:
            continue
        for cand in cands:
            if re.search(rf"\b{re.escape(cand)}\b", norm_sel):
                return t
    return None


def _adjust_curated_plays_for_bankroll(
    curated_plays, curated_raw, settled_bankroll, pending_total, pending_tickets, today_tickets, equity_curve=None
):
    """
    Deterministic Fractional Kelly Wager Engine (Server-Side):
    - 1U = 5% of Total Bankroll, dynamic micro-bankroll floor ($0.50 <$25 / $1.00 <$50 / $2.00 >=$50)
    - Calibrated Win Prob (Confidence 70-99 -> 54.5%-62.0%, odds-adjusted)
    - Market Kelly multiplier: 0.50x 2-way ML | 0.35x Spread/Prop/Total | 0.25x NHL & Soccer (EPL/UCL/LALIGA, max 6% DD / 8% Growth)
    - 15% single-bet cap & 50% concurrent overlap exposure cap across exact start->finish intervals
    - Drawdown Brake (< $75 or > 20% off peak -> tightens to 10% single / 35% concurrent)
    - $1,000 Endgame Goal-Lock Brake (never risk more than needed to cross $1,000)
    """
    if not curated_plays or settled_bankroll <= 0:
        return curated_raw

    avail_cash = round(max(0.0, settled_bankroll - pending_total), 2)
    peak_br = max([100.0, settled_bankroll] + [float(pt.get("bankroll", 0) or 0) for pt in (equity_curve or [])])
    is_dd = (settled_bankroll < 75.0) or (peak_br > 0 and ((peak_br - settled_bankroll) / peak_br) > 0.20)
    base_single_pct = 0.10 if is_dd else 0.15
    max_conc_pct = 0.35 if is_dd else 0.50
    unit_val = max(0.01, settled_bankroll * 0.05)
    max_conc_amt = settled_bankroll * max_conc_pct
    min_st, st_step = (0.50, 0.25) if settled_bankroll < 25.0 else ((1.00, 0.50) if settled_bankroll < 50.0 else (2.00, 0.50))

    def _dur_min(sp, sel_txt=""):
        u = _normalize_sport(sp).upper()
        mins = 165
        if u in ("EPL", "UCL", "UEL", "LALIGA", "SERIEA", "BUNDESLIGA", "LIGUE1", "SOCCER", "PREMIER LEAGUE"):
            mins = 120
        elif u == "NCAAM":
            mins = 130
        elif u == "NBA":
            mins = 150
        elif u == "NHL":
            mins = 160
        elif u == "MLB":
            mins = 175
        elif u == "NFL":
            mins = 200
        elif u in ("CFB", "NCAAF"):
            mins = 215
        if re.search(r"\b(?:1h|1st\s*half|first\s*half)\b", str(sel_txt or ""), flags=re.I):
            mins = round(mins * 0.48)
        return mins

    def _time_min(txt):
        m = re.search(r"(\d{1,2}):(\d{2})\s*(AM|PM)", str(txt or ""), flags=re.I)
        if not m:
            return 24 * 60
        hr, mn, ap = int(m.group(1)), int(m.group(2)), m.group(3).upper()
        if ap == "PM" and hr != 12:
            hr += 12
        if ap == "AM" and hr == 12:
            hr = 0
        return hr * 60 + mn

    def _peak_overlap(intervals, s_m, e_m):
        pts = [s_m]
        for iv in intervals:
            if iv["start"] < e_m and iv["end"] > s_m and s_m <= iv["start"] < e_m:
                pts.append(iv["start"])
        best = 0.0
        for t in pts:
            tot = sum(iv["stake"] for iv in intervals if iv["start"] <= t < iv["end"])
            if tot > best:
                best = tot
        return best

    allocated_intervals = []
    for t in (pending_tickets or []):
        st_v = float(t.get("stake") or 0.0)
        if st_v <= 0:
            continue
        ps_m = _time_min(t.get("selections", ""))
        pe_m = ps_m + _dur_min(t.get("sport", ""), t.get("selections", ""))
        allocated_intervals.append({"start": ps_m, "end": pe_m, "stake": st_v})

    remaining_items = []
    for p in curated_plays:
        title = str(p.get("title", ""))
        is_pass = ("⛔" in title) or bool(re.search(r"\bPASS\b", title))
        if is_pass:
            p["status"] = "pass"
            continue

        match_pend = _match_curated_play_to_ticket(p, pending_tickets)
        match_settled = _match_curated_play_to_ticket(p, today_tickets) if not match_pend else None

        if match_pend:
            p["status"] = "pending"
            p["pending_bet_id"] = match_pend.get("bet_id")
            p["stake"] = round(float(match_pend.get("stake") or p.get("stake") or 0.0), 2)
            p["units"] = round(p["stake"] / unit_val, 1)
            continue

        if match_settled:
            p["status"] = "settled"
            p["settled_bet_id"] = match_settled.get("bet_id")
            p["settled_result"] = match_settled.get("result")
            p["settled_pl"] = round(float(match_settled.get("net_pl") or 0.0), 2)
            continue

        p["status"] = "remaining"
        odds_i = int(p.get("odds") or -110)
        b_mult = (odds_i / 100.0) if odds_i > 0 else (100.0 / abs(odds_i))
        cp = float(p.get("confidence_pct") if p.get("confidence_pct") is not None else 74)
        p_win = 0.55 + (max(0.0, min(99.0, cp) - 70.0) / 29.0) * 0.08
        full_k = max(0.0, (p_win * b_mult - (1.0 - p_win)) / b_mult) if b_mult > 0 else 0.0
        sp_u = _normalize_sport(p.get("sport", "")).upper()
        sel_txt = str(p.get("selection") or title)
        is_ml = bool(re.search(r"\b(ml|moneyline|to\s+win)\b", sel_txt, flags=re.I)) and not bool(
            re.search(r"\b(over|under)\s+\d", sel_txt, flags=re.I)
        )
        is_high_var = sp_u in ("NHL", "EPL", "UCL", "UEL", "LALIGA", "SERIEA", "BUNDESLIGA", "LIGUE1")
        k_mult = 0.30 if is_high_var else (0.50 if is_ml else 0.35)
        eff_single_pct = min(base_single_pct, 0.06 if is_dd else 0.08) if is_high_var else base_single_pct
        max_single_amt = settled_bankroll * eff_single_pct
        kelly_f = full_k * k_mult
        raw_st = min(max_single_amt, settled_bankroll * kelly_f)
        if settled_bankroll < 1000.0 and b_mult > 0:
            raw_st = min(raw_st, (1000.0 - settled_bankroll) / b_mult)
        s_m = _time_min(p.get("game_time") or title)
        e_m = s_m + _dur_min(p.get("sport", ""), sel_txt)
        remaining_items.append({"p": p, "kelly_f": kelly_f, "raw_st": raw_st, "max_s": max_single_amt, "s": s_m, "e": e_m})

    # Priority-ordered concurrent overlap allocation (highest Half-Kelly edge reserves room first)
    for item in sorted(remaining_items, key=lambda x: (-x["kelly_f"], x["s"])):
        p = item["p"]
        old_stake = round(float(p.get("stake") or 0.0), 2)
        pk = _peak_overlap(allocated_intervals, item["s"], item["e"])
        room = max(0.0, max_conc_amt - pk)
        st = min(item["raw_st"], item["max_s"], room)
        cand_st = round(round(st / st_step) * st_step, 2) if st > 0 else 0.0
        new_stake = cand_st if cand_st >= min_st else 0.0
        p["stake"] = new_stake
        p["units"] = round(new_stake / unit_val, 1) if new_stake > 0 else 0.0
        p["wager_pct"] = round((new_stake / settled_bankroll) * 100.0, 1) if settled_bankroll > 0 else 0.0
        if old_stake > 0 and abs(new_stake - old_stake) >= 0.01:
            p["original_stake"] = old_stake
            p["stake_adjusted"] = True
        else:
            p["stake_adjusted"] = False
        if new_stake > 0:
            allocated_intervals.append({"start": item["s"], "end": item["e"], "stake": new_stake})
            title = str(p.get("title", ""))
            m_stakes = list(re.finditer(r"\$(\d+(?:\.\d{1,2})?)", title))
            if m_stakes:
                last_m = m_stakes[-1]
                p["title"] = title[: last_m.start()] + f"${new_stake:.2f}" + title[last_m.end() :]

    if curated_raw:
        updated_raw = re.sub(
            r"Bankroll:\s*\$\d+(?:\.\d{1,2})?\s*\|\s*Pending:\s*\$\d+(?:\.\d{1,2})?\s*\|\s*Available:\s*\$\d+(?:\.\d{1,2})?",
            f"Bankroll: ${settled_bankroll:.2f} | Pending: ${pending_total:.2f} | Available: ${avail_cash:.2f}",
            curated_raw,
        )
        raw_lines = updated_raw.splitlines()
        play_idx = 0
        for idx, ln in enumerate(raw_lines):
            if re.match(r"^\s*\d+\.\s+", ln) and play_idx < len(curated_plays):
                pl = curated_plays[play_idx]
                play_idx += 1
                if pl.get("status") == "remaining" and float(pl.get("stake") or 0) > 0:
                    m_st = list(re.finditer(r"\$(\d+(?:\.\d{1,2})?)", ln))
                    if m_st:
                        lm = m_st[-1]
                        raw_lines[idx] = ln[: lm.start()] + f"${float(pl['stake']):.2f}" + ln[lm.end() :]
        curated_raw = "\n".join(raw_lines)

    return curated_raw


HTML_TEMPLATE = r"""<!DOCTYPE html>
<html lang="en">
<head>
  <meta charset="UTF-8" />
  <meta name="viewport" content="width=device-width, initial-scale=1.0, maximum-scale=1.0" />
  <meta name="apple-mobile-web-app-capable" content="yes" />
  <meta name="apple-mobile-web-app-status-bar-style" content="black-translucent" />
  <meta name="apple-mobile-web-app-title" content="Lefty's Ledger" />
  <title>Lefty's Ledger</title>
  <script src="https://cdn.jsdelivr.net/npm/chart.js@4.4.1/dist/chart.umd.min.js"></script>
  <style>
    :root {
      --bg: #0b1120;
      --card: #111827;
      --card-border: #1f2937;
      --text: #f8fafc;
      --muted: #94a3b8;
      --green: #10b981;
      --red: #ef4444;
      --amber: #f59e0b;
      --blue: #3b82f6;
      --accent: #6366f1;
    }
    * { box-sizing: border-box; margin: 0; padding: 0; }
    body {
      font-family: -apple-system, BlinkMacSystemFont, "Segoe UI", Roboto, Inter, sans-serif;
      background: var(--bg);
      color: var(--text);
      padding: 18px 14px 60px;
      line-height: 1.45;
    }
    .container { max-width: 960px; margin: 0 auto; }
    header {
      display: flex;
      justify-content: space-between;
      align-items: center;
      margin-bottom: 20px;
      flex-wrap: wrap;
      gap: 10px;
    }
    .title-group h1 { font-size: 1.45rem; font-weight: 800; letter-spacing: -0.02em; display: flex; align-items: center; gap: 8px; flex-wrap: wrap; }
    .title-group p { color: var(--muted); font-size: 0.85rem; margin-top: 2px; }
    .header-actions { display: flex; gap: 8px; flex-wrap: wrap; align-items: center; }
    .refresh-btn {
      background: linear-gradient(135deg, var(--blue), var(--accent));
      color: #fff;
      border: none;
      border-radius: 10px;
      padding: 9px 14px;
      font-weight: 600;
      font-size: 0.84rem;
      cursor: pointer;
      transition: opacity 0.2s;
    }
    .refresh-btn:hover { opacity: 0.9; }
    .settle-btn {
      background: linear-gradient(135deg, #10b981, #059669);
      color: #fff;
      border: none;
      border-radius: 10px;
      padding: 9px 14px;
      font-weight: 700;
      font-size: 0.84rem;
      cursor: pointer;
      transition: opacity 0.2s, transform 0.12s;
      box-shadow: 0 4px 14px rgba(16, 185, 129, 0.25);
    }
    .settle-btn:hover { opacity: 0.92; }
    .settle-btn:active { transform: scale(0.98); }
    .settle-btn:disabled { opacity: 0.6; cursor: not-allowed; }
    .btn-secondary {
      background: rgba(255,255,255,0.06);
      color: var(--text);
      border: 1px solid var(--card-border);
      border-radius: 10px;
      padding: 8px 13px;
      font-weight: 600;
      font-size: 0.83rem;
      cursor: pointer;
    }
    .btn-secondary:hover { background: rgba(255,255,255,0.11); }
    .btn-green {
      background: rgba(16,185,129,0.18);
      color: var(--green);
      border: 1px solid rgba(16,185,129,0.35);
      border-radius: 8px;
      padding: 6px 11px;
      font-weight: 700;
      font-size: 0.78rem;
      cursor: pointer;
    }
    .btn-green:hover { background: rgba(16,185,129,0.28); }
    .btn-mini {
      background: rgba(255,255,255,0.05);
      color: var(--muted);
      border: 1px solid var(--card-border);
      border-radius: 7px;
      padding: 4px 9px;
      font-weight: 600;
      font-size: 0.74rem;
      cursor: pointer;
    }
    .btn-mini:hover { color: var(--text); background: rgba(255,255,255,0.1); }
    .btn-mini-danger { color: #fca5a5; border-color: rgba(239,68,68,0.35); }
    .btn-mini-danger:hover { background: rgba(239,68,68,0.18); color: #fecaca; }
    .grid-3 {
      display: grid;
      grid-template-columns: repeat(auto-fit, minmax(200px, 1fr));
      gap: 14px;
      margin-bottom: 18px;
    }
    .card {
      background: var(--card);
      border: 1px solid var(--card-border);
      border-radius: 16px;
      padding: 18px;
      box-shadow: 0 8px 24px rgba(0,0,0,0.28);
    }
    .card-label {
      font-size: 0.72rem;
      text-transform: uppercase;
      letter-spacing: 0.08em;
      color: var(--muted);
      font-weight: 700;
      margin-bottom: 8px;
    }
    .big-num { font-size: 2rem; font-weight: 800; letter-spacing: -0.03em; }
    .sub-row { font-size: 0.85rem; color: var(--muted); margin-top: 6px; display: flex; gap: 12px; flex-wrap: wrap; }
    .pos { color: var(--green); font-weight: 700; }
    .neg { color: var(--red); font-weight: 700; }
    .warn { color: var(--amber); font-weight: 700; }
    .section-title {
      font-size: 1rem;
      font-weight: 700;
      margin-bottom: 12px;
      display: flex;
      align-items: center;
      justify-content: space-between;
      gap: 8px;
      flex-wrap: wrap;
    }
    .section-right { display: flex; align-items: center; gap: 8px; flex-wrap: wrap; }
    .pill {
      display: inline-block;
      padding: 2px 9px;
      border-radius: 999px;
      font-size: 0.72rem;
      font-weight: 700;
    }
    .pill-green { background: rgba(16,185,129,0.16); color: var(--green); }
    .pill-red { background: rgba(239,68,68,0.16); color: var(--red); }
    .pill-amber { background: rgba(245,158,11,0.18); color: var(--amber); }
    .pill-blue { background: rgba(59,130,246,0.18); color: #60a5fa; }
    .bet-list { display: flex; flex-direction: column; gap: 10px; }
    .bet-item {
      background: rgba(255,255,255,0.025);
      border: 1px solid var(--card-border);
      border-radius: 12px;
      padding: 13px 14px;
      transition: background 0.25s ease, border-color 0.25s ease;
    }
    .bet-item.trend-win {
      background: linear-gradient(135deg, rgba(16, 185, 129, 0.18), rgba(16, 185, 129, 0.06));
      border-color: rgba(16, 185, 129, 0.50);
      box-shadow: inset 3px 0 0 #10b981;
    }
    .bet-item.trend-loss {
      background: linear-gradient(135deg, rgba(239, 68, 68, 0.18), rgba(239, 68, 68, 0.06));
      border-color: rgba(239, 68, 68, 0.50);
      box-shadow: inset 3px 0 0 #ef4444;
    }
    .bet-item.trend-push {
      background: linear-gradient(135deg, rgba(245, 158, 11, 0.14), rgba(245, 158, 11, 0.05));
      border-color: rgba(245, 158, 11, 0.42);
      box-shadow: inset 3px 0 0 #f59e0b;
    }
    .bet-item.curated-placed {
      background: linear-gradient(135deg, rgba(16, 185, 129, 0.16), rgba(15, 23, 42, 0.62));
      border-color: rgba(16, 185, 129, 0.45);
      box-shadow: inset 3px 0 0 #10b981;
      opacity: 0.72;
    }
    .bet-item.curated-placed:hover {
      opacity: 0.95;
    }
    .bet-item.curated-settled {
      background: rgba(15, 23, 42, 0.55);
      border-color: rgba(148, 163, 184, 0.28);
      box-shadow: inset 3px 0 0 #64748b;
      opacity: 0.60;
    }
    .bet-item.curated-settled:hover {
      opacity: 0.88;
    }
    .bet-item.bet-minimized {
      padding: 9px 12px;
      cursor: pointer;
    }
    .bet-min-row {
      display: flex;
      justify-content: space-between;
      align-items: center;
      gap: 10px;
    }
    .bet-min-left {
      min-width: 0;
      flex: 1;
      display: flex;
      flex-direction: column;
      gap: 2px;
    }
    .bet-min-title {
      font-weight: 700;
      font-size: 0.87rem;
      white-space: nowrap;
      overflow: hidden;
      text-overflow: ellipsis;
    }
    .bet-min-sub {
      font-size: 0.74rem;
      color: var(--muted);
    }
    .bet-min-right {
      display: flex;
      align-items: center;
      gap: 6px;
      flex-shrink: 0;
    }
    .bet-min-caret {
      color: var(--muted);
      font-size: 0.78rem;
      font-weight: 700;
    }
    .bet-top {
      display: flex;
      justify-content: space-between;
      align-items: flex-start;
      gap: 10px;
      flex-wrap: wrap;
    }
    .bet-title { font-weight: 700; font-size: 0.96rem; }
    .bet-meta { font-size: 0.82rem; color: var(--muted); margin-top: 4px; }
    .bet-actions { display: flex; gap: 7px; margin-top: 10px; flex-wrap: wrap; align-items: center; }
    .chart-wrap { height: 255px; position: relative; margin-top: 10px; }
    .chart-header-row {
      display: flex;
      justify-content: space-between;
      align-items: center;
      gap: 10px;
      flex-wrap: wrap;
      margin-bottom: 10px;
    }
    .chart-title-block { display: flex; flex-direction: column; gap: 2px; }
    .chart-title-main { font-size: 0.95rem; font-weight: 700; color: var(--text); letter-spacing: 0.01em; }
    .chart-title-sub { font-size: 0.74rem; color: var(--muted); }
    .chart-range-tabs {
      display: inline-flex;
      gap: 4px;
      background: rgba(15, 23, 42, 0.75);
      border: 1px solid rgba(148, 163, 184, 0.16);
      border-radius: 10px;
      padding: 3px;
    }
    .chart-range-btn {
      border: none;
      background: transparent;
      color: var(--muted);
      font-size: 0.74rem;
      font-weight: 700;
      padding: 5px 10px;
      border-radius: 7px;
      cursor: pointer;
      transition: background 0.15s, color 0.15s;
    }
    .chart-range-btn:hover { color: var(--text); }
    .chart-range-btn.active {
      background: rgba(59, 130, 246, 0.22);
      color: #93c5fd;
      box-shadow: inset 0 0 0 1px rgba(59, 130, 246, 0.45);
    }
    .chart-range-btn.milestone-toggle {
      margin-left: 2px;
      border-left: 1px solid rgba(148, 163, 184, 0.2);
      border-radius: 7px;
    }
    .chart-range-btn.milestone-toggle.active {
      background: rgba(251, 191, 36, 0.16);
      color: #fde68a;
      box-shadow: inset 0 0 0 1px rgba(251, 191, 36, 0.42);
    }
    .chart-milestones-legend {
      display: flex;
      flex-wrap: wrap;
      gap: 6px;
      margin: 8px 0 2px 0;
    }
    .milestone-chip {
      font-size: 0.69rem;
      color: #cbd5e1;
      background: rgba(30, 27, 18, 0.65);
      border: 1px solid rgba(251, 191, 36, 0.28);
      border-radius: 6px;
      padding: 3px 7px;
      line-height: 1.3;
    }
    .milestone-chip strong {
      color: #fde68a;
      margin-right: 4px;
    }
    .chart-kpi-strip {
      display: grid;
      grid-template-columns: repeat(4, minmax(0, 1fr));
      gap: 8px;
      margin-bottom: 6px;
    }
    .chart-kpi {
      background: rgba(15, 23, 42, 0.55);
      border: 1px solid rgba(148, 163, 184, 0.12);
      border-radius: 10px;
      padding: 8px 10px;
      min-width: 0;
    }
    .chart-kpi-label {
      font-size: 0.68rem;
      text-transform: uppercase;
      letter-spacing: 0.05em;
      color: var(--muted);
      margin-bottom: 3px;
    }
    .chart-kpi-val {
      font-size: 0.88rem;
      font-weight: 700;
      color: var(--text);
      white-space: nowrap;
      overflow: hidden;
      text-overflow: ellipsis;
    }
    @media (max-width: 560px) {
      .chart-kpi-strip { grid-template-columns: repeat(2, minmax(0, 1fr)); }
      .chart-wrap { height: 235px; }
    }
    .chart-footer-cta {
      width: 100%;
      margin-top: 12px;
      padding: 10px 12px;
      border-radius: 10px;
      border: 1px solid rgba(59, 130, 246, 0.28);
      background: rgba(59, 130, 246, 0.08);
      color: #93c5fd;
      font-size: 0.82rem;
      font-weight: 700;
      display: flex;
      justify-content: space-between;
      align-items: center;
      cursor: pointer;
      transition: background 0.15s, border-color 0.15s;
    }
    .chart-footer-cta:hover {
      background: rgba(59, 130, 246, 0.15);
      border-color: rgba(59, 130, 246, 0.45);
    }
    .prop-track {
      margin-top: 9px;
      padding: 8px 10px;
      border-radius: 9px;
      background: rgba(15, 23, 42, 0.65);
      border: 1px solid rgba(148, 163, 184, 0.16);
    }
    .prop-track-head {
      display: flex;
      justify-content: space-between;
      align-items: center;
      gap: 8px;
      flex-wrap: wrap;
      font-size: 0.77rem;
      color: #e2e8f0;
      margin-bottom: 6px;
    }
    .prop-bar-bg {
      width: 100%;
      height: 7px;
      border-radius: 999px;
      background: rgba(148, 163, 184, 0.16);
      overflow: hidden;
    }
    .prop-bar-fill {
      height: 100%;
      border-radius: 999px;
      transition: width 0.35s ease;
    }
    .analytics-grid {
      display: grid;
      grid-template-columns: repeat(2, minmax(0, 1fr));
      gap: 8px;
      margin-bottom: 14px;
    }
    .analytics-card {
      background: rgba(15, 23, 42, 0.6);
      border: 1px solid rgba(148, 163, 184, 0.14);
      border-radius: 10px;
      padding: 10px 12px;
    }
    .analytics-card-lbl {
      font-size: 0.69rem;
      text-transform: uppercase;
      letter-spacing: 0.05em;
      color: var(--muted);
      margin-bottom: 3px;
    }
    .analytics-card-val {
      font-size: 1.02rem;
      font-weight: 800;
      color: var(--text);
    }
    .analytics-card-sub {
      font-size: 0.74rem;
      color: var(--muted);
      margin-top: 2px;
    }
    .analytics-sec-title {
      font-size: 0.76rem;
      font-weight: 700;
      text-transform: uppercase;
      letter-spacing: 0.06em;
      color: var(--muted);
      margin: 14px 0 8px 0;
    }
    .breakdown-list { display: flex; flex-direction: column; gap: 8px; }
    .breakdown-row {
      background: rgba(15, 23, 42, 0.52);
      border: 1px solid rgba(148, 163, 184, 0.12);
      border-radius: 10px;
      padding: 9px 11px;
    }
    .breakdown-top {
      display: flex;
      justify-content: space-between;
      align-items: center;
      gap: 8px;
      margin-bottom: 4px;
    }
    .breakdown-name { font-weight: 700; font-size: 0.88rem; color: var(--text); }
    .breakdown-pl { font-weight: 800; font-size: 0.88rem; }
    .breakdown-sub {
      display: flex;
      justify-content: space-between;
      align-items: center;
      font-size: 0.74rem;
      color: var(--muted);
      margin-bottom: 6px;
    }
    .breakdown-bar-bg {
      width: 100%;
      height: 5px;
      border-radius: 999px;
      background: rgba(148, 163, 184, 0.14);
      overflow: hidden;
    }
    .breakdown-bar-fill {
      height: 100%;
      border-radius: 999px;
    }
    .stack { display: flex; flex-direction: column; gap: 16px; }
    .empty-msg { color: var(--muted); font-size: 0.9rem; padding: 8px 0; }

    /* Modal & Form styles */
    .modal-backdrop {
      position: fixed;
      inset: 0;
      background: rgba(2, 6, 23, 0.78);
      backdrop-filter: blur(4px);
      display: none;
      align-items: center;
      justify-content: center;
      padding: 16px;
      z-index: 1000;
    }
    .modal-backdrop.open { display: flex; }
    .modal {
      width: 100%;
      max-width: 460px;
      background: #111827;
      border: 1px solid #334155;
      border-radius: 16px;
      padding: 18px;
      box-shadow: 0 24px 60px rgba(0,0,0,0.55);
      max-height: 92vh;
      overflow-y: auto;
    }
    .modal-header {
      display: flex;
      justify-content: space-between;
      align-items: center;
      margin-bottom: 14px;
    }
    .modal-header h3 { font-size: 1.05rem; font-weight: 800; }
    .close-btn {
      background: transparent;
      border: none;
      color: var(--muted);
      font-size: 1.3rem;
      cursor: pointer;
      padding: 2px 6px;
    }
    .tabs { display: flex; gap: 6px; margin-bottom: 14px; }
    .tab-btn {
      flex: 1;
      padding: 8px 10px;
      border-radius: 9px;
      border: 1px solid var(--card-border);
      background: rgba(255,255,255,0.03);
      color: var(--muted);
      font-weight: 700;
      font-size: 0.82rem;
      cursor: pointer;
    }
    .tab-btn.active {
      background: rgba(59,130,246,0.2);
      border-color: rgba(59,130,246,0.5);
      color: #93c5fd;
    }
    .form-grid { display: flex; flex-direction: column; gap: 11px; }
    .form-row-2 { display: grid; grid-template-columns: 1fr 1fr; gap: 10px; }
    .field label { display: block; font-size: 0.75rem; font-weight: 700; color: var(--muted); margin-bottom: 4px; text-transform: uppercase; letter-spacing: 0.04em; }
    .field input, .field select, .field textarea {
      width: 100%;
      background: #0b1120;
      color: var(--text);
      border: 1px solid #334155;
      border-radius: 9px;
      padding: 9px 11px;
      font-size: 0.92rem;
      font-family: inherit;
    }
    .field input:focus, .field select:focus { outline: none; border-color: var(--blue); }
    .payout-preview {
      background: rgba(16,185,129,0.08);
      border: 1px solid rgba(16,185,129,0.25);
      border-radius: 10px;
      padding: 9px 12px;
      font-size: 0.84rem;
      display: flex;
      justify-content: space-between;
      align-items: center;
    }
    .kelly-calc-box {
      background: rgba(59,130,246,0.08);
      border: 1px solid rgba(59,130,246,0.24);
      border-radius: 10px;
      padding: 9px 12px;
      font-size: 0.80rem;
      display: flex;
      flex-direction: column;
      gap: 7px;
    }
    .kelly-calc-row {
      display: flex;
      justify-content: space-between;
      align-items: center;
      gap: 8px;
      flex-wrap: wrap;
    }
    .kelly-conf-sel {
      background: rgba(15,23,42,0.85);
      color: var(--text);
      border: 1px solid rgba(148,163,184,0.25);
      border-radius: 8px;
      padding: 4px 8px;
      font-size: 0.78rem;
      font-weight: 700;
      font-family: inherit;
    }
    .kelly-apply-btn {
      background: rgba(59,130,246,0.2);
      color: #93c5fd;
      border: 1px solid rgba(59,130,246,0.45);
      border-radius: 8px;
      padding: 4px 10px;
      font-size: 0.76rem;
      font-weight: 700;
      cursor: pointer;
    }
    .kelly-apply-btn:hover { background: rgba(59,130,246,0.32); }
    .odds-cap-warn {
      display: none;
      background: rgba(244,63,94,0.10);
      border: 1px solid rgba(244,63,94,0.32);
      color: #fda4af;
      border-radius: 10px;
      padding: 8px 11px;
      font-size: 0.78rem;
      font-weight: 600;
      line-height: 1.35;
    }
    .cal-status-card {
      background: rgba(15,23,42,0.68);
      border: 1px solid rgba(148,163,184,0.16);
      border-radius: 12px;
      padding: 11px 13px;
      margin-bottom: 10px;
    }
    .cal-prog-bar {
      width: 100%;
      height: 6px;
      background: rgba(255,255,255,0.08);
      border-radius: 999px;
      overflow: hidden;
      margin-top: 7px;
    }
    .cal-prog-fill {
      height: 100%;
      border-radius: 999px;
      transition: width 0.25s ease;
    }
    .weight-badge {
      display: inline-flex;
      align-items: center;
      padding: 2px 7px;
      border-radius: 999px;
      font-size: 0.70rem;
      font-weight: 700;
      letter-spacing: 0.02em;
    }
    .milestone-card {
      background: linear-gradient(135deg, rgba(16,185,129,0.09), rgba(59,130,246,0.07));
      border: 1px solid rgba(16,185,129,0.22);
      border-radius: 12px;
      padding: 12px 13px;
      margin-bottom: 12px;
    }
    .milestone-steps {
      display: flex;
      gap: 6px;
      flex-wrap: wrap;
      margin-top: 9px;
    }
    .milestone-chip {
      font-size: 0.71rem;
      font-weight: 700;
      padding: 3px 8px;
      border-radius: 999px;
      border: 1px solid rgba(148,163,184,0.2);
      color: var(--muted);
      background: rgba(15,23,42,0.6);
    }
    .milestone-chip.done {
      border-color: rgba(16,185,129,0.4);
      color: #34d399;
      background: rgba(16,185,129,0.14);
    }
    .milestone-chip.next {
      border-color: rgba(59,130,246,0.55);
      color: #93c5fd;
      background: rgba(59,130,246,0.18);
    }
    .velocity-bar {
      display: flex;
      flex-direction: column;
      gap: 6px;
      margin: 0 0 10px 0;
      padding: 9px 11px;
      border-radius: 11px;
      background: rgba(15,23,42,0.58);
      border: 1px solid rgba(59,130,246,0.22);
      font-size: 0.76rem;
    }
    .velocity-waves {
      display: flex;
      align-items: center;
      gap: 6px;
      flex-wrap: wrap;
    }
    .velocity-wave {
      display: inline-flex;
      align-items: center;
      gap: 5px;
      padding: 3px 8px;
      border-radius: 8px;
      background: rgba(59,130,246,0.12);
      border: 1px solid rgba(59,130,246,0.28);
      color: #e2e8f0;
      font-weight: 600;
      font-size: 0.73rem;
    }
    .modal-footer { display: flex; gap: 8px; justify-content: flex-end; margin-top: 14px; }
    .btn-primary {
      background: linear-gradient(135deg, var(--green), #059669);
      color: #fff;
      border: none;
      border-radius: 10px;
      padding: 10px 16px;
      font-weight: 700;
      font-size: 0.88rem;
      cursor: pointer;
    }
    .btn-primary:disabled { opacity: 0.55; cursor: not-allowed; }
    .btn-danger {
      background: rgba(239,68,68,0.2);
      color: #fca5a5;
      border: 1px solid rgba(239,68,68,0.45);
      border-radius: 10px;
      padding: 10px 14px;
      font-weight: 700;
      font-size: 0.86rem;
      cursor: pointer;
    }
    .line-adjust-row {
      display: grid;
      grid-template-columns: auto 1fr auto auto;
      gap: 6px;
      align-items: center;
    }
    .step-btn {
      background: rgba(59, 130, 246, 0.14);
      border: 1px solid rgba(59, 130, 246, 0.4);
      color: #93c5fd;
      border-radius: 10px;
      padding: 9px 11px;
      font-weight: 800;
      font-size: 0.85rem;
      cursor: pointer;
      white-space: nowrap;
      touch-action: manipulation;
    }
    .step-btn:active { transform: scale(0.96); }
    .step-btn.active {
      background: rgba(16, 185, 129, 0.22);
      border-color: rgba(16, 185, 129, 0.55);
      color: #34d399;
    }
    .curated-meta {
      display: flex;
      align-items: center;
      gap: 7px;
      flex-wrap: wrap;
    }
    .curated-time {
      font-size: 0.78rem;
      font-weight: 700;
      color: #93c5fd;
      letter-spacing: 0.01em;
    }
    .curated-sport {
      display: inline-block;
      background: rgba(148, 163, 184, 0.16);
      color: #cbd5e1;
      border: 1px solid rgba(148, 163, 184, 0.25);
      border-radius: 6px;
      padding: 1px 7px;
      font-size: 0.69rem;
      font-weight: 800;
      letter-spacing: 0.05em;
    }
    .curated-matchup {
      font-size: 0.84rem;
      color: var(--muted);
      margin-top: 4px;
      font-weight: 500;
    }
    .curated-bet-row {
      display: flex;
      align-items: baseline;
      flex-wrap: wrap;
      gap: 8px;
      margin-top: 4px;
    }
    .curated-bet {
      font-size: 1.0rem;
      font-weight: 800;
      color: var(--text);
      letter-spacing: -0.01em;
    }
    .curated-wager {
      font-size: 0.86rem;
      font-weight: 700;
      color: var(--green);
    }
    .help-text { font-size: 0.78rem; color: var(--muted); line-height: 1.4; }
    .toast {
      position: fixed;
      bottom: 20px;
      left: 50%;
      transform: translateX(-50%);
      background: #1e293b;
      border: 1px solid #475569;
      color: #f8fafc;
      padding: 10px 16px;
      border-radius: 12px;
      font-size: 0.85rem;
      font-weight: 600;
      box-shadow: 0 12px 30px rgba(0,0,0,0.45);
      z-index: 2000;
      display: none;
      max-width: 92vw;
      text-align: center;
    }
    .card-btn {
      cursor: pointer;
      text-align: left;
      width: 100%;
      font: inherit;
      color: inherit;
      transition: border-color 0.18s, transform 0.12s, background 0.18s;
    }
    .card-btn:hover {
      border-color: rgba(59, 130, 246, 0.55);
      background: #151f33;
    }
    .card-btn:active { transform: scale(0.99); }
    .card-tap-hint {
      font-size: 0.74rem;
      color: #60a5fa;
      font-weight: 700;
      margin-left: auto;
    }
    .wl-grid {
      display: grid;
      grid-template-columns: repeat(auto-fit, minmax(175px, 1fr));
      gap: 10px;
      margin-top: 8px;
    }
    .wl-cell {
      background: rgba(255, 255, 255, 0.03);
      border: 1px solid var(--card-border);
      border-radius: 12px;
      padding: 11px 13px;
    }
    .wl-cell-label {
      font-size: 0.7rem;
      text-transform: uppercase;
      letter-spacing: 0.06em;
      color: var(--muted);
      font-weight: 700;
      margin-bottom: 4px;
    }
    .wl-cell-val {
      font-size: 1.25rem;
      font-weight: 800;
      letter-spacing: -0.02em;
    }
    .wl-cell-sub {
      font-size: 0.78rem;
      color: var(--muted);
      margin-top: 4px;
      display: flex;
      gap: 8px;
      flex-wrap: wrap;
    }
    .day-group {
      border: 1px solid var(--card-border);
      border-radius: 13px;
      background: rgba(255, 255, 255, 0.015);
      padding: 11px 12px;
      margin-bottom: 12px;
    }
    .day-group-header {
      display: flex;
      justify-content: space-between;
      align-items: center;
      flex-wrap: wrap;
      gap: 8px;
      padding-bottom: 8px;
      margin-bottom: 9px;
      border-bottom: 1px solid var(--card-border);
      font-size: 0.85rem;
      font-weight: 700;
    }
    .toast.show { display: block; }
    .exposure-wrap {
      margin-top: 10px;
      padding-top: 10px;
      border-top: 1px solid var(--card-border);
    }
    .exposure-meta {
      display: flex;
      justify-content: space-between;
      align-items: center;
      gap: 8px;
      flex-wrap: wrap;
      font-size: 0.76rem;
      color: var(--muted);
      margin-bottom: 5px;
    }
    .exposure-bar-bg {
      width: 100%;
      height: 7px;
      background: rgba(255, 255, 255, 0.08);
      border-radius: 999px;
      overflow: hidden;
    }
    .exposure-bar-fill {
      height: 100%;
      border-radius: 999px;
      transition: width 0.3s ease, background 0.3s ease;
    }
    .auto-settle-bar {
      display: none;
      align-items: center;
      justify-content: space-between;
      gap: 10px;
      flex-wrap: wrap;
      padding: 11px 14px;
      border-radius: 12px;
      background: rgba(16, 185, 129, 0.14);
      border: 1px solid rgba(16, 185, 129, 0.45);
      color: #d1fae5;
      font-size: 0.84rem;
      font-weight: 600;
    }
    .filter-chips {
      display: flex;
      gap: 6px;
      margin-bottom: 10px;
      flex-wrap: wrap;
    }
    .filter-chip {
      padding: 4px 10px;
      border-radius: 999px;
      font-size: 0.74rem;
      font-weight: 700;
      border: 1px solid var(--card-border);
      background: rgba(255, 255, 255, 0.03);
      color: var(--muted);
      cursor: pointer;
    }
    .filter-chip.active {
      background: rgba(59, 130, 246, 0.22);
      border-color: rgba(59, 130, 246, 0.55);
      color: #93c5fd;
    }
    .mkt-split-strip {
      display: grid;
      grid-template-columns: repeat(3, minmax(0, 1fr));
      gap: 8px;
      margin-bottom: 12px;
    }
    .mkt-split-cell {
      background: rgba(255, 255, 255, 0.03);
      border: 1px solid var(--card-border);
      border-radius: 10px;
      padding: 8px 10px;
      font-size: 0.75rem;
    }
    .mkt-split-lbl {
      color: var(--muted);
      font-size: 0.68rem;
      font-weight: 700;
      text-transform: uppercase;
      letter-spacing: 0.05em;
      margin-bottom: 2px;
    }
  </style>
</head>
<body>
  <div class="container">
    <header>
      <div class="title-group">
        <h1>
          Lefty's Ledger
          <span class="pill pill-amber" id="sync-mode-pill">STATIC SNAPSHOT</span>
        </h1>
        <p id="updated-at">Loading live ledger...</p>
      </div>
      <div class="header-actions">
        <button class="btn-secondary" onclick="openSettingsModal()">Live Sync</button>
        <button class="settle-btn" id="settle-btn" onclick="triggerSettleWorkflow()">Settle Refresh</button>
        <button class="refresh-btn" id="refresh-btn" onclick="loadData()">↻ Refresh Live</button>
      </div>
    </header>

    <div class="stack">
      <!-- 1. AVAILABLE CASH & BANKROLL AT THE TOP -->
      <div class="card">
        <div class="card-label">Available Cash &amp; Exposure</div>
        <div class="big-num" id="bankroll-val">--</div>
        <div class="sub-row" id="bankroll-sub"></div>
        <div class="exposure-wrap" id="exposure-bar-wrap" style="display:none;"></div>
      </div>

      <!-- AUTO-DETECTED ESPN FINAL BANNER -->
      <div class="auto-settle-bar" id="auto-settle-banner">
        <span id="auto-settle-text">Final games detected on ESPN.</span>
        <button class="btn-green" onclick="triggerSettleWorkflow()" style="padding:5px 12px;">Settle Now</button>
      </div>

      <!-- 2. ACTIVE PENDING TICKETS -->
      <div class="card">
        <div class="section-title">
          <span>Active Pending Tickets</span>
          <div class="section-right">
            <span class="pill pill-amber" id="pending-count">0 Active</span>
            <button class="btn-mini" id="settle-mini-btn" onclick="triggerSettleWorkflow()" style="border-color:rgba(16,185,129,0.45);color:#34d399;">Settle Refresh</button>
            <button class="btn-green" onclick="openLogModal()">+ Log Bet</button>
          </div>
        </div>
        <div class="bet-list" id="pending-list"></div>
      </div>

      <!-- 3. TODAY'S CURATED PICKS (Upcoming Only; Click Title for Started & Full Slate) -->
      <div class="card">
        <div class="section-title" style="cursor:pointer;" onclick="openCuratedArchiveModal('started')" title="Tap to view started &amp; all curated bets">
          <span>Today's Curated Bets (<span id="curated-date">--</span>)</span>
          <div class="section-right">
            <span class="pill pill-blue" id="curated-count">0 Upcoming</span>
            <span class="card-tap-hint" id="curated-started-hint" style="margin-left:0;"></span>
          </div>
        </div>
        <div class="filter-chips" id="curated-filter-bar" style="display:none;">
          <button type="button" class="filter-chip active" id="cfilt-all" onclick="setCuratedFilter('all')">All</button>
          <button type="button" class="filter-chip" id="cfilt-open" onclick="setCuratedFilter('open')">Open Only</button>
          <button type="button" class="filter-chip" id="cfilt-placed" onclick="setCuratedFilter('placed')">Placed</button>
        </div>
        <div class="velocity-bar" id="curated-velocity-bar" style="display:none;"></div>
        <div class="bet-list" id="curated-list"></div>
      </div>

      <!-- 4. COMBINED WIN-LOSS RECORDS BUTTON (OVERALL, THIS WEEK, YESTERDAY, TODAY) -->
      <button type="button" class="card card-btn" onclick="openGradedModal('all')">
        <div class="section-title" style="margin-bottom:4px;">
          <span>Win / Loss Records &amp; Bet History</span>
          <span class="card-tap-hint" id="wl-tap-hint">Tap for Bet History by Day &rarr;</span>
        </div>
        <div class="wl-grid">
          <div class="wl-cell">
            <div class="wl-cell-label">Overall</div>
            <div class="wl-cell-val" id="overall-ratio">--</div>
            <div class="wl-cell-sub" id="overall-sub"></div>
          </div>
          <div class="wl-cell">
            <div class="wl-cell-label" id="week-label">This Week</div>
            <div class="wl-cell-val" id="week-ratio">--</div>
            <div class="wl-cell-sub" id="week-sub"></div>
          </div>
          <div class="wl-cell">
            <div class="wl-cell-label" id="yest-label">Yesterday</div>
            <div class="wl-cell-val" id="yest-ratio">--</div>
            <div class="wl-cell-sub" id="yest-sub"></div>
          </div>
          <div class="wl-cell">
            <div class="wl-cell-label" id="today-label">Today</div>
            <div class="wl-cell-val" id="today-ratio">--</div>
            <div class="wl-cell-sub" id="today-sub"></div>
          </div>
        </div>
      </button>

      <!-- 5. BANKROLL EQUITY CURVE GRAPH -->
      <div class="card">
        <div class="chart-header-row">
          <div class="chart-title-block" style="cursor:pointer;" onclick="openAnalyticsModal()">
            <span class="chart-title-main">Bankroll Equity Curve</span>
            <span class="chart-title-sub" id="eq-range-subtitle">$100.00 Start &bull; Tap or drag to inspect any bet</span>
          </div>
          <div class="chart-range-tabs" role="tablist" aria-label="Equity chart timeframe">
            <button type="button" class="chart-range-btn active" id="eq-tab-15b" onclick="event.stopPropagation(); setEquityRange('15b')">15B</button>
            <button type="button" class="chart-range-btn" id="eq-tab-30b" onclick="event.stopPropagation(); setEquityRange('30b')">30B</button>
            <button type="button" class="chart-range-btn" id="eq-tab-7d" onclick="event.stopPropagation(); setEquityRange('7d')">7D</button>
            <button type="button" class="chart-range-btn" id="eq-tab-30d" onclick="event.stopPropagation(); setEquityRange('30d')">30D</button>
            <button type="button" class="chart-range-btn" id="eq-tab-all" onclick="event.stopPropagation(); setEquityRange('all')">All</button>
            <button type="button" class="chart-range-btn milestone-toggle active" id="eq-milestones-btn" onclick="event.stopPropagation(); toggleEquityMilestones()" title="Toggle major strategy change markers">Changes</button>
          </div>
        </div>
        <div class="chart-kpi-strip" style="cursor:pointer;" onclick="openAnalyticsModal()">
          <div class="chart-kpi">
            <div class="chart-kpi-label">Range P&amp;L</div>
            <div class="chart-kpi-val" id="eq-kpi-pnl">--</div>
          </div>
          <div class="chart-kpi">
            <div class="chart-kpi-label">Peak</div>
            <div class="chart-kpi-val" id="eq-kpi-peak">--</div>
          </div>
          <div class="chart-kpi">
            <div class="chart-kpi-label">Low</div>
            <div class="chart-kpi-val" id="eq-kpi-low">--</div>
          </div>
          <div class="chart-kpi">
            <div class="chart-kpi-label">From Peak</div>
            <div class="chart-kpi-val" id="eq-kpi-dd">--</div>
          </div>
        </div>
        <div class="chart-wrap">
          <canvas id="equityChart"></canvas>
        </div>
        <div class="chart-milestones-legend" id="eq-milestones-legend" style="display:none;"></div>
        <button type="button" class="chart-footer-cta" onclick="openAnalyticsModal()">
          <span>Sport &amp; Market ROI Breakdown</span>
          <span>View Analytics &rarr;</span>
        </button>
      </div>
    </div>
  </div>

  <!-- MODAL 1: LOG BET (1-Tap Form + Screenshot OCR Upload) -->
  <div class="modal-backdrop" id="log-modal">
    <div class="modal">
      <div class="modal-header">
        <h3 id="log-modal-title">Log Placed Bet</h3>
        <button class="close-btn" onclick="closeModal('log-modal')">&times;</button>
      </div>
      <div class="tabs">
        <button class="tab-btn active" id="tab-form-btn" onclick="switchLogTab('form')">Quick Bet Form</button>
        <button class="tab-btn" id="tab-shot-btn" onclick="switchLogTab('shot')">Upload Screenshot</button>
      </div>

      <div id="log-tab-form" class="form-grid">
        <div class="form-row-2">
          <div class="field">
            <label>Sport</label>
            <select id="f-sport" onchange="updatePayoutPreview()">
              <option value="CFB">CFB</option>
              <option value="NFL">NFL</option>
              <option value="NBA">NBA</option>
              <option value="NHL">NHL</option>
              <option value="NCAAM">NCAAM</option>
              <option value="EPL">EPL</option>
              <option value="UCL">UCL</option>
              <option value="UEL">UEL</option>
              <option value="LALIGA">LALIGA</option>
              <option value="SERIEA">SERIEA</option>
              <option value="BUNDESLIGA">BUNDESLIGA</option>
              <option value="LIGUE1">LIGUE1</option>
              <option value="MLB">MLB</option>
              <option value="ATP">ATP</option>
              <option value="WTA">WTA</option>
              <option value="Multi-Sport">Multi-Sport</option>
            </select>
          </div>
          <div class="field">
            <label>Bet Type</label>
            <select id="f-type">
              <option value="Straight">Straight</option>
              <option value="SGP">SGP</option>
              <option value="Parlay">Parlay</option>
            </select>
          </div>
        </div>
        <div class="field">
          <label>Selection &amp; Matchup</label>
          <input id="f-sel" type="text" placeholder="e.g. Middle Tennessee -6.5 (2:00 PM EST)" oninput="syncLineControlsFromSel(); updatePayoutPreview();" />
        </div>
        <div class="field">
          <label>Quick Spread / Moneyline</label>
          <div class="line-adjust-row">
            <button type="button" class="step-btn" onclick="stepSelectionLine(-0.5)">−0.5</button>
            <select id="f-line-select" onchange="applyLineFromSelect()"></select>
            <button type="button" class="step-btn" onclick="stepSelectionLine(0.5)">+0.5</button>
            <button type="button" class="step-btn" id="f-ml-btn" onclick="setSelectionLine('ML')">ML</button>
          </div>
        </div>
        <div class="form-row-2">
          <div class="field">
            <label>American Odds</label>
            <select id="f-odds" onchange="onOddsSelectChange('f')"></select>
            <input id="f-odds-custom" type="text" inputmode="text" placeholder="Custom e.g. +650" style="display:none;margin-top:6px;" oninput="updatePayoutPreview()" />
          </div>
          <div class="field">
            <label>Stake ($)</label>
            <input id="f-stake" type="number" step="0.01" min="0.01" placeholder="10.00" oninput="updatePayoutPreview()" />
          </div>
        </div>
        <div class="kelly-calc-box" id="f-kelly-box">
          <div class="kelly-calc-row">
            <span style="color:var(--muted);font-weight:600;">Half-Kelly Sizing</span>
            <div style="display:flex;align-items:center;gap:6px;">
              <label for="f-conf" style="color:var(--muted);font-size:0.74rem;">Confidence</label>
              <select id="f-conf" class="kelly-conf-sel" onchange="onManualConfChange()">
                <option value="78">78%</option>
                <option value="80">80%</option>
                <option value="82" selected>82%</option>
                <option value="85">85%</option>
                <option value="88">88%</option>
                <option value="90">90%</option>
                <option value="92">92%</option>
                <option value="95">95%</option>
              </select>
            </div>
          </div>
          <div class="kelly-calc-row">
            <span id="f-kelly-rec" style="color:#e2e8f0;font-weight:700;">Rec: $0.00 (0.0U)</span>
            <button type="button" class="kelly-apply-btn" id="f-kelly-apply-btn" onclick="applyKellyRecommendedStake()">Apply Stake</button>
          </div>
          <div id="f-kelly-meta" style="color:var(--muted);font-size:0.73rem;"></div>
        </div>
        <div class="odds-cap-warn" id="f-odds-warn"></div>
        <div class="payout-preview">
          <span style="color:var(--muted);">Estimated Payout</span>
          <strong id="f-payout-preview" style="color:var(--green);">$0.00</strong>
        </div>
        <div class="modal-footer">
          <button class="btn-secondary" onclick="closeModal('log-modal')">Cancel</button>
          <button class="btn-primary" id="f-submit-btn" onclick="submitLogBet()">Confirm &amp; Log Bet</button>
        </div>
      </div>

      <div id="log-tab-shot" class="form-grid" style="display:none;">
        <div class="field">
          <label>Hard Rock Bet Screenshot</label>
          <input id="s-file" type="file" accept="image/*" />
        </div>
        <div class="field">
          <label>Optional Note / Caption</label>
          <input id="s-caption" type="text" placeholder="Optional: e.g. cashed out BET-051 and placed this" />
        </div>
        <p class="help-text">Gemini Vision parses the ticket and writes straight to your Google Sheet in ~3 seconds.</p>
        <div class="modal-footer">
          <button class="btn-secondary" onclick="closeModal('log-modal')">Cancel</button>
          <button class="btn-primary" id="s-submit-btn" onclick="submitScreenshot()">Parse &amp; Log</button>
        </div>
      </div>
    </div>
  </div>

  <!-- MODAL 2: EDIT / CASHOUT EXISTING PENDING BET -->
  <div class="modal-backdrop" id="edit-modal">
    <div class="modal">
      <div class="modal-header">
        <h3 id="edit-modal-title">Manage Ticket</h3>
        <button class="close-btn" onclick="closeModal('edit-modal')">&times;</button>
      </div>
      <input type="hidden" id="e-row" />
      <input type="hidden" id="e-betid" />
      <div class="form-grid">
        <div class="form-row-2">
          <div class="field">
            <label>Sport</label>
            <input id="e-sport" type="text" />
          </div>
          <div class="field">
            <label>Result</label>
            <select id="e-result">
              <option value="Pending">Pending</option>
              <option value="Won">Won</option>
              <option value="Lost">Lost</option>
              <option value="Push">Push</option>
            </select>
          </div>
        </div>
        <div class="field">
          <label>Selection</label>
          <input id="e-sel" type="text" />
        </div>
        <div class="form-row-2">
          <div class="field">
            <label>Odds</label>
            <select id="e-odds" onchange="onOddsSelectChange('e')"></select>
            <input id="e-odds-custom" type="text" inputmode="text" placeholder="Custom e.g. +650" style="display:none;margin-top:6px;" />
          </div>
          <div class="field">
            <label>Stake ($)</label>
            <input id="e-stake" type="number" step="0.01" />
          </div>
        </div>
        <div class="modal-footer">
          <button class="btn-secondary" onclick="closeModal('edit-modal')">Cancel</button>
          <button class="btn-primary" id="e-save-btn" onclick="submitEditBet()">Save Changes</button>
        </div>

        <hr style="border:none;border-top:1px solid var(--card-border);margin:6px 0;" />
        <div class="field">
          <label>Quick Cash Out / Void</label>
          <div class="form-row-2">
            <button class="btn-danger" id="e-void-btn" onclick="submitCashout(true)">Full Refund / Void</button>
            <div style="display:flex;gap:6px;">
              <input id="e-cashout-ret" type="number" step="0.01" placeholder="Return $" />
              <button class="btn-secondary" id="e-partial-btn" onclick="submitCashout(false)" style="white-space:nowrap;">Cash Out</button>
            </div>
          </div>
        </div>
      </div>
    </div>
  </div>

  <!-- MODAL 3: LIVE SYNC SETTINGS -->
  <div class="modal-backdrop" id="settings-modal">
    <div class="modal">
      <div class="modal-header">
        <h3>Instant Live Sheet &amp; Settle Sync</h3>
        <button class="close-btn" onclick="closeModal('settings-modal')">&times;</button>
      </div>
      <div class="form-grid">
        <p class="help-text">
          Connect your deployed Google Apps Script Web App (see <code>apps_script/SETUP.md</code>) for instant 1-tap bet logging, direct sheet settlement, and screenshot OCR — or add a GitHub PAT to dispatch the GitHub Actions Settle Workflow directly. Stored only on this device.
        </p>
        <div class="field">
          <label>Apps Script Web App URL (/exec)</label>
          <input id="cfg-url" type="url" placeholder="https://script.google.com/macros/s/.../exec" />
        </div>
        <div class="field">
          <label>Dashboard PIN</label>
          <input id="cfg-pin" type="password" placeholder="Your DASHBOARD_PIN secret" />
        </div>
        <div class="field">
          <label>GitHub Token (Optional — Triggers Settle Workflow)</label>
          <input id="cfg-gh-pat" type="password" placeholder="github_pat_... or ghp_... (Actions write scope)" />
        </div>
        <div class="modal-footer">
          <button class="btn-danger" onclick="clearLiveConfig()">Disconnect</button>
          <button class="btn-secondary" onclick="closeModal('settings-modal')">Cancel</button>
          <button class="btn-primary" id="cfg-save-btn" onclick="saveLiveConfig()">Save &amp; Connect</button>
        </div>
      </div>
    </div>
  </div>

  <!-- MODAL 4: BET HISTORY & GRADED TICKETS BY DAY -->
  <div class="modal-backdrop" id="graded-modal" onclick="if(event.target===this) closeModal('graded-modal')">
    <div class="modal" style="max-width:560px;">
      <div class="modal-header">
        <h3 id="graded-modal-title">Bet History by Day</h3>
        <button class="close-btn" onclick="closeModal('graded-modal')">&times;</button>
      </div>
      <div class="tabs" style="flex-wrap:wrap;">
        <button class="tab-btn active" id="graded-tab-all" onclick="openGradedModal('all')">Overall</button>
        <button class="tab-btn" id="graded-tab-week" onclick="openGradedModal('week')">This Week</button>
        <button class="tab-btn" id="graded-tab-yesterday" onclick="openGradedModal('yesterday')">Yesterday</button>
        <button class="tab-btn" id="graded-tab-today" onclick="openGradedModal('today')">Today</button>
        <button class="tab-btn" id="graded-tab-shadow" onclick="openGradedModal('shadow')">Model Shadow</button>
      </div>
      <div class="sub-row" id="graded-modal-summary" style="margin-top:0;margin-bottom:10px;"></div>
      <div id="graded-modal-splits"></div>
      <div id="graded-modal-list"></div>
      <div class="modal-footer">
        <button class="btn-secondary" onclick="closeModal('graded-modal')">Close</button>
      </div>
    </div>
  </div>

  <!-- MODAL 5: STARTED & FULL CURATED BETS PAGE -->
  <div class="modal-backdrop" id="curated-archive-modal" onclick="if(event.target===this) closeModal('curated-archive-modal')">
    <div class="modal" style="max-width:580px;">
      <div class="modal-header">
        <h3 id="curated-archive-title">Started Curated Bets</h3>
        <button class="close-btn" onclick="closeModal('curated-archive-modal')">&times;</button>
      </div>
      <div class="tabs">
        <button class="tab-btn active" id="curated-tab-started" onclick="openCuratedArchiveModal('started')">Started (<span id="curated-tab-started-cnt">0</span>)</button>
        <button class="tab-btn" id="curated-tab-all" onclick="openCuratedArchiveModal('all')">All Today (<span id="curated-tab-all-cnt">0</span>)</button>
      </div>
      <div class="bet-list" id="curated-archive-list"></div>
      <div class="modal-footer">
        <button class="btn-secondary" onclick="closeModal('curated-archive-modal')">Close</button>
      </div>
    </div>
  </div>

  <!-- MODAL 6: PERFORMANCE ANALYTICS (SPORT & MARKET ROI BREAKDOWN) -->
  <div class="modal-backdrop" id="analytics-modal" onclick="if(event.target===this) closeModal('analytics-modal')">
    <div class="modal" style="max-width:580px;">
      <div class="modal-header">
        <h3>Performance Analytics</h3>
        <button class="close-btn" onclick="closeModal('analytics-modal')">&times;</button>
      </div>
      <div class="tabs">
        <button class="tab-btn active" id="an-tab-all" onclick="setAnalyticsRange('all')">All-Time</button>
        <button class="tab-btn" id="an-tab-30b" onclick="setAnalyticsRange('30b')">Last 30 Bets</button>
        <button class="tab-btn" id="an-tab-7d" onclick="setAnalyticsRange('7d')">Last 7 Days</button>
      </div>
      <div id="analytics-body"></div>
      <div class="modal-footer">
        <button class="btn-secondary" onclick="closeModal('analytics-modal')">Close</button>
      </div>
    </div>
  </div>

  <div class="toast" id="toast"></div>

  <script>
    const STATIC_DATA = __INITIAL_DATA_JSON__;
    const LS_URL_KEY = "bc_live_api_url";
    const LS_PIN_KEY = "bc_live_api_pin";
    const LS_GH_PAT_KEY = "bc_gh_pat";
    const GH_REPO = "iannuzzi8100/betting-curator";
    let chartInstance = null;
    let currentData = STATIC_DATA || null;
    const openDrawers = new Set();

    function toggleCuratedDetail(domId, drawerKey) {
      const el = document.getElementById(`curated-detail-${domId}`);
      const caret = document.getElementById(`curated-caret-${domId}`);
      const key = drawerKey || String(domId);
      if (!el) return;
      if (el.style.display === "none") {
        el.style.display = "block";
        openDrawers.add(key);
        if (caret) caret.textContent = "▴ Hide details";
      } else {
        el.style.display = "none";
        openDrawers.delete(key);
        if (caret) caret.textContent = "▾ Tap for details";
      }
    }

    function stripEmojis(s) {
      return String(s == null ? "" : s)
        .replace(/[\u{1F300}-\u{1FAFF}\u{2600}-\u{27BF}\u{2300}-\u{23FF}\uFE0F]/gu, "")
        .replace(/\s{2,}/g, " ")
        .trim();
    }

    function esc(s) {
      return String(s == null ? "" : s)
        .replace(/&/g, "&amp;")
        .replace(/</g, "&lt;")
        .replace(/>/g, "&gt;")
        .replace(/"/g, "&quot;");
    }

    function fmtMoney(n) {
      const num = Number(n) || 0;
      const sign = num < 0 ? "-" : "";
      return sign + "$" + Math.abs(num).toFixed(2);
    }

    function showToast(msg, ms) {
      const el = document.getElementById("toast");
      el.textContent = msg;
      el.classList.add("show");
      clearTimeout(window.__toastTimer);
      window.__toastTimer = setTimeout(() => el.classList.remove("show"), ms || 3600);
    }

    function getLiveConfig() {
      return {
        url: (localStorage.getItem(LS_URL_KEY) || "").trim(),
        pin: (localStorage.getItem(LS_PIN_KEY) || "").trim(),
        ghPat: (localStorage.getItem(LS_GH_PAT_KEY) || "").trim(),
      };
    }

    function isLiveConfigured() {
      const cfg = getLiveConfig();
      return Boolean(cfg.url && cfg.pin);
    }

    function updateSyncPill(isLive) {
      const pill = document.getElementById("sync-mode-pill");
      if (!pill) return;
      if (isLive) {
        pill.className = "pill pill-green";
        pill.textContent = "● LIVE SHEET";
      } else {
        pill.className = "pill pill-amber";
        pill.textContent = "STATIC SNAPSHOT";
      }
    }

    function openModal(id) { document.getElementById(id).classList.add("open"); }
    function closeModal(id) { document.getElementById(id).classList.remove("open"); }

    function openSettingsModal() {
      const cfg = getLiveConfig();
      document.getElementById("cfg-url").value = cfg.url;
      document.getElementById("cfg-pin").value = cfg.pin;
      const ghEl = document.getElementById("cfg-gh-pat");
      if (ghEl) ghEl.value = cfg.ghPat;
      openModal("settings-modal");
    }

    async function saveLiveConfig() {
      const url = document.getElementById("cfg-url").value.trim();
      const pin = document.getElementById("cfg-pin").value.trim();
      const ghEl = document.getElementById("cfg-gh-pat");
      const ghPat = ghEl ? ghEl.value.trim() : "";

      if ((!url || !pin) && !ghPat) {
        showToast("Enter your Apps Script /exec URL + PIN, or a GitHub Token.");
        return;
      }

      if (ghPat) {
        localStorage.setItem(LS_GH_PAT_KEY, ghPat);
      } else {
        localStorage.removeItem(LS_GH_PAT_KEY);
      }

      if (!url || !pin) {
        closeModal("settings-modal");
        showToast("Saved GitHub Token for Settle Workflow dispatch.");
        return;
      }

      const btn = document.getElementById("cfg-save-btn");
      btn.disabled = true;
      btn.textContent = "Testing...";
      try {
        const sep = url.includes("?") ? "&" : "?";
        const r = await fetch(`${url}${sep}action=dashboard&pin=${encodeURIComponent(pin)}&t=${Date.now()}`, {
          redirect: "follow",
          cache: "no-store",
        });
        const j = await r.json();
        if (!j.ok || !j.dashboard) {
          throw new Error(j.error || "Connection rejected");
        }
        localStorage.setItem(LS_URL_KEY, url);
        localStorage.setItem(LS_PIN_KEY, pin);
        render(j.dashboard);
        updateSyncPill(true);
        closeModal("settings-modal");
        showToast("Connected to Live Google Sheet.");
      } catch (e) {
        showToast("Error: " + (e.message || "Could not connect to Apps Script"));
      } finally {
        btn.disabled = false;
        btn.textContent = "Save & Connect";
      }
    }

    function clearLiveConfig() {
      localStorage.removeItem(LS_URL_KEY);
      localStorage.removeItem(LS_PIN_KEY);
      localStorage.removeItem(LS_GH_PAT_KEY);
      updateSyncPill(false);
      closeModal("settings-modal");
      showToast("Disconnected Live Sync (using static snapshot).");
    }

    async function postLiveApi(payload) {
      const cfg = getLiveConfig();
      if (!cfg.url || !cfg.pin) {
        openSettingsModal();
        throw new Error("Connect Live Sync first (paste your Apps Script URL + PIN).");
      }
      const r = await fetch(cfg.url, {
        method: "POST",
        redirect: "follow",
        headers: { "Content-Type": "text/plain;charset=utf-8" },
        body: JSON.stringify({ ...payload, pin: cfg.pin }),
      });
      const j = await r.json();
      if (!j.ok) throw new Error(j.error || "API error");
      return j;
    }

    async function dispatchGithubSettleWorkflow(ghPat) {
      const r = await fetch(`https://api.github.com/repos/${GH_REPO}/actions/workflows/daily_curator.yml/dispatches`, {
        method: "POST",
        headers: {
          "Authorization": `Bearer ${ghPat}`,
          "Accept": "application/vnd.github+json",
          "Content-Type": "application/json",
        },
        body: JSON.stringify({ ref: "main", inputs: { stage: "settler" } }),
      });
      if (!r.ok) {
        let errTxt = `GitHub HTTP ${r.status}`;
        try {
          const ej = await r.json();
          if (ej && ej.message) errTxt = ej.message;
        } catch (_) {}
        throw new Error(errTxt);
      }
      return true;
    }

    function pollAfterSettleDispatch() {
      clearInterval(window.__settlePollTimer);
      const startBr = currentData ? currentData.bankroll : null;
      const startPendCnt = currentData && currentData.pending_tickets ? currentData.pending_tickets.length : null;
      const startUpd = currentData ? currentData.updated_at : null;
      let attempts = 0;
      window.__settlePollTimer = setInterval(async () => {
        attempts++;
        await loadData();
        if (currentData && (currentData.bankroll !== startBr || (currentData.pending_tickets || []).length !== startPendCnt || currentData.updated_at !== startUpd)) {
          clearInterval(window.__settlePollTimer);
          const brChanged = startBr !== null && Math.abs(Number(currentData.bankroll) - Number(startBr)) >= 0.01;
          showToast(
            brChanged
              ? `Settle workflow complete! Bankroll: ${fmtMoney(startBr)} → ${fmtMoney(currentData.bankroll)} (remaining wagers adjusted)`
              : `Settle workflow complete! Ledger synced (${currentData.updated_at})`,
            5200
          );
        } else if (attempts >= 9) {
          clearInterval(window.__settlePollTimer);
        }
      }, 10000);
    }

    async function triggerSettleWorkflow() {
      const btn = document.getElementById("settle-btn");
      const miniBtn = document.getElementById("settle-mini-btn");
      const setBusy = (busy) => {
        if (btn) {
          btn.disabled = busy;
          btn.textContent = busy ? "Settling..." : "Settle Refresh";
        }
        if (miniBtn) {
          miniBtn.disabled = busy;
          miniBtn.textContent = busy ? "Settling..." : "Settle Refresh";
        }
      };

      setBusy(true);
      try {
        const cfg = getLiveConfig();
        const isLocalServer = (window.location.protocol.startsWith("http") && !STATIC_DATA) || window.location.hostname === "localhost" || window.location.hostname === "127.0.0.1";

        // 1. Live Google Apps Script settlement + instant client-side ESPN fallback + wager recalculation
        if (cfg.url && cfg.pin) {
          const prevBr = Number((currentData && currentData.bankroll) || 0);
          let res = { ok: true, settled_count: 0, prev_bankroll: prevBr, new_bankroll: prevBr, adjusted_plays: [], dashboard: currentData };
          try {
            const apiRes = await postLiveApi({ action: "settle", stage: "settler" });
            if (apiRes) res = apiRes;
          } catch (apiErr) {
            console.warn("Apps Script settle call error, trying client-side ESPN fallback:", apiErr);
          }

          let latestDash = res.dashboard || currentData;
          let totalSettled = Number(res.settled_count || 0);
          const clientSettledNotes = [];

          // Client-side ESPN final verification fallback (uses &limit=500 + deterministic grading so final games settle even if Apps Script hasn't been redeployed)
          if (latestDash && Array.isArray(latestDash.pending_tickets) && latestDash.pending_tickets.length > 0) {
            const clientRes = await settleFinalPendingFromBrowser(latestDash);
            if (clientRes.settledCount > 0) {
              totalSettled += clientRes.settledCount;
              clientRes.notes.forEach(n => clientSettledNotes.push(n));
              if (clientRes.dashboard) latestDash = clientRes.dashboard;
            }
          }

          if (latestDash) render(latestDash);
          const startBr = Number(res.prev_bankroll != null ? res.prev_bankroll : prevBr);
          const endBr = Number((latestDash && latestDash.bankroll != null) ? latestDash.bankroll : (res.new_bankroll || startBr));

          // If user also saved a GitHub PAT in browser and Apps Script didn't trigger GitHub, dispatch GitHub workflow too
          let ghDispatched = Boolean(res.github_triggered);
          if (!ghDispatched && cfg.ghPat) {
            try {
              await dispatchGithubSettleWorkflow(cfg.ghPat);
              ghDispatched = true;
            } catch (_) {}
          }

          const adjList = (res.adjusted_plays || []).filter(a => a && a.new_stake > 0);
          if (totalSettled > 0) {
            const detailTxt = clientSettledNotes.length > 0 ? ` (${clientSettledNotes.join(", ")})` : "";
            const adjSummary = adjList.length > 0
              ? ` • Adjusted ${adjList.length} remaining bet${adjList.length === 1 ? "" : "s"} (${adjList.map(a => fmtMoney(a.new_stake)).join(", ")})`
              : "";
            showToast(`Settled ${totalSettled} bet${totalSettled === 1 ? "" : "s"}${detailTxt}! BR: ${fmtMoney(startBr)} → ${fmtMoney(endBr)}${adjSummary}`, 6000);
          } else if (adjList.length > 0 && adjList.some(a => a.changed)) {
            showToast(`Recalculated remaining wagers for ${fmtMoney(endBr)} BR (${adjList.map(a => fmtMoney(a.new_stake)).join(", ")})`, 4800);
          } else {
            showToast(`Checked ESPN scores (0 newly final) • Remaining wagers synced to ${fmtMoney(endBr)} BR${ghDispatched ? " • GitHub workflow triggered" : ""}`, 4200);
          }
          return;
        }

        // 2. Local Python server mode (/api/settle)
        if (isLocalServer) {
          const r = await fetch("/api/settle", { method: "POST" });
          const j = await r.json();
          if (!j.ok) throw new Error(j.error || "Settlement failed");
          if (j.dashboard) render(j.dashboard);
          const settledCnt = Number(j.settled_count || 0);
          if (settledCnt > 0) {
            showToast(`Settled ${settledCnt} bet${settledCnt === 1 ? "" : "s"}! BR: ${fmtMoney(j.prev_bankroll)} → ${fmtMoney(j.new_bankroll)} (remaining wagers adjusted)`, 5200);
          } else {
            showToast(`Settlement checked • Remaining wagers synced to ${fmtMoney(j.new_bankroll)} BR`, 4000);
          }
          return;
        }

        // 3. Direct GitHub Actions Workflow Dispatch from browser
        if (cfg.ghPat) {
          await dispatchGithubSettleWorkflow(cfg.ghPat);
          await loadData();
          pollAfterSettleDispatch();
          showToast("Settle Workflow triggered on GitHub! Auto-refreshing ledger & wager amounts...", 5200);
          return;
        }

        // 4. Fallback: refresh latest data.json, recalculate remaining wagers client-side, and prompt 1-time setup
        await loadData();
        openSettingsModal();
        showToast("Connect Live Sync or paste a GitHub Token once to trigger the Settle Workflow in 1 tap.", 5000);
      } catch (e) {
        showToast("Error: " + (e.message || "Could not run Settle Refresh"), 4800);
      } finally {
        setBusy(false);
      }
    }

    function switchLogTab(tab) {
      document.getElementById("log-tab-form").style.display = tab === "form" ? "flex" : "none";
      document.getElementById("log-tab-shot").style.display = tab === "shot" ? "flex" : "none";
      document.getElementById("tab-form-btn").classList.toggle("active", tab === "form");
      document.getElementById("tab-shot-btn").classList.toggle("active", tab === "shot");
    }

    function buildStandardOddsList() {
      const vals = [];
      for (let v = -500; v <= -310; v += 10) vals.push(v);
      for (let v = -300; v <= -205; v += 5) vals.push(v);
      for (let v = -200; v <= -101; v += 1) vals.push(v);
      for (let v = 100; v <= 200; v += 1) vals.push(v);
      for (let v = 205; v <= 300; v += 5) vals.push(v);
      for (let v = 310; v <= 500; v += 10) vals.push(v);
      return vals;
    }

    function populateOddsSelect(prefix) {
      const sel = document.getElementById(`${prefix}-odds`);
      if (!sel || sel.options.length > 0) return;
      const vals = buildStandardOddsList();
      sel.innerHTML = vals.map(v => {
        const lbl = v > 0 ? `+${v}` : String(v);
        return `<option value="${lbl}">${lbl}</option>`;
      }).join("") + `<option value="custom">Custom...</option>`;
      sel.value = "-110";
    }

    function populateOddsDropdowns() {
      populateOddsSelect("f");
      populateOddsSelect("e");
    }

    function setOddsValue(prefix, rawOdds) {
      populateOddsSelect(prefix);
      const sel = document.getElementById(`${prefix}-odds`);
      const customEl = document.getElementById(`${prefix}-odds-custom`);
      if (!sel) return;
      const num = parseInt(String(rawOdds == null ? "" : rawOdds).replace(/[^0-9+-]/g, ""), 10);
      if (isNaN(num) || num === 0) {
        sel.value = "-110";
        if (customEl) { customEl.style.display = "none"; customEl.value = ""; }
        return;
      }
      const norm = num > 0 ? `+${num}` : String(num);
      let opt = [...sel.options].find(o => o.value === norm);
      if (!opt) {
        // Insert exact odds value in sorted numeric order before Custom...
        const customOpt = [...sel.options].find(o => o.value === "custom");
        opt = document.createElement("option");
        opt.value = norm;
        opt.textContent = norm;
        const insertBefore = [...sel.options].find(o => o.value !== "custom" && parseInt(o.value, 10) > num) || customOpt;
        sel.insertBefore(opt, insertBefore || null);
      }
      sel.value = norm;
      if (customEl) { customEl.style.display = "none"; customEl.value = ""; }
    }

    function getOddsValue(prefix) {
      const sel = document.getElementById(`${prefix}-odds`);
      const customEl = document.getElementById(`${prefix}-odds-custom`);
      if (!sel) return "-110";
      if (sel.value === "custom") {
        return customEl ? customEl.value.trim() : "";
      }
      return sel.value.trim();
    }

    function onOddsSelectChange(prefix) {
      const sel = document.getElementById(`${prefix}-odds`);
      const customEl = document.getElementById(`${prefix}-odds-custom`);
      if (customEl) {
        const isCustom = sel && sel.value === "custom";
        customEl.style.display = isCustom ? "block" : "none";
        if (isCustom) customEl.focus();
      }
      if (prefix === "f") updatePayoutPreview();
    }

    function formatHalfNum(n) {
      const rounded = Math.round(n * 2) / 2;
      return Number.isInteger(rounded) ? String(rounded) : rounded.toFixed(1);
    }

    function formatSpreadToken(n) {
      const rounded = Math.round(n * 2) / 2;
      if (rounded === 0) return "PK";
      const s = Number.isInteger(rounded) ? String(Math.abs(rounded)) : Math.abs(rounded).toFixed(1);
      return (rounded > 0 ? "+" : "-") + s;
    }

    function populateLineDropdown() {
      const sel = document.getElementById("f-line-select");
      if (!sel || sel.options.length > 0) return;
      const opts = [
        `<option value="">— Line —</option>`,
        `<option value="ML">ML (Moneyline)</option>`,
        `<option value="PK">PK (Pick 'em)</option>`,
      ];
      for (let v = -20.5; v <= -0.5; v += 0.5) {
        const tok = formatSpreadToken(v);
        opts.push(`<option value="${tok}">${tok}</option>`);
      }
      for (let v = 0.5; v <= 20.5; v += 0.5) {
        const tok = formatSpreadToken(v);
        opts.push(`<option value="${tok}">${tok}</option>`);
      }
      sel.innerHTML = opts.join("");
    }

    function parseSelectionParts(rawSel) {
      const s = String(rawSel || "").trim();
      let suffix = "";
      let core = s;
      // Preserve trailing parenthetical such as "(Window 2: 10:00 AM)" or "(7:00 PM EST)"
      const parenMatch = core.match(/\s*(\([^)]*\))\s*$/);
      if (parenMatch) {
        suffix = " " + parenMatch[1];
        core = core.slice(0, parenMatch.index).trim();
      }
      // Match Player Prop Over/Under with trailing stat label (e.g. "Immanuel Quickley Over 2.5 3PM")
      const propMatch = core.match(/\s+(Over|Under)\s+(\d+(?:\.\d+)?)\s+([A-Za-z0-9][A-Za-z0-9\s,&./+-]*)$/i);
      if (propMatch) {
        const dir = /^u/i.test(propMatch[1]) ? "Under" : "Over";
        const val = parseFloat(propMatch[2]);
        const statTail = propMatch[3].trim();
        return {
          base: core.slice(0, propMatch.index).trim(),
          kind: "prop",
          dir,
          num: val,
          token: `${dir} ${formatHalfNum(val)}`,
          suffix: ` ${statTail}${suffix}`,
        };
      }
      // Match Over/Under total at end of core
      const ouMatch = core.match(/\s+(Over|Under|O|U)\s*(\d+(?:\.\d+)?)\s*$/i);
      if (ouMatch) {
        const dir = /^u/i.test(ouMatch[1]) ? "Under" : "Over";
        const val = parseFloat(ouMatch[2]);
        return {
          base: core.slice(0, ouMatch.index).trim(),
          kind: "total",
          dir,
          num: val,
          token: `${dir} ${formatHalfNum(val)}`,
          suffix,
        };
      }
      // Match Moneyline / TO WIN at end of core
      const mlMatch = core.match(/\s+(ML|Moneyline|TO\s+WIN)\s*$/i);
      if (mlMatch) {
        return {
          base: core.slice(0, mlMatch.index).trim(),
          kind: "ml",
          num: null,
          token: "ML",
          suffix,
        };
      }
      // Match PK / Pick'em at end of core
      const pkMatch = core.match(/\s+(PK|Pick(?:'em)?)\s*$/i);
      if (pkMatch) {
        return {
          base: core.slice(0, pkMatch.index).trim(),
          kind: "spread",
          num: 0,
          token: "PK",
          suffix,
        };
      }
      // Match signed spread at end of core (e.g. -5.5, +3, -6.5)
      const spMatch = core.match(/\s+([+-]\d+(?:\.\d+)?)\s*$/);
      if (spMatch) {
        const val = parseFloat(spMatch[1]);
        return {
          base: core.slice(0, spMatch.index).trim(),
          kind: "spread",
          num: val,
          token: formatSpreadToken(val),
          suffix,
        };
      }
      return { base: core, kind: "none", num: null, token: "", suffix };
    }

    function syncLineControlsFromSel() {
      populateLineDropdown();
      const selInput = document.getElementById("f-sel");
      const lineSelect = document.getElementById("f-line-select");
      const mlBtn = document.getElementById("f-ml-btn");
      if (!selInput || !lineSelect) return;
      const parts = parseSelectionParts(selInput.value);
      if (mlBtn) mlBtn.classList.toggle("active", parts.kind === "ml");
      if (!parts.token) {
        lineSelect.value = "";
        return;
      }
      let opt = [...lineSelect.options].find(o => o.value === parts.token);
      if (!opt) {
        opt = document.createElement("option");
        opt.value = parts.token;
        opt.textContent = parts.token;
        lineSelect.insertBefore(opt, lineSelect.options[1] || null);
      }
      lineSelect.value = parts.token;
    }

    function setSelectionLine(newToken) {
      const selInput = document.getElementById("f-sel");
      if (!selInput) return;
      const parts = parseSelectionParts(selInput.value);
      const base = parts.base;
      if (!base) {
        selInput.value = newToken;
      } else if (!newToken) {
        selInput.value = `${base}${parts.suffix}`.trim();
      } else {
        selInput.value = `${base} ${newToken}${parts.suffix}`.trim();
      }
      syncLineControlsFromSel();
      updatePayoutPreview();
    }

    function applyLineFromSelect() {
      const lineSelect = document.getElementById("f-line-select");
      if (!lineSelect || !lineSelect.value) return;
      setSelectionLine(lineSelect.value);
    }

    function stepSelectionLine(delta) {
      const selInput = document.getElementById("f-sel");
      if (!selInput) return;
      const parts = parseSelectionParts(selInput.value);
      if ((parts.kind === "total" || parts.kind === "prop") && parts.num != null) {
        const nextVal = Math.max(0.5, Math.round((parts.num + delta) * 2) / 2);
        setSelectionLine(`${parts.dir} ${formatHalfNum(nextVal)}`);
        return;
      }
      let cur = 0;
      if (parts.kind === "spread" && parts.num != null) {
        cur = parts.num;
      }
      const nextSpread = Math.round((cur + delta) * 2) / 2;
      setSelectionLine(formatSpreadToken(nextSpread));
    }

    function americanToImpliedJs(oddsNum) {
      const o = Number(oddsNum);
      if (!o || isNaN(o)) return 0;
      return o < 0 ? Math.abs(o) / (Math.abs(o) + 100) : 100 / (o + 100);
    }

    function evaluateHardRockEdgeShift(ref, curSel, curOdds) {
      if (!ref || ref.origConf == null || isNaN(ref.origConf)) return null;
      const origConf = Number(ref.origConf);
      const curParts = parseSelectionParts(curSel || "");
      const origParts = ref.origParts || parseSelectionParts(ref.origSel || "");

      let impDeltaPct = 0;
      if (ref.origOdds && !isNaN(ref.origOdds) && curOdds && !isNaN(curOdds)) {
        impDeltaPct = (americanToImpliedJs(curOdds) - americanToImpliedJs(ref.origOdds)) * 100;
      }
      const juicePts = impDeltaPct * 2.2;

      let worseUnits = 0;
      let linePts = 0;
      if (origParts.num != null && curParts.num != null) {
        if (origParts.kind === "spread" && curParts.kind === "spread") {
          worseUnits = origParts.num - curParts.num;
          linePts = worseUnits * 6.0;
        } else if (origParts.kind === "total" && curParts.kind === "total" && origParts.dir === curParts.dir) {
          worseUnits = origParts.dir === "Over" ? (curParts.num - origParts.num) : (origParts.num - curParts.num);
          const spU = normalizeSport(ref.sport || "").toUpperCase();
          const isLowTot = spU === "NHL" || spU === "EPL" || spU === "UCL" || spU === "UEL" || spU === "LALIGA" || spU === "SERIEA" || spU === "BUNDESLIGA" || spU === "LIGUE1" || origParts.num <= 10;
          linePts = worseUnits * (isLowTot ? 10.0 : 6.0);
        } else if (origParts.kind === "prop" && curParts.kind === "prop" && origParts.dir === curParts.dir) {
          worseUnits = origParts.dir === "Over" ? (curParts.num - origParts.num) : (origParts.num - curParts.num);
          linePts = worseUnits * (origParts.num <= 5.5 ? 8.0 : 4.0);
        }
      }

      const rawDelta = -(juicePts + linePts);
      const cappedDelta = Math.min(4.0, rawDelta);
      const adjConf = Math.max(25, Math.min(99, Math.round(origConf + cappedDelta)));
      return {
        origConf: Math.round(origConf),
        adjConf,
        deltaConf: adjConf - Math.round(origConf),
        impDeltaPct: Math.round(impDeltaPct * 10) / 10,
        worseUnits: Math.round(worseUnits * 10) / 10,
        isPass: adjConf < 78,
        movedWorse: adjConf < Math.round(origConf),
      };
    }

    function onManualConfChange() {
      window.__activeCuratedRef = null;
      updatePayoutPreview();
    }

    let lastRecommendedKellyStake = 0;
    function computeManualHalfKelly(oddsNum, confPct, selText, sportText) {
      const data = currentData || {};
      const settledBr = Math.max(0, Number(data.bankroll || 0));
      const pendList = data.pending_tickets || [];
      const pendingTot = pendList.reduce((acc, t) => acc + Number(t.stake || 0), 0);
      const availCash = Math.max(0, Math.round((settledBr - pendingTot) * 100) / 100);
      const eqPts = data.equity_curve || [];
      const peakBr = Math.max(100, settledBr, ...eqPts.map(pt => Number(pt.bankroll || 0)));
      const isDrawdown = (settledBr < 75) || (peakBr > 0 && ((peakBr - settledBr) / peakBr) > 0.20);
      const baseSinglePct = isDrawdown ? 0.10 : 0.15;
      const baseUnit = Math.max(0.01, settledBr * 0.05);
      const minStake = settledBr < 25 ? 0.50 : (settledBr < 50 ? 1.00 : 2.00);
      const stakeStep = settledBr < 25 ? 0.25 : 0.50;
      const b = oddsNum > 0 ? oddsNum / 100 : 100 / Math.max(1, Math.abs(oddsNum));
      const cp = Math.max(70, Math.min(99, Number(confPct || 82)));
      const pWin = 0.55 + ((cp - 70) / 29) * 0.08;
      const fullKelly = b > 0 ? Math.max(0, (pWin * b - (1 - pWin)) / b) : 0;
      const spU = normalizeSport(sportText || "").toUpperCase();
      const isMl = /\b(ml|moneyline|to\s+win)\b/i.test(String(selText || "")) && !/\b(over|under)\s+\d/i.test(String(selText || ""));
      const isHighVar = (spU === "NHL" || spU === "EPL" || spU === "UCL" || spU === "UEL" || spU === "LALIGA" || spU === "SERIEA" || spU === "BUNDESLIGA" || spU === "LIGUE1");
      const kMult = isHighVar ? 0.30 : (isMl ? 0.50 : 0.35);
      const singlePct = isHighVar ? Math.min(baseSinglePct, isDrawdown ? 0.06 : 0.08) : baseSinglePct;
      const kellyF = fullKelly * kMult;
      let rawStake = Math.min(settledBr * singlePct, settledBr * kellyF, availCash);
      if (settledBr < 1000 && b > 0) {
        const toGoal = (1000 - settledBr) / b;
        if (rawStake > toGoal) rawStake = toGoal;
      }
      const candStake = rawStake > 0 ? Math.round((Math.round(rawStake / stakeStep) * stakeStep) * 100) / 100 : 0;
      const roundedStake = candStake >= minStake ? candStake : 0;
      const units = roundedStake > 0 ? Math.round((roundedStake / baseUnit) * 10) / 10 : 0;
      return {
        stake: roundedStake,
        minStake,
        units,
        availCash,
        isDrawdown,
        singleCapPct: Math.round(singlePct * 100),
        pWinPct: Math.round(pWin * 1000) / 10,
        kellyPct: Math.round(kellyF * 1000) / 10,
      };
    }

    function applyKellyRecommendedStake() {
      if (lastRecommendedKellyStake >= 0.50) {
        document.getElementById("f-stake").value = lastRecommendedKellyStake.toFixed(2);
        updatePayoutPreview();
      }
    }

    function updatePayoutPreview() {
      const odds = parseInt(String(getOddsValue("f") || "").replace(/\+/g, ""), 10);
      const stake = parseFloat(document.getElementById("f-stake").value || "0");
      let payout = 0;
      if (!isNaN(odds) && odds !== 0 && !isNaN(stake) && stake > 0) {
        payout = odds > 0 ? stake * (1 + odds / 100) : stake * (1 + 100 / Math.abs(odds));
      }
      document.getElementById("f-payout-preview").textContent = fmtMoney(payout);

      // Live Hard Rock Bet Edge Verifier + Half-Kelly Stake Recommendation
      const confEl = document.getElementById("f-conf");
      const recEl = document.getElementById("f-kelly-rec");
      const metaEl = document.getElementById("f-kelly-meta");
      const applyBtn = document.getElementById("f-kelly-apply-btn");
      const warnEl = document.getElementById("f-odds-warn");
      const selTxt = (document.getElementById("f-sel") && document.getElementById("f-sel").value) || "";
      const spTxt = (document.getElementById("f-sport") && document.getElementById("f-sport").value) || "";
      const edgeCheck = window.__activeCuratedRef
        ? evaluateHardRockEdgeShift(window.__activeCuratedRef, selTxt, odds)
        : null;

      if (recEl && !isNaN(odds) && odds !== 0) {
        const confVal = edgeCheck ? edgeCheck.adjConf : (confEl ? parseInt(confEl.value || "82", 10) : 82);
        if (edgeCheck && edgeCheck.isPass) {
          lastRecommendedKellyStake = 0;
          recEl.textContent = `⛔ EDGE GONE ON HRB (Adj ${edgeCheck.adjConf}% < 78%) — PASS`;
          recEl.style.color = "#f87171";
          if (applyBtn) applyBtn.style.display = "none";
          if (metaEl) {
            metaEl.textContent = `Orig ${edgeCheck.origConf}% → Adj ${edgeCheck.adjConf}% (${edgeCheck.deltaConf}%) • Degraded below 78% Tier 2 floor on Hard Rock Bet`;
          }
        } else {
          const hk = computeManualHalfKelly(odds, confVal, selTxt, spTxt);
          lastRecommendedKellyStake = hk.stake;
          if (hk.stake >= hk.minStake) {
            if (edgeCheck && edgeCheck.movedWorse) {
              recEl.textContent = `⚠️ Tighter on HRB (Adj ${edgeCheck.adjConf}%) — Rec ${fmtMoney(hk.stake)} (${hk.units.toFixed(1)}U)`;
              recEl.style.color = "#fbbf24";
            } else if (edgeCheck) {
              recEl.textContent = `✅ HRB Verified (Adj ${edgeCheck.adjConf}%) — Rec ${fmtMoney(hk.stake)} (${hk.units.toFixed(1)}U)`;
              recEl.style.color = "#34d399";
            } else {
              recEl.textContent = `Rec: ${fmtMoney(hk.stake)} (${hk.units.toFixed(1)}U)`;
              recEl.style.color = "#34d399";
            }
            if (applyBtn) applyBtn.style.display = "inline-block";
          } else {
            recEl.textContent = `Rec: Pass (<${fmtMoney(hk.minStake)} min edge or cash cap)`;
            recEl.style.color = "#fbbf24";
            if (applyBtn) applyBtn.style.display = "none";
          }
          if (metaEl) {
            const shiftPrefix = edgeCheck
              ? `HRB Adj ${edgeCheck.adjConf}% (Orig ${edgeCheck.origConf}%) • `
              : "";
            metaEl.textContent = `${shiftPrefix}Est. Win ${hk.pWinPct}% • Half-Kelly ${hk.kellyPct}% • Cap ${hk.singleCapPct}%${hk.isDrawdown ? " (Drawdown Brake)" : ""} • Free Cash ${fmtMoney(hk.availCash)}`;
          }
        }
      }

      // Live Edge-Gone, Odds Cap & Cash Guardrail Warning
      if (warnEl) {
        const warns = [];
        if (edgeCheck && edgeCheck.isPass) {
          warns.push(`⛔ EDGE GONE ON HARD ROCK — PASS: Line/odds shift dropped confidence from ${edgeCheck.origConf}% to ${edgeCheck.adjConf}% (<78% floor).`);
        }
        if (!isNaN(odds) && odds !== 0 && (odds < -155 || odds > 130)) {
          warns.push(`Odds (${odds > 0 ? "+" + odds : odds}) are outside the system -155 to +130 sweet-spot cap.`);
        }
        const availCash = currentData ? Number(currentData.available_cash || 0) : null;
        if (availCash !== null && !isNaN(stake) && stake > availCash + 0.01) {
          warns.push(`Stake (${fmtMoney(stake)}) exceeds current free cash (${fmtMoney(availCash)}).`);
        }
        if (warns.length > 0) {
          warnEl.textContent = warns.join(" ");
          warnEl.style.display = "block";
        } else {
          warnEl.style.display = "none";
        }
      }
    }

    function normalizeSport(sport) {
      const s = String(sport || "").trim();
      const u = s.toUpperCase();
      if (u === "CBB" || u === "NCAAB" || u === "NCAAM" || u === "MEN'S COLLEGE BASKETBALL" || u === "COLLEGE BASKETBALL") {
        return "NCAAM";
      }
      if (u === "LALIGA" || u === "LA LIGA" || u === "LA_LIGA" || u === "SPANISH LA LIGA" || u === "ESP.1") {
        return "LALIGA";
      }
      if (u === "SERIEA" || u === "SERIE A" || u === "SERIE_A" || u === "ITALIAN SERIE A" || u === "ITA.1") {
        return "SERIEA";
      }
      if (u === "BUNDESLIGA" || u === "GERMAN BUNDESLIGA" || u === "GER.1") {
        return "BUNDESLIGA";
      }
      if (u === "LIGUE1" || u === "LIGUE 1" || u === "LIGUE_1" || u === "FRENCH LIGUE 1" || u === "FRA.1") {
        return "LIGUE1";
      }
      if (u === "UEL" || u === "EUROPA LEAGUE" || u === "UEFA EUROPA LEAGUE" || u === "UEFA.EUROPA") {
        return "UEL";
      }
      if (u === "UCL" || u === "CHAMPIONS LEAGUE" || u === "UEFA CHAMPIONS LEAGUE") {
        return "UCL";
      }
      return s;
    }

    function parseTitleFallback(title) {
      let sport = "CFB", gameTime = "", rest = String(title || "").replace(/\s*\[MARQUEE\]\s*/gi, " ").trim();
      const bm = rest.match(/^\[([^\]]+)\]\s*(.*)$/);
      if (bm) {
        rest = bm[2].trim();
        const parts = bm[1].split(/[—–•-]/).map(s => s.trim()).filter(Boolean);
        if (parts.length >= 2) { gameTime = parts[0]; sport = parts[parts.length - 1].toUpperCase(); }
        else if (parts.length === 1) {
          if (/\b(?:AM|PM|EST|EDT|CST|PST)\b/i.test(parts[0]) || /\d:\d{2}/.test(parts[0])) {
            gameTime = parts[0];
          } else {
            sport = parts[0].toUpperCase();
          }
        }
      }
      let betSeg = rest;
      let matchupHdr = "";
      const smStream = rest.match(/^(?:(\d{1,2}:\d{2}\s*[AP]M(?:\s*[A-Z]{2,4})?)\s*)?[•·]\s*([^—]+?)\s*\(([A-Za-z0-9/ ]{2,10})\)\s*[—–]\s*(.+)$/i);
      if (smStream) {
        if (smStream[1] && !gameTime) gameTime = smStream[1].trim();
        matchupHdr = smStream[2].trim();
        sport = smStream[3].trim().toUpperCase();
        betSeg = smStream[4].trim();
      }
      const om = betSeg.match(/\(([+-]\d{3,4})\)/) || betSeg.match(/\s([+-]\d{3,4})(?:\s|$|—|–)/);
      const sm = betSeg.match(/\$(\d+(?:\.\d{1,2})?)/) || rest.match(/\$(\d+(?:\.\d{1,2})?)/);
      let pick = om ? betSeg.slice(0, om.index).trim() : betSeg.split("—")[0].trim();
      if (matchupHdr && /^(?:over|under)\s+\d+(?:\.\d+)?\b/i.test(pick)) {
        pick = `${matchupHdr} — ${pick}`;
      }
      if (gameTime && pick && !pick.includes(gameTime)) pick += ` (${gameTime})`;
      return {
        sport: normalizeSport(sport),
        selection: pick,
        odds: om ? parseInt(om[1], 10) : -110,
        stake: sm ? parseFloat(sm[1]) : 0,
      };
    }

    function normalizeSelForMatch(text) {
      return String(text || "")
        .replace(/[øØ]/g, "o")
        .replace(/[æÆ]/g, "ae")
        .replace(/ß/g, "ss")
        .normalize("NFD")
        .replace(/[\u0300-\u036f]/g, "")
        .toLowerCase()
        .replace(/[^a-z0-9\s]/g, " ")
        .replace(/\s+/g, " ")
        .trim();
    }

    function extractSelectionCore(text) {
      let s = String(text || "").replace(/\s*\[MARQUEE\]\s*/gi, " ").trim();
      s = s.replace(/^\d+\.\s*/, "").replace(/\*/g, "").trim();
      s = s.replace(/^\[[^\]]+\]\s*/, "").trim();
      const smStream = s.match(/^(?:(?:\d{1,2}:\d{2}\s*[AP]M(?:\s*[A-Z]{2,4})?)\s*)?[•·]\s*[^—]+?\([A-Za-z0-9/ ]{2,10}\)\s*[—–]\s*(.+)$/i);
      if (smStream) s = smStream[1].trim();
      const core = s.split(/(\s+[+-]\d|\s+ml\b|\s+over\b|\s+under\b|\s+to\s+win\b|\s+1h\b|\s+first\s+half\b|\(|—)/i)[0];
      return normalizeSelForMatch(core);
    }

    function expandPlayMatchCandidates(play, fb) {
      const title = String((play && play.title) || "");
      const sel = String((play && play.selection) || (fb && fb.selection) || "");
      const core = extractSelectionCore(sel || title);
      const cands = [];
      if (core && core.length >= 2) cands.push(core);

      // Expand 2-4 char abbreviations (LAR, SJ, OTT, MIN, COL, PHI, CHI) against matchup header "Away @ Home"
      if (core && !core.includes(" ") && core.length >= 2 && core.length <= 4) {
        let mHdr = /[—–]/.test(title) ? title.split(/[—–]/)[0] : "";
        mHdr = mHdr
          .replace(/^\[[^\]]+\]\s*/, "")
          .replace(/^\d{1,2}:\d{2}\s*[AP]M(?:\s*EST)?\s*[•·]?\s*/i, "")
          .replace(/\s*\([A-Za-z0-9/ ]{2,10}\)\s*$/, "")
          .trim();
        const teams = mHdr.split(/\s+@\s+|\s+vs\.?\s+/i).map(x => x.trim()).filter(Boolean);
        if (teams.length === 2) {
          const abbrScore = (abbr, teamName) => {
            const tn = normalizeSelForMatch(teamName);
            const words = tn.split(" ").filter(Boolean);
            if (!words.length) return 0;
            const initialsAll = words.map(w => w[0]).join("");
            const initialsFirst2 = words.slice(0, 2).map(w => w[0]).join("");
            if (abbr === initialsAll || abbr === initialsFirst2) return 100;
            if (words[0].startsWith(abbr)) return 85;
            if (words.length >= 2 && (words[0][0] + words[1].slice(0, abbr.length - 1)) === abbr) return 75;
            const joined = words.join("");
            if (joined.startsWith(abbr[0])) {
              let pos = 0;
              for (const ch of abbr) {
                const idx = joined.indexOf(ch, pos);
                if (idx === -1) return 0;
                pos = idx + 1;
              }
              return 60;
            }
            return 0;
          };
          const s0 = abbrScore(core, teams[0]);
          const s1 = abbrScore(core, teams[1]);
          const matchedTeam = (s0 > s1 && s0 >= 60) ? teams[0] : ((s1 > s0 && s1 >= 60) ? teams[1] : "");
          if (matchedTeam) {
            const tn = normalizeSelForMatch(matchedTeam);
            const words = tn.split(" ").filter(Boolean);
            cands.push(tn);
            if (words.length >= 2 && words[words.length - 1].length >= 4) cands.push(words[words.length - 1]);
            if (words.length >= 2 && words[0].length >= 4) cands.push(words[0]);
          }
        }
      }
      return Array.from(new Set(cands.filter(c => c.length >= 2)));
    }

    function findMatchingTicketForPlay(ticketList, play) {
      if (!Array.isArray(ticketList) || ticketList.length === 0 || !play) return null;
      const fb = parseTitleFallback(play.title);
      const pSport = normalizeSport(play.sport || fb.sport || "").toUpperCase();
      const cands = expandPlayMatchCandidates(play, fb);
      if (cands.length === 0) return null;
      const candRegexes = cands.map(c => new RegExp("\\b" + c.replace(/[.*+?^${}()|[\]\\]/g, "\\$&") + "\\b"));
      return ticketList.find(t => {
        const tSport = normalizeSport((t && t.sport) || "").toUpperCase();
        if (
          pSport && tSport &&
          pSport !== "MULTI-SPORT" && pSport !== "OTHER" &&
          tSport !== "MULTI-SPORT" && tSport !== "OTHER" &&
          pSport !== tSport
        ) {
          return false;
        }
        const normSel = normalizeSelForMatch(t && t.selections);
        if (!normSel) return false;
        return candRegexes.some(re => re.test(normSel));
      }) || null;
    }

    function peakOverlapRiskMs(intervals, s, e) {
      const pts = [s];
      for (const iv of intervals) {
        if (iv.start < e && iv.end > s && iv.start >= s && iv.start < e) {
          pts.push(iv.start);
        }
      }
      let best = 0;
      for (const t of pts) {
        let sum = 0;
        for (const iv of intervals) {
          if (iv.start <= t && t < iv.end) sum += iv.stake;
        }
        if (sum > best) best = sum;
      }
      return best;
    }

    function computeSmartCuratedWagers(curatedPlays, pendingTickets, data) {
      if (!Array.isArray(curatedPlays) || curatedPlays.length === 0) return;
      const settledBr = Number((data && data.bankroll) || 0);
      if (settledBr <= 0) return;

      const pendList = pendingTickets || (data && data.pending_tickets) || [];
      const todayList = (data && data.today_stats && data.today_stats.tickets) || [];
      const pendingTot = pendList.reduce((acc, t) => acc + Number(t.stake || 0), 0);
      const availCash = Math.max(0, Math.round((settledBr - pendingTot) * 100) / 100);
      const eqPts = (data && data.equity_curve) || [];
      const peakBr = Math.max(100, settledBr, ...eqPts.map(pt => Number(pt.bankroll || 0)));
      const isDrawdown = (settledBr < 75) || (peakBr > 0 && ((peakBr - settledBr) / peakBr) > 0.20);
      const baseSinglePct = isDrawdown ? 0.10 : 0.15;
      const maxConcPct = isDrawdown ? 0.35 : 0.50;
      const baseUnit = Math.max(0.01, settledBr * 0.05);
      const minStake = settledBr < 25 ? 0.50 : (settledBr < 50 ? 1.00 : 2.00);
      const stakeStep = settledBr < 25 ? 0.25 : 0.50;
      const dateStr = (data && (data.curated_date || data.today)) || "";

      // Build active pending intervals & anticipated blowout win pool (used for suggested wagers ONLY — never alters displayed bankroll)
      const baseIntervals = [];
      const anticipatedWins = [];
      pendList.forEach(t => {
        const st = Number(t.stake || 0);
        if (st <= 0) return;
        const durMs = getSportDurationMinutes(t.sport, t.selections) * 60000;
        const pEnd = t.__estFinishMs || estimateTicketFinishMs(t);
        const pStart = t.__startMs || (pEnd - durMs);
        const isFinal = t.__espnState === "post";
        if (!isFinal) {
          baseIntervals.push({ start: pStart, end: pEnd, stake: st, label: t.bet_id || "Pending" });
        }
        if (t.__anticipatedWin) {
          const payout = Number(t.payout || 0);
          const profit = Math.max(0, payout - st);
          anticipatedWins.push({
            bet_id: t.bet_id,
            endMs: isFinal ? 0 : pEnd,
            payout: payout,
            profit: profit,
            reason: t.__anticipatedReason || "Lock",
          });
        }
      });

      const remaining = [];
      curatedPlays.forEach(p => {
        const title = String(p.title || "");
        const isPass = Boolean(p.is_pass) || title.includes("⛔") || /\bPASS\b/.test(title) || /NO GOOD PLAY/i.test(title);
        if (isPass) {
          p.status = "pass";
          return;
        }
        const fb = parseTitleFallback(title);
        const matchPend = findMatchingTicketForPlay(pendList, p);
        const matchSettled = !matchPend ? findMatchingTicketForPlay(todayList, p) : null;

        delete p.recalculated_stake;
        if (matchPend) {
          p.status = "pending";
          p.pending_bet_id = matchPend.bet_id;
          delete p.settled_bet_id;
          delete p.settled_result;
          delete p.settled_pl;
          p.stake = Number(matchPend.stake || p.stake || 0);
          p.units = Math.round((p.stake / baseUnit) * 10) / 10;
          return;
        }
        if (matchSettled) {
          p.status = "settled";
          p.settled_bet_id = matchSettled.bet_id;
          p.settled_result = matchSettled.result;
          p.settled_pl = Number(matchSettled.net_pl || 0);
          delete p.pending_bet_id;
          return;
        }

        delete p.pending_bet_id;
        delete p.settled_bet_id;
        delete p.settled_result;
        delete p.settled_pl;
        p.status = "remaining";
        if (isCuratedPlayStarted(p, dateStr)) return;

        const oddsVal = Number(p.odds != null ? p.odds : (fb.odds != null ? fb.odds : -110));
        const b = oddsVal > 0 ? oddsVal / 100 : 100 / Math.max(1, Math.abs(oddsVal));
        const cp = Number(p.confidence_pct != null ? p.confidence_pct : 74);
        const pWin = 0.55 + (Math.max(0, Math.min(99, cp) - 70) / 29) * 0.08;
        const fullKellyF = b > 0 ? Math.max(0, (pWin * b - (1 - pWin)) / b) : 0;
        const spU = normalizeSport(p.sport || fb.sport || "").toUpperCase();
        const selTxt = String(p.selection || fb.selection || title);
        const isMl = /\b(ml|moneyline|to\s+win)\b/i.test(selTxt) && !/\b(over|under)\s+\d/i.test(selTxt);
        const isHighVar = (spU === "NHL" || spU === "EPL" || spU === "UCL" || spU === "UEL" || spU === "LALIGA" || spU === "SERIEA" || spU === "BUNDESLIGA" || spU === "LIGUE1");
        const kMult = isHighVar ? 0.30 : (isMl ? 0.50 : 0.35);
        const mktTag = isHighVar ? `${spU} 0.30x` : (isMl ? "ML 0.50x" : "Spread/Prop 0.35x");
        const singlePct = isHighVar ? Math.min(baseSinglePct, isDrawdown ? 0.06 : 0.08) : baseSinglePct;
        const kellyF = fullKellyF * kMult;
        const sMs = estimateCuratedStartMs(p, dateStr);
        const eMs = sMs + getSportDurationMinutes(p.sport || fb.sport, selTxt) * 60000;

        // Anticipate locked-in blowout payouts ONLY for games finishing before this game's tipoff (+15m buffer)
        const relAnt = anticipatedWins.filter(aw => aw.endMs <= sMs + 15 * 60000);
        const antProfit = relAnt.reduce((acc, a) => acc + a.profit, 0);
        const antPayout = relAnt.reduce((acc, a) => acc + a.payout, 0);
        const effBr = settledBr + antProfit;
        const effMaxSingle = effBr * singlePct;
        const effMaxConc = effBr * maxConcPct;

        let rawTarget = Math.min(effMaxSingle, effBr * kellyF);
        let goalBrake = false;
        if (effBr < 1000 && b > 0) {
          const toGoal = (1000 - effBr) / b;
          if (rawTarget > toGoal) {
            rawTarget = toGoal;
            goalBrake = true;
          }
        }

        remaining.push({
          p, title, fb, oddsVal, b, cp, pWin, kellyF, fullKellyF, kMult, mktTag, singlePct, sMs, eMs,
          effBr, effMaxSingle, effMaxConc, rawTarget, goalBrake,
          antIds: relAnt.map(a => a.bet_id),
          antProfit: Math.round(antProfit * 100) / 100,
          antPayout: Math.round(antPayout * 100) / 100,
        });
      });

      // Priority-ordered allocation: highest Half-Kelly edge reserves concurrent room first (Lookahead Cash Reservation)
      const allocated = baseIntervals.slice();
      const sortedPriority = remaining.slice().sort((a, b) => (b.kellyF - a.kellyF) || (a.sMs - b.sMs));
      for (const it of sortedPriority) {
        const pk = peakOverlapRiskMs(allocated, it.sMs, it.eMs);
        const room = Math.max(0, it.effMaxConc - pk);
        const rawAllowed = Math.min(it.rawTarget, it.effMaxSingle, room);
        const candStake = rawAllowed > 0 ? Math.round((Math.round(rawAllowed / stakeStep) * stakeStep) * 100) / 100 : 0;
        const finalStake = candStake >= minStake ? candStake : 0;
        it.finalStake = finalStake;
        if (finalStake > 0) {
          allocated.push({ start: it.sMs, end: it.eMs, stake: finalStake, label: it.p.__key || "play" });
        }
      }

      // Post-pass to compute exact final peak concurrent exposure & breakdown for every card
      for (const it of remaining) {
        const p = it.p;
        const finalStake = it.finalStake || 0;
        const peakAfter = peakOverlapRiskMs(allocated, it.sMs, it.eMs);
        const overlapCount = allocated.filter(iv => iv.start < it.eMs && iv.end > it.sMs && iv.label !== (p.__key || "play")).length;
        const units = finalStake > 0 ? Math.round((finalStake / baseUnit) * 10) / 10 : 0;
        const expCash = availCash + it.antPayout;
        let cashNowNote = "";
        if (finalStake > availCash + 0.01) {
          if (it.antPayout > 0 && finalStake <= expCash + 0.01) {
            cashNowNote = `Ready after ${it.antIds.join(", ")} settles (${fmtMoney(availCash)} free now)`;
          } else {
            cashNowNote = `${fmtMoney(availCash)} cash free now (rest frees as earlier games settle)`;
          }
        }
        p.stake = finalStake;
        p.units = units;
        p.wager_pct = Math.round((finalStake / it.effBr) * 1000) / 10;
        p.stake_adjusted = false;
        const candTarget = it.rawTarget > 0 ? Math.round((Math.round(it.rawTarget / stakeStep) * stakeStep) * 100) / 100 : 0;
        p.__wagerBreakdown = {
          unitSize: Math.round(baseUnit * 100) / 100,
          units,
          minStake,
          effBr: Math.round(it.effBr * 100) / 100,
          probPct: Math.round(it.pWin * 1000) / 10,
          kellyPct: Math.round(it.kellyF * 1000) / 10,
          mktTag: it.mktTag,
          oddsVal: it.oddsVal,
          peakConcPct: Math.round((peakAfter / it.effBr) * 1000) / 10,
          maxConcPct: Math.round(maxConcPct * 100),
          maxSinglePct: Math.round(it.singlePct * 100),
          overlapCount,
          isDrawdown,
          goalBrake: it.goalBrake,
          antIds: it.antIds,
          antProfit: it.antProfit,
          cashNowNote,
          cappedByOverlap: finalStake === 0 && candTarget >= minStake,
          lowEdgePass: finalStake === 0 && candTarget < minStake,
        };
      }
    }

    function adjustCuratedPlaysClientSide(data) {
      if (!data || !Array.isArray(data.curated_plays)) return;
      computeSmartCuratedWagers(data.curated_plays, data.pending_tickets, data);
    }

    function openLogModal(prefillPlay) {
      if (!isLiveConfigured()) {
        openSettingsModal();
        showToast("Set up Live Sync once to log bets directly in 1 tap.");
        return;
      }
      switchLogTab("form");
      populateOddsDropdowns();
      populateLineDropdown();
      if (prefillPlay) {
        const fb = parseTitleFallback(prefillPlay.title);
        const rawSport = (prefillPlay.sport && prefillPlay.sport !== "CFB") ? prefillPlay.sport : (fb.sport || prefillPlay.sport);
        const sport = normalizeSport(rawSport);
        const rawSel = prefillPlay.selection || "";
        let sel = (rawSel && !/^[•·].*[—–]/.test(rawSel)) ? rawSel : (fb.selection || rawSel);
        // Ensure Game Totals include "Away @ Home — " so line stepping & ESPN settlement are always unambiguous
        if (/^(?:over|under)\s+\d+(?:\.\d+)?\b/i.test(sel) && prefillPlay.title) {
          const mMatch = String(prefillPlay.title).match(/[•·]\s*([^•·—–()]+@\s*[^•·—–()]+?)\s*(?:\([^)]+\))?(?:\s*\[[^\]]+\])*\s*[—–]/);
          if (mMatch && mMatch[1]) {
            sel = `${mMatch[1].trim()} — ${sel}`;
          }
        }
        const odds = prefillPlay.odds != null ? prefillPlay.odds : fb.odds;
        const stake = (prefillPlay.stake && prefillPlay.stake > 0) ? prefillPlay.stake : (fb.stake || (currentData && currentData.available_cash ? Math.min(currentData.available_cash, 10) : 5));
        document.getElementById("log-modal-title").textContent = "Confirm Curated Bet";
        const spEl = document.getElementById("f-sport");
        if ([...spEl.options].some(o => o.value === sport)) spEl.value = sport;
        document.getElementById("f-type").value = "Straight";
        document.getElementById("f-sel").value = sel;
        setOddsValue("f", odds);
        document.getElementById("f-stake").value = Number(stake).toFixed(2);
        const confEl = document.getElementById("f-conf");
        const origConfNum = prefillPlay.confidence_pct != null ? Number(prefillPlay.confidence_pct) : 82;
        if (confEl && prefillPlay.confidence_pct != null) {
          const targetC = origConfNum;
          const opts = [...confEl.options].map(o => Number(o.value));
          let bestOpt = opts[0];
          opts.forEach(v => { if (Math.abs(v - targetC) < Math.abs(bestOpt - targetC)) bestOpt = v; });
          confEl.value = String(bestOpt);
        }
        window.__activeCuratedRef = {
          origOdds: parseInt(String(odds || "").replace(/\+/g, ""), 10),
          origParts: parseSelectionParts(sel),
          origConf: origConfNum,
          origSel: sel,
          sport,
        };
      } else {
        window.__activeCuratedRef = null;
        document.getElementById("log-modal-title").textContent = "Log Placed Bet";
        document.getElementById("f-sel").value = "";
        setOddsValue("f", "-110");
        document.getElementById("f-stake").value = "";
        const confEl = document.getElementById("f-conf");
        if (confEl) confEl.value = "82";
      }
      syncLineControlsFromSel();
      updatePayoutPreview();
      openModal("log-modal");
    }

    async function submitLogBet() {
      const btn = document.getElementById("f-submit-btn");
      const sport = normalizeSport(document.getElementById("f-sport").value);
      const bet_type = document.getElementById("f-type").value;
      const selections = document.getElementById("f-sel").value.trim();
      const odds = getOddsValue("f");
      const stake = parseFloat(document.getElementById("f-stake").value);
      if (!selections || !stake || stake <= 0) {
        showToast("Enter a selection and valid stake.");
        return;
      }
      if (!odds || isNaN(parseInt(odds.replace(/\+/g, ""), 10))) {
        showToast("Select or enter valid American odds (e.g. -110).");
        return;
      }
      btn.disabled = true;
      btn.textContent = "Logging...";
      try {
        const res = await postLiveApi({ action: "log_bet", sport, bet_type, selections, odds, stake });
        if (res.dashboard) render(res.dashboard);
        closeModal("log-modal");
        showToast(`Logged ${res.bet_id || "bet"} straight to Sheet.`);
      } catch (e) {
        showToast("Error: " + e.message);
      } finally {
        btn.disabled = false;
        btn.textContent = "Confirm & Log Bet";
      }
    }

    async function quickLogCuratedPlay(globalIdx, btnEl) {
      const play = (window.__curatedPlays || [])[globalIdx];
      if (!play) return;
      if (!isLiveConfigured()) {
        openSettingsModal();
        showToast("Set up Live Sync once to log bets directly in 1 tap.");
        return;
      }
      const fb = parseTitleFallback(play.title);
      const rawSport = (play.sport && play.sport !== "CFB") ? play.sport : (fb.sport || play.sport);
      const sport = normalizeSport(rawSport || "NBA");
      const rawSel = play.selection || "";
      let sel = (rawSel && !/^[•·].*[—–]/.test(rawSel)) ? rawSel : (fb.selection || rawSel);
      // Ensure Game Totals include "Away @ Home — " so ESPN settlement is always unambiguous
      if (/^(?:over|under)\s+\d+(?:\.\d+)?\b/i.test(sel) && play.title) {
        const mMatch = String(play.title).match(/[•·]\s*([^•·—–()]+@\s*[^•·—–()]+?)\s*(?:\([^)]+\))?(?:\s*\[[^\]]+\])*\s*[—–]/);
        if (mMatch && mMatch[1]) {
          sel = `${mMatch[1].trim()} — ${sel}`;
        }
      }
      const selections = stripEmojis(sel);
      const oddsNum = Number(play.odds != null ? play.odds : (fb.odds != null ? fb.odds : -110));
      const odds = oddsNum > 0 ? `+${oddsNum}` : `${oddsNum}`;
      const stake = Number(play.stake || 0);
      if (!selections || stake < 0.50) {
        openLogModal(play);
        return;
      }
      const origTxt = btnEl ? btnEl.textContent : "";
      if (btnEl) {
        btnEl.disabled = true;
        btnEl.textContent = "Logging...";
      }
      try {
        const res = await postLiveApi({ action: "log_bet", sport, bet_type: "Straight", selections, odds, stake });
        if (res.dashboard) render(res.dashboard);
        showToast(`Quick-logged ${res.bet_id || "bet"} (${fmtMoney(stake)} @ ${odds}) to Sheet.`);
      } catch (e) {
        showToast("Error: " + e.message);
        if (btnEl) {
          btnEl.disabled = false;
          btnEl.textContent = origTxt;
        }
      }
    }

    function fileToBase64(file) {
      return new Promise((resolve, reject) => {
        const reader = new FileReader();
        reader.onload = () => resolve(String(reader.result || ""));
        reader.onerror = reject;
        reader.readAsDataURL(file);
      });
    }

    async function submitScreenshot() {
      const fileInput = document.getElementById("s-file");
      const caption = document.getElementById("s-caption").value.trim();
      const file = fileInput.files && fileInput.files[0];
      if (!file && !caption) {
        showToast("Pick a screenshot or enter a text note.");
        return;
      }
      const btn = document.getElementById("s-submit-btn");
      btn.disabled = true;
      btn.textContent = "Parsing...";
      try {
        let image_base64 = "";
        let mime_type = "image/jpeg";
        if (file) {
          image_base64 = await fileToBase64(file);
          mime_type = file.type || "image/jpeg";
        }
        const res = await postLiveApi({ action: "log_screenshot", image_base64, mime_type, caption });
        if (res.dashboard) render(res.dashboard);
        fileInput.value = "";
        document.getElementById("s-caption").value = "";
        closeModal("log-modal");
        showToast("Screenshot parsed and logged.");
      } catch (e) {
        showToast("Error: " + e.message, 4500);
      } finally {
        btn.disabled = false;
        btn.textContent = "Parse & Log";
      }
    }

    function openEditModal(ticket) {
      if (!isLiveConfigured()) {
        openSettingsModal();
        showToast("Connect Live Sync once to edit or cash out tickets.");
        return;
      }
      document.getElementById("edit-modal-title").textContent = `Manage ${ticket.bet_id}`;
      document.getElementById("e-row").value = ticket.row_index || "";
      document.getElementById("e-betid").value = ticket.bet_id || "";
      document.getElementById("e-sport").value = normalizeSport(ticket.sport || "");
      document.getElementById("e-result").value = "Pending";
      document.getElementById("e-sel").value = ticket.selections || "";
      setOddsValue("e", ticket.odds || "-110");
      document.getElementById("e-stake").value = ticket.stake != null ? Number(ticket.stake).toFixed(2) : "";
      document.getElementById("e-cashout-ret").value = "";
      openModal("edit-modal");
    }

    async function submitEditBet() {
      const btn = document.getElementById("e-save-btn");
      btn.disabled = true;
      btn.textContent = "Saving...";
      try {
        const res = await postLiveApi({
          action: "edit_bet",
          row_index: document.getElementById("e-row").value || null,
          bet_id: document.getElementById("e-betid").value,
          sport: normalizeSport(document.getElementById("e-sport").value),
          result: document.getElementById("e-result").value,
          selections: document.getElementById("e-sel").value.trim(),
          odds: getOddsValue("e"),
          stake: document.getElementById("e-stake").value,
        });
        if (res.dashboard) render(res.dashboard);
        closeModal("edit-modal");
        showToast("Ticket updated in Sheet.");
      } catch (e) {
        showToast("Error: " + e.message);
      } finally {
        btn.disabled = false;
        btn.textContent = "Save Changes";
      }
    }

    async function submitCashout(isFullRefund) {
      const betId = document.getElementById("e-betid").value;
      const rowIndex = document.getElementById("e-row").value || null;
      const retVal = document.getElementById("e-cashout-ret").value;
      if (!isFullRefund && (retVal === "" || isNaN(parseFloat(retVal)))) {
        showToast("Enter the cashout return dollar amount.");
        return;
      }
      const btn = document.getElementById(isFullRefund ? "e-void-btn" : "e-partial-btn");
      btn.disabled = true;
      try {
        const res = await postLiveApi({
          action: "cashout_bet",
          bet_id: betId,
          row_index: rowIndex,
          is_full_refund: isFullRefund,
          cashout_return: isFullRefund ? null : parseFloat(retVal),
        });
        if (res.dashboard) render(res.dashboard);
        closeModal("edit-modal");
        showToast(isFullRefund ? `Removed ${betId} (full refund)` : `Cashed out ${betId}`);
      } catch (e) {
        showToast("Error: " + e.message);
      } finally {
        btn.disabled = false;
      }
    }

    function renderGradedModal(which) {
      which = which || "all";
      window.__activeGradedTab = which;
      const statsMap = window.__gradedStats || {};
      const st = statsMap[which] || { label: "", wins: 0, losses: 0, pushes: 0, win_pct: 0, net_pl: 0, tickets: [] };
      const todayDate = (currentData && currentData.today) || "";
      const yestDate = (currentData && currentData.yesterday) || "";

      ["all", "week", "yesterday", "today", "shadow"].forEach(tabKey => {
        const el = document.getElementById(`graded-tab-${tabKey}`);
        if (el) el.classList.toggle("active", tabKey === which);
      });

      const titles = {
        all: "Overall Bet History (Separated by Day)",
        week: `This Week's Bet History (${st.date || "Last 7 Days"})`,
        yesterday: `Yesterday's Bet History${st.date ? ` (${st.date})` : ""}`,
        today: `Today's Bet History${st.date ? ` (${st.date})` : ""}`,
        shadow: "Model Shadow Accuracy (All Curated Plays)",
      };
      document.getElementById("graded-modal-title").textContent = titles[which] || "Bet History by Day";

      if (which === "shadow") {
        const sh = (currentData && currentData.shadow_stats) || { total: 0, wins: 0, losses: 0, pushes: 0, win_pct: 0, flat_units: 0, flat_roi: 0, curated: {}, placed: {}, skipped: {}, watchlist: {}, by_tier: [], by_sport: [], by_sport_market: [], recent: [] };
        const splitEl = document.getElementById("graded-modal-splits");
        const listEl = document.getElementById("graded-modal-list");
        const uSign = Number(sh.flat_units || 0) >= 0 ? "+" : "";
        const rSign = Number(sh.flat_roi || 0) >= 0 ? "+" : "";
        const uCls = Number(sh.flat_units || 0) >= 0 ? "pos" : "neg";
        const clvBadge = (sh.avg_clv != null && (sh.clv_count || 0) > 0)
          ? `<span>Avg CLV: <span class="${Number(sh.avg_clv) >= 0 ? "pos" : "neg"}">${Number(sh.avg_clv) >= 0 ? "+" : ""}${Number(sh.avg_clv).toFixed(1)}% (${sh.clv_count})</span></span>`
          : "";

        document.getElementById("graded-modal-summary").innerHTML =
          `<span class="pill pill-blue">${sh.total || 0} Shadow Graded</span>` +
          `<span>Model: <strong>${sh.wins || 0}W - ${sh.losses || 0}L${sh.pushes ? ` - ${sh.pushes}P` : ""} (${sh.win_pct || 0}%)</strong></span>` +
          `<span>Flat 1U: <span class="${uCls}">${uSign}${Number(sh.flat_units || 0).toFixed(2)}U (${rSign}${sh.flat_roi || 0}%)</span></span>` +
          clvBadge;

        if (!sh.total) {
          if (splitEl) splitEl.innerHTML = "";
          listEl.innerHTML = `<div class="bet-item" style="font-size:0.84rem;color:var(--muted);line-height:1.5;">Shadow grading runs automatically as curated &amp; watchlist games finish on ESPN. Placed, Skipped, and Near-Miss Watchlist plays are tracked at flat 1U + CLV% so the model learns what works without risking real cash.</div>`;
          return;
        }

        const fmtCell = (lbl, bk) => {
          const w = Number(bk.wins || 0), l = Number(bk.losses || 0);
          const wp = Number(bk.win_pct || 0);
          const fu = Number(bk.flat_units || 0);
          const cls = fu >= 0 ? "pos" : "neg";
          const clvSub = (bk.avg_clv != null && (bk.clv_n || 0) > 0)
            ? ` • CLV ${Number(bk.avg_clv) >= 0 ? "+" : ""}${Number(bk.avg_clv).toFixed(1)}%`
            : "";
          return `
            <div class="mkt-split-cell">
              <div class="mkt-split-lbl">${esc(lbl)}</div>
              <div style="font-weight:800;">${w}W-${l}L <span style="color:var(--muted);font-weight:600;">(${wp}%)</span></div>
              <div class="${cls}" style="font-size:0.72rem;margin-top:2px;">${fu >= 0 ? "+" : ""}${fu.toFixed(2)}U${esc(clvSub)}</div>
            </div>
          `;
        };
        if (splitEl) {
          const curBk = (sh.curated && (sh.curated.total || 0) > 0) ? sh.curated : sh;
          const execCells = [
            fmtCell("Curated 78%+", curBk),
            fmtCell("Placed", sh.placed || {}),
            fmtCell("Skipped", sh.skipped || {}),
          ];
          if (sh.watchlist && (sh.watchlist.total || 0) > 0) {
            execCells.push(fmtCell("Watchlist", sh.watchlist));
          }
          const execHtml = `<div class="mkt-split-strip">${execCells.join("")}</div>`;
          const tiers = (sh.by_tier || []).filter(t => (t.total || 0) > 0);
          const tierHtml = tiers.length
            ? `<div class="mkt-split-strip" style="margin-top:-2px;">${tiers.map(t => fmtCell(t.label, t)).join("")}</div>`
            : "";
          const sports = (sh.by_sport || []).filter(s => (s.total || 0) >= 2).slice(0, 6);
          const sportHtml = sports.length
            ? `<div class="mkt-split-strip" style="margin-top:-2px;">${sports.map(s => fmtCell(s.label, s)).join("")}</div>`
            : "";
          const smList = (sh.by_sport_market || []).filter(s => (s.total || 0) >= 3);
          const smPicks = smList.length > 4
            ? [...smList.slice(0, 2), ...smList.slice(-2)]
            : smList;
          const smHtml = smPicks.length
            ? `<div class="mkt-split-strip" style="margin-top:-2px;">${smPicks.map(s => fmtCell(s.label, s)).join("")}</div>`
            : "";
          splitEl.innerHTML = execHtml + tierHtml + sportHtml + smHtml;
        }

        const recent = sh.recent || [];
        listEl.innerHTML = `<div class="bet-list">${recent.map(p => {
          const rl = String(p.result || "").toLowerCase();
          const rClass = rl === "won" ? "pill-green" : (rl === "push" ? "pill-amber" : "pill-red");
          const exL = String(p.execution || "Skipped").toLowerCase();
          const exClass = exL === "placed" ? "pill-green" : (exL === "watchlist" ? "pill-amber" : "pill-blue");
          const fu = Number(p.flat_pl || 0);
          const clvPill = (p.clv != null && !isNaN(Number(p.clv)))
            ? `<span class="pill ${Number(p.clv) >= 0 ? "pill-green" : "pill-red"}">CLV ${Number(p.clv) >= 0 ? "+" : ""}${Number(p.clv).toFixed(1)}%</span>`
            : "";
          const metaParts = [];
          if (p.date) metaParts.push(esc(p.date));
          if (p.sport) metaParts.push(esc(normalizeSport(p.sport)));
          if (p.market) metaParts.push(esc(p.market));
          if (p.confidence_pct != null) metaParts.push(`${p.confidence_pct}% Conf`);
          return `
            <div class="bet-item">
              <div class="bet-top">
                <div class="bet-title">${esc(p.selection)}${p.odds ? ` (${esc(p.odds)})` : ""}</div>
                <div style="display:flex;gap:5px;align-items:center;flex-wrap:wrap;">
                  <span class="pill ${exClass}">${esc((p.execution || "Skipped").toUpperCase())}</span>
                  ${clvPill}
                  <span class="pill ${rClass}">${esc((p.result || "").toUpperCase())} (${fu >= 0 ? "+" : ""}${fu.toFixed(2)}U)</span>
                </div>
              </div>
              <div class="bet-meta">${metaParts.join(" &bull; ")}${p.score_note ? `<br>${esc(p.score_note)}` : ""}</div>
            </div>
          `;
        }).join("")}</div>`;
        return;
      }

      const tix = st.tickets || [];
      const plCls = st.net_pl >= 0 ? "pos" : "neg";
      const extraMeta = (which === "all" && st.roi !== undefined)
        ? `<span>ROI: <span class="${st.roi >= 0 ? "pos" : "neg"}">${st.roi >= 0 ? "+" : ""}${st.roi}%</span></span>`
        : "";
      document.getElementById("graded-modal-summary").innerHTML =
        `<span class="pill pill-blue">${st.total_count || tix.length} Settled</span>` +
        `<span>Record: <strong>${st.wins}W - ${st.losses}L${st.pushes ? ` - ${st.pushes}P` : ""} (${st.win_pct}%)</strong></span>` +
        `<span>Net P/L: <span class="${plCls}">${st.net_pl >= 0 ? "+" : ""}${fmtMoney(st.net_pl)}</span></span>` +
        extraMeta;

      // Render live Moneyline vs Spread vs Props/Other market split strip
      const splitEl = document.getElementById("graded-modal-splits");
      if (splitEl) {
        if (tix.length === 0) {
          splitEl.innerHTML = "";
        } else {
          const classifyMkt = (t) => {
            if (t.market_type) return t.market_type;
            const bt = String(t.bet_type || "").toLowerCase();
            const s = String(t.selections || "").toLowerCase();
            if (bt.includes("parlay")) return "Parlay";
            if (bt.includes("sgp")) return "SGP";
            if (/^(over|under)\s+\d{2,3}/i.test(s) || /\b(over|under)\s+\d{2,3}(?:\.\d+)?\s+total/i.test(s)) return "Game Total";
            if (/\b(assists?|points?|rebounds?|threes?|3-?point(?:ers?|\s+field\s+goals?)?|3-?pt|3pm|field\s+goals?|shots?|sog|yards?|touchdowns?|hits|strikeouts?|saves|pra|pts|reb|ast)\b/i.test(s)) return "Player Prop";
            if (/\b(ml|moneyline|to\s+win)\b/i.test(s)) return "Moneyline";
            if (/[+-]\d+(?:\.\d+)?/.test(s)) return "Spread";
            return "Other";
          };
          const buckets = [
            { lbl: "Moneyline", match: (m) => m === "Moneyline" },
            { lbl: "Spread", match: (m) => m === "Spread" },
            { lbl: "Props / Other", match: (m) => m !== "Moneyline" && m !== "Spread" },
          ];
          splitEl.innerHTML = `<div class="mkt-split-strip">${buckets.map(bk => {
            const sub = tix.filter(t => bk.match(classifyMkt(t)));
            const w = sub.filter(t => String(t.result || "").toLowerCase() === "won").length;
            const l = sub.filter(t => String(t.result || "").toLowerCase() === "lost").length;
            const stSum = sub.reduce((a, t) => a + Number(t.stake || 0), 0);
            const plSum = sub.reduce((a, t) => a + Number(t.net_pl || 0), 0);
            const wp = (w + l) > 0 ? Math.round((w / (w + l)) * 1000) / 10 : 0;
            const roi = stSum > 0 ? Math.round((plSum / stSum) * 1000) / 10 : 0;
            const cls = plSum >= 0 ? "pos" : "neg";
            return `
              <div class="mkt-split-cell">
                <div class="mkt-split-lbl">${bk.lbl}</div>
                <div style="font-weight:800;">${w}W-${l}L <span style="color:var(--muted);font-weight:600;">(${wp}%)</span></div>
                <div class="${cls}" style="font-size:0.72rem;margin-top:2px;">${plSum >= 0 ? "+" : ""}${fmtMoney(plSum)} (${roi >= 0 ? "+" : ""}${roi}%)</div>
              </div>
            `;
          }).join("")}</div>`;
        }
      }

      const listEl = document.getElementById("graded-modal-list");
      if (tix.length === 0) {
        listEl.innerHTML = `<div class="empty-msg">No settled bets recorded for this period yet.</div>`;
        return;
      }

      // Group tickets by day (newest date first)
      const dayGroups = [];
      const dayMap = {};
      tix.forEach(t => {
        const dKey = String(t.date || "Earlier Challenge History").trim();
        if (!dayMap[dKey]) {
          dayMap[dKey] = { date: dKey, wins: 0, losses: 0, pushes: 0, net_pl: 0, tickets: [] };
          dayGroups.push(dayMap[dKey]);
        }
        const g = dayMap[dKey];
        const rl = String(t.result || "").toLowerCase();
        if (rl === "won") g.wins++;
        else if (rl === "lost") g.losses++;
        else if (rl === "push") g.pushes++;
        g.net_pl = Math.round((g.net_pl + Number(t.net_pl || 0)) * 100) / 100;
        g.tickets.push(t);
      });

      dayGroups.sort((a, b) => {
        if (a.date === "Earlier Challenge History") return 1;
        if (b.date === "Earlier Challenge History") return -1;
        return b.date.localeCompare(a.date);
      });

      listEl.innerHTML = dayGroups.map(g => {
        const dTot = g.wins + g.losses;
        const dPct = dTot > 0 ? Math.round((g.wins / dTot) * 1000) / 10 : 0;
        const dCls = g.net_pl >= 0 ? "pos" : "neg";
        let dayTitle = `${esc(g.date)}`;
        if (g.date === todayDate) dayTitle += " (Today)";
        else if (g.date === yestDate) dayTitle += " (Yesterday)";

        const dayRows = g.tickets.map(t => {
          const rl = String(t.result || "").toLowerCase();
          const pClass = rl === "won" ? "pill-green" : (rl === "push" ? "pill-amber" : "pill-red");
          const oddsTxt = t.odds ? ` (${esc(t.odds)})` : "";
          const metaParts = [];
          if (t.sport) metaParts.push(esc(normalizeSport(t.sport)));
          if (t.market_type) metaParts.push(esc(t.market_type));
          if (t.stake != null && t.stake > 0) metaParts.push(`Stake ${fmtMoney(t.stake)}`);
          if (t.clv !== null && t.clv !== undefined) {
            const cSign = Number(t.clv) >= 0 ? "+" : "";
            metaParts.push(`<span class="${Number(t.clv) >= 0 ? "pos" : "neg"}">CLV ${cSign}${t.clv}%</span>`);
          }
          return `
            <div class="bet-item">
              <div class="bet-top">
                <div class="bet-title">${esc(t.bet_id)}${t.selections ? ` • ${esc(t.selections)}` : ""}${oddsTxt}</div>
                <span class="pill ${pClass}">${esc((t.result || "").toUpperCase())} (${t.net_pl >= 0 ? "+" : ""}${fmtMoney(t.net_pl)})</span>
              </div>
              ${metaParts.length > 0 ? `<div class="bet-meta">${metaParts.join(" &bull; ")}</div>` : ""}
            </div>
          `;
        }).join("");

        return `
          <div class="day-group">
            <div class="day-group-header">
              <span>${dayTitle}</span>
              <span style="display:flex;gap:10px;align-items:center;">
                <span style="color:var(--muted);">${g.wins}W - ${g.losses}L${g.pushes ? ` - ${g.pushes}P` : ""} (${dPct}%)</span>
                <span class="${dCls}">${g.net_pl >= 0 ? "+" : ""}${fmtMoney(g.net_pl)}</span>
              </span>
            </div>
            <div class="bet-list">${dayRows}</div>
          </div>
        `;
      }).join("");
    }

    function openGradedModal(which) {
      renderGradedModal(which || "all");
      openModal("graded-modal");
    }

    function render(data) {
      adjustCuratedPlaysClientSide(data);
      currentData = data;
      updateSyncPill(Boolean(data.live_mode));
      let updTxt = "Last synced: " + data.updated_at;
      const oas = data.odds_api_status;
      if (oas && typeof oas === "object") {
        const isOddsPapi = String(oas.provider || "").toLowerCase() === "oddspapi";
        if (oas.last_error) {
          const codeM = String(oas.last_error).match(/HTTP\s*(\d{3})/i);
          const codeLbl = codeM ? `HTTP ${codeM[1]}` : "Err";
          const provLbl = isOddsPapi ? "OddsPapi" : "Odds API";
          updTxt += ` • ${provLbl} ${codeLbl} (ESPN fallback)`;
        } else if (isOddsPapi && oas.remaining_credits != null) {
          const lim = oas.oddspapi_monthly_limit || 250;
          const cacheLbl = oas.oddspapi_cached ? " cached" : "";
          updTxt += ` • HRB Live (OddsPapi${cacheLbl}) ${oas.games_matched || 0}/${oas.games_total || 0}g (${oas.remaining_credits}/${lim} req)`;
        } else if (oas.remaining_credits != null) {
          updTxt += ` • HRB Live ${oas.games_matched || 0}/${oas.games_total || 0}g (${oas.remaining_credits} cr)`;
        } else if (oas.key_configured === false) {
          updTxt += " • Odds API off (ESPN)";
        }
      }
      document.getElementById("updated-at").textContent = updTxt;

      // 1. Available Cash & Bankroll (Top — Available Cash primary, Live Bankroll + 1U + Exposure Gauge in sub-row)
      const brVal = Number(data.bankroll || 0);
      const pendVal = Number(data.pending_total || 0);
      const unitSz = Math.round((brVal * 0.05) * 100) / 100;
      document.getElementById("bankroll-val").textContent = fmtMoney(data.available_cash);
      document.getElementById("bankroll-sub").innerHTML =
        `<span>Active Pending: <span class="warn">${fmtMoney(pendVal)}</span></span>` +
        `<span>Live Bankroll: <span class="pos">${fmtMoney(brVal)}</span></span>` +
        `<span>1U (5%): <span style="color:#93c5fd;">${fmtMoney(unitSz)}</span></span>`;

      const expWrap = document.getElementById("exposure-bar-wrap");
      if (expWrap && brVal > 0) {
        const eqPts = (data && data.equity_curve) || [];
        const peakBr = Math.max(100, brVal, ...eqPts.map(pt => Number(pt.bankroll || 0)));
        const isDd = (brVal < 75) || (peakBr > 0 && ((peakBr - brVal) / peakBr) > 0.20);
        const capPct = isDd ? 40 : 58;
        const capAmt = Math.round((brVal * (capPct / 100)) * 100) / 100;
        const usedPct = Math.round((pendVal / brVal) * 1000) / 10;
        const fillPct = Math.min(100, Math.max(0, capAmt > 0 ? (pendVal / capAmt) * 100 : 0));
        const fillCol = fillPct >= 95 ? "#ef4444" : (fillPct >= 75 ? "#f59e0b" : "#10b981");
        const modeTxt = isDd ? `Drawdown Brake (${capPct}% Cap)` : `Half-Kelly Growth (${capPct}% Cap)`;
        expWrap.style.display = "block";
        expWrap.innerHTML = `
          <div class="exposure-meta">
            <span>Active Exposure: <strong style="color:var(--text);">${fmtMoney(pendVal)} / ${fmtMoney(capAmt)}</strong> (${usedPct}% of BR)</span>
            <span style="color:${isDd ? "#fbbf24" : "#34d399"};font-weight:700;">${modeTxt}</span>
          </div>
          <div class="exposure-bar-bg">
            <div class="exposure-bar-fill" style="width:${fillPct.toFixed(1)}%;background:${fillCol};"></div>
          </div>
        `;
      }

      const normalizeIsoDate = (raw) => {
        const s = String(raw || "").trim();
        if (!s) return "";
        let m = s.match(/^(\d{4})[-/](\d{1,2})[-/](\d{1,2})\b/);
        if (m) return `${m[1]}-${String(parseInt(m[2], 10)).padStart(2, "0")}-${String(parseInt(m[3], 10)).padStart(2, "0")}`;
        m = s.match(/^(\d{1,2})[-/](\d{1,2})[-/](\d{2,4})\b/);
        if (m) {
          let yr = parseInt(m[3], 10);
          if (yr < 100) yr += 2000;
          return `${String(yr).padStart(4, "0")}-${String(parseInt(m[1], 10)).padStart(2, "0")}-${String(parseInt(m[2], 10)).padStart(2, "0")}`;
        }
        m = s.match(/^(\d{4})(\d{2})(\d{2})$/);
        if (m) return `${m[1]}-${m[2]}-${m[3]}`;
        return s;
      };

      const getSportsDayDatesEt = (nowMs) => {
        // 4:00 AM ET sports-day cutoff so SNF/MNF & West Coast settlements stay on "Today" until 4 AM ET
        const baseMs = (nowMs != null ? nowMs : Date.now()) - 4 * 60 * 60 * 1000;
        const fmtEt = (ms) => {
          try {
            return new Intl.DateTimeFormat("en-CA", {
              timeZone: "America/New_York",
              year: "numeric",
              month: "2-digit",
              day: "2-digit",
            }).format(new Date(ms));
          } catch (_) {
            return new Date(ms - 5 * 60 * 60 * 1000).toISOString().slice(0, 10);
          }
        };
        return {
          today: fmtEt(baseMs),
          yesterday: fmtEt(baseMs - 24 * 60 * 60 * 1000),
          weekStart: fmtEt(baseMs - 6 * 24 * 60 * 60 * 1000),
        };
      };

      const buildPeriodStats = (dateLabel, list) => {
        let w = 0, l = 0, p = 0, pl = 0;
        list.forEach(t => {
          const rl = String(t.result || "").toLowerCase();
          if (rl === "won") w++;
          else if (rl === "lost") l++;
          else if (rl === "push") p++;
          pl += Number(t.net_pl || 0);
        });
        const tot = w + l;
        return {
          date: dateLabel,
          wins: w,
          losses: l,
          pushes: p,
          win_pct: tot > 0 ? Math.round((w / tot) * 1000) / 10 : 0,
          net_pl: Math.round(pl * 100) / 100,
          tickets: list,
        };
      };

      // Normalize Today & Yesterday tickets with explicit ISO date field
      let ts = data.today_stats || { date: normalizeIsoDate(data.today), wins: 0, losses: 0, pushes: 0, win_pct: 0, net_pl: 0, tickets: [] };
      ts.date = normalizeIsoDate(ts.date || data.today);
      (ts.tickets || []).forEach(t => { t.date = normalizeIsoDate(t.date) || ts.date; });

      let ys = data.yesterday_stats || { date: normalizeIsoDate(data.yesterday), wins: 0, losses: 0, pushes: 0, win_pct: 0, net_pl: 0, tickets: [] };
      ys.date = normalizeIsoDate(ys.date || data.yesterday);
      (ys.tickets || []).forEach(t => { t.date = normalizeIsoDate(t.date) || ys.date; });

      // Build complete settled tickets list (uses data.settled_tickets when present, with fallback to today + yesterday + equity curve)
      let allSettled = [];
      const seenIds = {};
      const pushUnique = (t, fallbackDate) => {
        if (!t || !t.bet_id || seenIds[t.bet_id]) return;
        seenIds[t.bet_id] = true;
        const normD = normalizeIsoDate(t.date) || normalizeIsoDate(fallbackDate) || t.date || fallbackDate || "";
        allSettled.push({ ...t, date: normD });
      };
      if (Array.isArray(data.settled_tickets) && data.settled_tickets.length > 0) {
        data.settled_tickets.forEach(t => pushUnique(t, ""));
      }
      (ts.tickets || []).forEach(t => pushUnique(t, ts.date));
      (ys.tickets || []).forEach(t => pushUnique(t, ys.date));
      if (data.week_stats && Array.isArray(data.week_stats.tickets)) {
        data.week_stats.tickets.forEach(t => pushUnique(t, ""));
      }
      // If static snapshot didn't have older rows in settled_tickets yet, reconstruct delta from equity_curve
      const eq = data.equity_curve || [];
      const derivedOlder = [];
      for (let i = 1; i < eq.length; i++) {
        const bid = eq[i].label;
        const delta = Math.round((Number(eq[i].bankroll) - Number(eq[i - 1].bankroll)) * 100) / 100;
        if (bid && bid.startsWith("BET-") && !seenIds[bid]) {
          derivedOlder.push({
            bet_id: bid,
            date: "Earlier Challenge History",
            sport: "Challenge Ledger",
            selections: `Settled Challenge Ticket (Running BR: ${fmtMoney(eq[i].bankroll)})`,
            odds: "",
            stake: delta < 0 ? Math.abs(delta) : 0,
            result: delta > 0 ? "Won" : (delta < 0 ? "Lost" : "Push"),
            net_pl: delta,
          });
        }
      }
      derivedOlder.reverse().forEach(t => pushUnique(t, "Earlier Challenge History"));

      // Re-bucket Today / Yesterday / This Week from normalized settled_tickets using 4:00 AM ET sports-day rollover
      let ws = data.week_stats;
      if (Array.isArray(data.settled_tickets)) {
        const sportsDays = getSportsDayDatesEt();
        const datedSettled = allSettled.filter(t => /^\d{4}-\d{2}-\d{2}$/.test(t.date));
        const tTix = datedSettled.filter(t => t.date === sportsDays.today);
        const yTix = datedSettled.filter(t => t.date === sportsDays.yesterday);
        const wTix = datedSettled.filter(t => t.date >= sportsDays.weekStart && t.date <= sportsDays.today);
        ts = buildPeriodStats(sportsDays.today, tTix);
        ys = buildPeriodStats(sportsDays.yesterday, yTix);
        ws = buildPeriodStats(`${sportsDays.weekStart} to ${sportsDays.today}`, wTix);
        ws.start_date = sportsDays.weekStart;
        ws.end_date = sportsDays.today;
        data.today = sportsDays.today;
        data.yesterday = sportsDays.yesterday;
        data.week_start = sportsDays.weekStart;
        data.today_stats = ts;
        data.yesterday_stats = ys;
        data.week_stats = ws;
      } else if (!ws) {
        const datedWeekTix = allSettled.filter(t => t.date && /^\d{4}-\d{2}-\d{2}$/.test(t.date));
        ws = buildPeriodStats("Last 7 Days", datedWeekTix);
      } else {
        ws.date = ws.start_date && ws.end_date ? `${ws.start_date} to ${ws.end_date}` : "Last 7 Days";
      }

      // 4. Populate Combined Win / Loss Button (Overall, This Week, Yesterday, Today)
      const ov = data.overall;
      const totalSettledCount = (ov.wins || 0) + (ov.losses || 0) + (ov.pushes || 0);
      const tapHintEl = document.getElementById("wl-tap-hint");
      if (tapHintEl) tapHintEl.innerHTML = `${totalSettledCount} settled bets &bull; View by Day &rarr;`;

      document.getElementById("overall-ratio").innerHTML =
        `${ov.wins}W - ${ov.losses}L <span style="font-size:0.9rem;color:var(--muted)">(${ov.win_pct}%)</span>`;
      const plCls = ov.net_pl >= 0 ? "pos" : "neg";
      const clvHtml = (ov.avg_clv !== null && ov.avg_clv !== undefined)
        ? `<span>CLV: <span class="${ov.avg_clv >= 0 ? "pos" : "neg"}">${ov.avg_clv >= 0 ? "+" : ""}${ov.avg_clv}%</span></span>`
        : "";
      document.getElementById("overall-sub").innerHTML =
        `<span>P/L: <span class="${plCls}">${ov.net_pl >= 0 ? "+" : ""}${fmtMoney(ov.net_pl)}</span></span>` +
        `<span>ROI: <span class="${plCls}">${ov.roi >= 0 ? "+" : ""}${ov.roi}%</span></span>` +
        clvHtml;

      document.getElementById("week-label").textContent = "This Week";
      document.getElementById("week-ratio").innerHTML =
        `${ws.wins}W - ${ws.losses}L` + (ws.pushes ? ` - ${ws.pushes}P` : "") +
        ` <span style="font-size:0.9rem;color:var(--muted)">(${ws.win_pct}%)</span>`;
      const wCls = ws.net_pl >= 0 ? "pos" : "neg";
      document.getElementById("week-sub").innerHTML =
        `<span>P/L: <span class="${wCls}">${ws.net_pl >= 0 ? "+" : ""}${fmtMoney(ws.net_pl)}</span></span>`;

      document.getElementById("yest-label").textContent = `Yesterday (${ys.date})`;
      document.getElementById("yest-ratio").innerHTML =
        `${ys.wins}W - ${ys.losses}L` + (ys.pushes ? ` - ${ys.pushes}P` : "") +
        ` <span style="font-size:0.9rem;color:var(--muted)">(${ys.win_pct}%)</span>`;
      const yCls = ys.net_pl >= 0 ? "pos" : "neg";
      document.getElementById("yest-sub").innerHTML =
        `<span>P/L: <span class="${yCls}">${ys.net_pl >= 0 ? "+" : ""}${fmtMoney(ys.net_pl)}</span></span>`;

      document.getElementById("today-label").textContent = `Today (${ts.date})`;
      document.getElementById("today-ratio").innerHTML =
        `${ts.wins}W - ${ts.losses}L` + (ts.pushes ? ` - ${ts.pushes}P` : "") +
        ` <span style="font-size:0.9rem;color:var(--muted)">(${ts.win_pct}%)</span>`;
      const tCls = ts.net_pl >= 0 ? "pos" : "neg";
      document.getElementById("today-sub").innerHTML =
        `<span>P/L: <span class="${tCls}">${ts.net_pl >= 0 ? "+" : ""}${fmtMoney(ts.net_pl)}</span></span>`;

      // 2. Prepare Active Pending Tickets (sorted by earliest finish time + live ESPN clock refinement)
      const pend = (data.pending_tickets || []).map((t, origIdx) => {
        const copy = { ...t, __origIdx: origIdx };
        copy.__finishRank = 2;
        copy.__estFinishMs = estimateTicketFinishMs(copy);
        return copy;
      });
      sortPendingByFinish(pend);
      document.getElementById("pending-count").textContent = `${pend.length} Active (${fmtMoney(data.pending_total)})`;
      renderPendingList(pend);

      // 3. Today's Curated Bets (sorted earliest-to-latest start time, live Kelly + 80% overlap wager sizing)
      document.getElementById("curated-date").textContent = data.curated_date;
      const plays = (data.curated_plays || []).map((p, origIdx) => {
        const copy = { ...p, __origIdx: origIdx };
        copy.__key = extractSelectionCore(copy.selection || copy.title || "") || `play-${origIdx}`;
        return copy;
      });
      sortCuratedByStartTime(plays, data.curated_date || data.today);
      computeSmartCuratedWagers(plays, pend, data);
      renderCuratedList(plays, data);

      if (pend.length > 0 || plays.length > 0) {
        fetchLiveScoresForPending(pend, plays);
      }

      // 6. Store latest graded stats for Overall / This Week / Yesterday / Today modal
      window.__gradedStats = {
        all: {
          date: "All Days",
          wins: ov.wins,
          losses: ov.losses,
          pushes: ov.pushes || 0,
          win_pct: ov.win_pct,
          net_pl: ov.net_pl,
          roi: ov.roi,
          total_count: totalSettledCount,
          tickets: allSettled,
        },
        week: ws,
        yesterday: ys,
        today: ts,
      };
      if (document.getElementById("graded-modal").classList.contains("open") && window.__activeGradedTab) {
        renderGradedModal(window.__activeGradedTab);
      }

      // 7. Equity Curve Chart (Interactive Range Tabs + KPI Strip + Rich Bet Tooltips)
      renderEquityChart(data);
    }

    const STRATEGY_MILESTONES = [
      { date: "2026-11-25", short: "11/25 Kelly", detail: "Half-Kelly Sizing + Shadow Grading" },
      { date: "2026-11-27", short: "11/27 Quant v2", detail: "Quant Signals v2 + 78% Gate" },
      { date: "2026-12-02", short: "12/02 Determ.", detail: "Deterministic-First Engine + Totals/Props" },
      { date: "2026-12-08", short: "12/08 HRB+Pin", detail: "Live HRB vs Pinnacle +EV + OddsPapi" },
      { date: "2026-12-14", short: "12/14 ShadowCal", detail: "Shadow-Calibrated Weights + 74% Spreads/Totals" },
      { date: "2026-12-26", short: "12/26 Hybrid+Cut", detail: "Hybrid Odds API + Bleeder Cuts & B2B Pillar" },
    ];
    let equityChartRange = "15b";
    let showEquityMilestones = true;
    function toggleEquityMilestones() {
      showEquityMilestones = !showEquityMilestones;
      const btn = document.getElementById("eq-milestones-btn");
      if (btn) btn.classList.toggle("active", showEquityMilestones);
      if (currentData) renderEquityChart(currentData);
    }
    function setEquityRange(rangeKey) {
      equityChartRange = rangeKey || "15b";
      ["15b", "30b", "7d", "30d", "all"].forEach(k => {
        const btn = document.getElementById(`eq-tab-${k}`);
        if (btn) btn.classList.toggle("active", k === equityChartRange);
      });
      if (currentData) renderEquityChart(currentData);
    }

    function renderEquityChart(data) {
      const canvas = document.getElementById("equityChart");
      if (!canvas) return;
      const ctx = canvas.getContext("2d");
      const rawCurve = (data && data.equity_curve) || [];
      if (!rawCurve.length) return;

      // Cross-reference settled ticket metadata by bet_id so older snapshots also get rich tooltips & 7D dates
      const ticketLookup = {};
      const ticketSources = [
        (data && data.settled_tickets) || [],
        (data && data.week_stats && data.week_stats.tickets) || [],
        (data && data.yesterday_stats && data.yesterday_stats.tickets) || [],
        (data && data.today_stats && data.today_stats.tickets) || [],
      ];
      ticketSources.forEach(list => {
        list.forEach(t => {
          const bid = String(t && t.bet_id || "").trim();
          if (bid && !ticketLookup[bid]) ticketLookup[bid] = t;
        });
      });

      const enriched = rawCurve.map((pt, idx) => {
        const lbl = String(pt.label || "");
        const br = Number(pt.bankroll || 0);
        const prevBr = idx > 0 ? Number(rawCurve[idx - 1].bankroll || br) : br;
        const t = ticketLookup[lbl] || null;
        const netPl = pt.net_pl != null ? Number(pt.net_pl) : (t && t.net_pl != null ? Number(t.net_pl) : (idx > 0 ? Math.round((br - prevBr) * 100) / 100 : 0));
        return {
          label: lbl,
          bankroll: br,
          date: pt.date || (t && t.date) || "",
          sport: pt.sport || (t && t.sport) || "",
          selection: pt.selection || (t && (t.selections || t.selection)) || "",
          result: pt.result || (t && t.result) || (idx === 0 ? "Start" : (netPl > 0.005 ? "Won" : (netPl < -0.005 ? "Lost" : "Push"))),
          net_pl: netPl,
        };
      });

      // Slice by selected timeframe (preserving the immediately preceding point as range anchor so Range P&L is exact)
      let sliced = enriched;
      let rangeSubtitle = "$100.00 Start • Tap or drag to inspect any bet";
      if (equityChartRange === "30b" && enriched.length > 31) {
        sliced = enriched.slice(enriched.length - 31);
        rangeSubtitle = `Last 30 settled bets (${sliced[1].label} to ${sliced[sliced.length - 1].label})`;
      } else if (equityChartRange === "15b" && enriched.length > 16) {
        sliced = enriched.slice(enriched.length - 16);
        rangeSubtitle = `Last 15 settled bets (${sliced[1].label} to ${sliced[sliced.length - 1].label})`;
      } else if (equityChartRange === "7d") {
        const todayStr = String((data && data.today) || "").trim();
        let cutoffStr = "";
        if (/^\d{4}-\d{2}-\d{2}$/.test(todayStr)) {
          const d0 = new Date(`${todayStr}T12:00:00Z`);
          d0.setUTCDate(d0.getUTCDate() - 6);
          cutoffStr = d0.toISOString().slice(0, 10);
        }
        const firstIdx = cutoffStr ? enriched.findIndex((p, i) => i > 0 && p.date && p.date >= cutoffStr) : -1;
        if (firstIdx > 0) {
          sliced = enriched.slice(Math.max(0, firstIdx - 1));
          const betCnt = Math.max(0, sliced.length - 1);
          rangeSubtitle = `Last 7 days (${betCnt} settled bet${betCnt === 1 ? "" : "s"})`;
        } else {
          sliced = enriched.slice(Math.max(0, enriched.length - 11));
          rangeSubtitle = `Recent 7-day window (${Math.max(0, sliced.length - 1)} settled bets)`;
        }
      } else if (equityChartRange === "30d") {
        const todayStr = String((data && data.today) || "").trim();
        let cutoffStr = "";
        if (/^\d{4}-\d{2}-\d{2}$/.test(todayStr)) {
          const d0 = new Date(`${todayStr}T12:00:00Z`);
          d0.setUTCDate(d0.getUTCDate() - 29);
          cutoffStr = d0.toISOString().slice(0, 10);
        }
        const firstIdx = cutoffStr ? enriched.findIndex((p, i) => i > 0 && p.date && p.date >= cutoffStr) : -1;
        if (firstIdx > 0) {
          sliced = enriched.slice(Math.max(0, firstIdx - 1));
          const betCnt = Math.max(0, sliced.length - 1);
          rangeSubtitle = `Last 30 days (${betCnt} settled bet${betCnt === 1 ? "" : "s"})`;
        } else {
          sliced = enriched;
          const betCnt = Math.max(0, sliced.length - 1);
          rangeSubtitle = `Last 30 days (${betCnt} settled bet${betCnt === 1 ? "" : "s"})`;
        }
      } else {
        const totalBets = Math.max(0, enriched.length - 1);
        rangeSubtitle = `$100.00 Start • ${totalBets} settled bet${totalBets === 1 ? "" : "s"}`;
      }

      const values = sliced.map(p => p.bankroll);
      const labels = sliced.map(p => p.label);

      // Map major strategy milestones onto the currently visible chart window
      const visibleMilestones = [];
      const milestoneByIdx = {};
      const datedPts = sliced.filter(p => p.date);
      if (datedPts.length > 0) {
        const minVisDate = datedPts[0].date;
        const maxVisDate = datedPts[datedPts.length - 1].date;
        STRATEGY_MILESTONES.forEach(m => {
          if (m.date < minVisDate || m.date > maxVisDate) return;
          const idx = sliced.findIndex((p, i) => i > 0 && p.date && p.date >= m.date);
          if (idx > 0 && !milestoneByIdx[idx]) {
            const entry = { ...m, idx };
            visibleMilestones.push(entry);
            milestoneByIdx[idx] = entry;
          }
        });
      }
      const legEl = document.getElementById("eq-milestones-legend");
      if (legEl) {
        if (showEquityMilestones && visibleMilestones.length > 0) {
          legEl.style.display = "flex";
          legEl.innerHTML = visibleMilestones
            .map(m => `<span class="milestone-chip"><strong>${esc(m.short)}</strong> ${esc(m.detail)}</span>`)
            .join("");
        } else {
          legEl.style.display = "none";
          legEl.innerHTML = "";
        }
      }
      const startVal = values[0];
      const endVal = values[values.length - 1];
      const peakVal = Math.max(...values);
      const lowVal = Math.min(...values);
      const deltaVal = endVal - startVal;
      const deltaPct = startVal > 0 ? (deltaVal / startVal) * 100 : 0;
      const ddPct = peakVal > 0 ? ((endVal - peakVal) / peakVal) * 100 : 0;
      const isUp = deltaVal >= -0.005;

      // Per-bet dot colors: emerald green if won, rose red if lost, slate for anchor/push
      const baseDotR = sliced.length <= 20 ? 4.0 : (sliced.length <= 35 ? 3.2 : 2.3);
      const pointColors = sliced.map((p, idx) => {
        if (idx === 0 && (equityChartRange !== "all" || p.result === "Start")) return "#94a3b8";
        const rLow = String(p.result || "").trim().toLowerCase();
        if (rLow === "won" || p.net_pl > 0.005) return "#10b981";
        if (rLow === "lost" || p.net_pl < -0.005) return "#f43f5e";
        return "#94a3b8";
      });
      const hideAllDots = equityChartRange === "all";
      const pointRadii = hideAllDots
        ? 0
        : sliced.map((p, idx) => (idx === 0 ? Math.max(2.0, baseDotR - 1.2) : baseDotR));
      const lastDotColor = pointColors[pointColors.length - 1] || (isUp ? "#10b981" : "#f43f5e");
      const lastGlowColor = lastDotColor === "#10b981"
        ? "rgba(16, 185, 129, 0.36)"
        : (lastDotColor === "#f43f5e" ? "rgba(244, 63, 94, 0.34)" : "rgba(148, 163, 184, 0.30)");

      // Update header subtitle & 4-chip KPI strip
      const subEl = document.getElementById("eq-range-subtitle");
      if (subEl) subEl.textContent = rangeSubtitle;
      const pnlEl = document.getElementById("eq-kpi-pnl");
      if (pnlEl) {
        const sign = deltaVal >= 0 ? "+" : "-";
        pnlEl.textContent = `${sign}${fmtMoney(Math.abs(deltaVal))} (${deltaPct >= 0 ? "+" : ""}${deltaPct.toFixed(1)}%)`;
        pnlEl.style.color = isUp ? "#34d399" : "#fb7185";
      }
      const peakEl = document.getElementById("eq-kpi-peak");
      if (peakEl) peakEl.textContent = fmtMoney(peakVal);
      const lowEl = document.getElementById("eq-kpi-low");
      if (lowEl) lowEl.textContent = fmtMoney(lowVal);
      const ddEl = document.getElementById("eq-kpi-dd");
      if (ddEl) {
        if (Math.abs(ddPct) < 0.05) {
          ddEl.textContent = "At Peak";
          ddEl.style.color = "#34d399";
        } else {
          ddEl.textContent = `${ddPct.toFixed(1)}%`;
          ddEl.style.color = ddPct <= -20 ? "#fb7185" : "#fbbf24";
        }
      }

      const strokeColor = isUp ? "#10b981" : "#f43f5e";
      const baselineVal = equityChartRange === "all" ? 100.0 : startVal;
      const baselineLabel = equityChartRange === "all" ? "$100 Start" : `Start ${fmtMoney(startVal)}`;

      // Smart Y-axis breathing room
      const span = Math.max(4, peakVal - lowVal);
      const pad = Math.max(2.5, span * 0.14);
      const yMin = Math.max(0, Math.floor((lowVal - pad) / 5) * 5);
      const yMax = Math.ceil((Math.max(peakVal, equityChartRange === "all" ? 100 : peakVal) + pad) / 5) * 5;

      const equityOverlayPlugin = {
        id: "equityOverlayPlugin",
        afterDatasetsDraw(chart) {
          const { ctx: c, chartArea, scales } = chart;
          if (!chartArea || !scales || !scales.y) return;
          c.save();

          // 1. Dashed Baseline Reference Line + Subtle Pill Label
          const yBase = scales.y.getPixelForValue(baselineVal);
          if (yBase >= chartArea.top + 4 && yBase <= chartArea.bottom - 4) {
            c.beginPath();
            c.setLineDash([5, 5]);
            c.strokeStyle = "rgba(148, 163, 184, 0.38)";
            c.lineWidth = 1.15;
            c.moveTo(chartArea.left, yBase);
            c.lineTo(chartArea.right, yBase);
            c.stroke();
            c.setLineDash([]);

            c.font = "600 10px -apple-system, BlinkMacSystemFont, 'Segoe UI', Roboto, sans-serif";
            const txtW = c.measureText(baselineLabel).width;
            const pillW = txtW + 10;
            const pillH = 16;
            const pillX = chartArea.right - pillW - 2;
            const pillY = Math.max(chartArea.top + 2, yBase - pillH - 3);
            c.fillStyle = "rgba(15, 23, 42, 0.88)";
            c.strokeStyle = "rgba(148, 163, 184, 0.28)";
            c.lineWidth = 1;
            c.beginPath();
            if (typeof c.roundRect === "function") c.roundRect(pillX, pillY, pillW, pillH, 4);
            else c.rect(pillX, pillY, pillW, pillH);
            c.fill();
            c.stroke();
            c.fillStyle = "#cbd5e1";
            c.textBaseline = "middle";
            c.fillText(baselineLabel, pillX + 5, pillY + pillH / 2);
          }

          // 1b. Vertical Major Strategy Change Markers
          const dsMeta = chart.getDatasetMeta(0);
          if (showEquityMilestones && visibleMilestones.length > 0 && dsMeta && dsMeta.data) {
            const rowRight = [chartArea.left, chartArea.left];
            c.font = "600 9.5px -apple-system, BlinkMacSystemFont, 'Segoe UI', Roboto, sans-serif";
            visibleMilestones.forEach(m => {
              const ptEl = dsMeta.data[m.idx];
              if (!ptEl || !isFinite(ptEl.x)) return;
              const xPos = ptEl.x;
              c.beginPath();
              c.setLineDash([3, 3]);
              c.strokeStyle = "rgba(251, 191, 36, 0.48)";
              c.lineWidth = 1.15;
              c.moveTo(xPos, chartArea.top + 2);
              c.lineTo(xPos, chartArea.bottom);
              c.stroke();
              c.setLineDash([]);

              const txtW = c.measureText(m.short).width;
              const pillW = txtW + 8;
              const pillH = 15;
              const pillX = Math.max(chartArea.left + 2, Math.min(chartArea.right - pillW - 2, xPos - pillW / 2));
              let rowIdx = 0;
              if (pillX < rowRight[0] + 4) {
                rowIdx = pillX >= rowRight[1] + 4 ? 1 : -1;
              }
              if (rowIdx >= 0) {
                const pillY = chartArea.top + 3 + rowIdx * (pillH + 3);
                rowRight[rowIdx] = pillX + pillW;
                c.fillStyle = "rgba(30, 27, 18, 0.90)";
                c.strokeStyle = "rgba(251, 191, 36, 0.50)";
                c.lineWidth = 0.9;
                c.beginPath();
                if (typeof c.roundRect === "function") c.roundRect(pillX, pillY, pillW, pillH, 4);
                else c.rect(pillX, pillY, pillW, pillH);
                c.fill();
                c.stroke();
                c.fillStyle = "#fde68a";
                c.textBaseline = "middle";
                c.fillText(m.short, pillX + 4, pillY + pillH / 2);
              }
            });
          }

          // 2. Vertical Scrub / Hover Crosshair Guide
          const activeEls = chart.tooltip && chart.tooltip._active;
          if (activeEls && activeEls.length > 0 && activeEls[0].element) {
            const xPos = activeEls[0].element.x;
            c.beginPath();
            c.setLineDash([3, 3]);
            c.strokeStyle = "rgba(148, 163, 184, 0.45)";
            c.lineWidth = 1;
            c.moveTo(xPos, chartArea.top);
            c.lineTo(xPos, chartArea.bottom);
            c.stroke();
            c.setLineDash([]);
          }

          // 3. Glowing Endpoint Dot on Latest Bankroll Point (colored by latest bet win/loss)
          const meta = chart.getDatasetMeta(0);
          if (meta && meta.data && meta.data.length > 0) {
            const lastPt = meta.data[meta.data.length - 1];
            if (lastPt && isFinite(lastPt.x) && isFinite(lastPt.y)) {
              c.beginPath();
              c.arc(lastPt.x, lastPt.y, 8.0, 0, Math.PI * 2);
              c.fillStyle = lastGlowColor;
              c.fill();
              c.beginPath();
              c.arc(lastPt.x, lastPt.y, 4.4, 0, Math.PI * 2);
              c.fillStyle = lastDotColor;
              c.fill();
              c.lineWidth = 1.6;
              c.strokeStyle = "#0b1220";
              c.stroke();
            }
          }
          c.restore();
        }
      };

      if (chartInstance) chartInstance.destroy();
      chartInstance = new Chart(ctx, {
        type: "line",
        data: {
          labels,
          datasets: [{
            label: "Bankroll",
            data: values,
            borderColor: strokeColor,
            backgroundColor: (context) => {
              const ch = context.chart;
              const area = ch && ch.chartArea;
              if (!area) return isUp ? "rgba(16, 185, 129, 0.14)" : "rgba(244, 63, 94, 0.14)";
              const grad = ch.ctx.createLinearGradient(0, area.top, 0, area.bottom);
              if (isUp) {
                grad.addColorStop(0, "rgba(16, 185, 129, 0.30)");
                grad.addColorStop(0.75, "rgba(16, 185, 129, 0.06)");
                grad.addColorStop(1, "rgba(16, 185, 129, 0.0)");
              } else {
                grad.addColorStop(0, "rgba(244, 63, 94, 0.26)");
                grad.addColorStop(0.75, "rgba(244, 63, 94, 0.05)");
                grad.addColorStop(1, "rgba(244, 63, 94, 0.0)");
              }
              return grad;
            },
            borderWidth: 2.2,
            pointRadius: pointRadii,
            pointHoverRadius: 6,
            pointBackgroundColor: pointColors,
            pointBorderColor: "#0b1220",
            pointBorderWidth: hideAllDots ? 0 : 1.2,
            pointHoverBackgroundColor: pointColors,
            pointHoverBorderColor: "#f8fafc",
            pointHoverBorderWidth: 2,
            fill: true,
            tension: 0.28,
          }]
        },
        options: {
          responsive: true,
          maintainAspectRatio: false,
          interaction: { mode: "index", intersect: false },
          animation: { duration: 280 },
          layout: { padding: { top: 8, right: 8, left: 0, bottom: 0 } },
          plugins: {
            legend: { display: false },
            tooltip: {
              backgroundColor: "rgba(15, 23, 42, 0.96)",
              titleColor: "#f8fafc",
              bodyColor: "#cbd5e1",
              borderColor: "rgba(148, 163, 184, 0.28)",
              borderWidth: 1,
              padding: 10,
              cornerRadius: 10,
              displayColors: false,
              callbacks: {
                title: (items) => {
                  if (!items || !items.length) return "";
                  const pt = sliced[items[0].dataIndex];
                  if (!pt) return "";
                  const parts = [pt.label];
                  if (pt.date) parts.push(pt.date);
                  if (pt.sport) parts.push(pt.sport);
                  return parts.join(" • ");
                },
                label: (item) => {
                  const pt = sliced[item.dataIndex];
                  if (!pt) return "";
                  const lines = [`Bankroll: ${fmtMoney(pt.bankroll)}`];
                  if (pt.label !== "START") {
                    const pl = Number(pt.net_pl || 0);
                    const sgn = pl >= 0 ? "+" : "-";
                    lines.push(`Result: ${pt.result} (${sgn}${fmtMoney(Math.abs(pl))})`);
                  }
                  if (pt.selection) {
                    const cleanSel = stripEmojis(String(pt.selection)).trim();
                    lines.push(cleanSel.length > 44 ? cleanSel.slice(0, 41) + "..." : cleanSel);
                  }
                  const msHit = milestoneByIdx[item.dataIndex];
                  if (msHit) {
                    lines.push(`Change: ${msHit.detail}`);
                  }
                  return lines;
                }
              }
            }
          },
          scales: {
            x: {
              border: { display: false },
              grid: { display: false },
              ticks: {
                color: "#64748b",
                font: { size: 10, weight: "600" },
                maxTicksLimit: 6,
                maxRotation: 0,
                autoSkipPadding: 14,
              }
            },
            y: {
              min: yMin,
              max: yMax,
              border: { display: false },
              grid: { color: "rgba(148, 163, 184, 0.08)" },
              ticks: {
                color: "#64748b",
                font: { size: 10, weight: "600" },
                maxTicksLimit: 5,
                callback: v => "$" + Number(v).toFixed(0),
              }
            }
          }
        },
        plugins: [equityOverlayPlugin],
      });
    }

    let analyticsRange = "all";
    function openAnalyticsModal(rangeKey) {
      if (rangeKey) analyticsRange = rangeKey;
      const modal = document.getElementById("analytics-modal");
      if (modal) modal.classList.add("open");
      setAnalyticsRange(analyticsRange);
    }

    function setAnalyticsRange(rangeKey) {
      analyticsRange = rangeKey || "all";
      ["all", "30b", "7d"].forEach(k => {
        const el = document.getElementById(`an-tab-${k}`);
        if (el) el.classList.toggle("active", k === analyticsRange);
      });
      renderAnalyticsModal();
    }

    function renderAnalyticsModal() {
      const bodyEl = document.getElementById("analytics-body");
      if (!bodyEl) return;
      const allTickets = ((currentData && currentData.settled_tickets) || []).slice();
      if (!allTickets.length) {
        bodyEl.innerHTML = `<div class="empty-msg">No settled bets available for analytics yet.</div>`;
        return;
      }

      // Sort chronologically oldest -> newest by numeric BET-XXX ID for accurate streak calculation
      function betNum(t) {
        const m = String(t && t.bet_id || "").match(/(\d+)/);
        return m ? parseInt(m[1], 10) : 0;
      }
      const chrono = allTickets.slice().sort((a, b) => betNum(a) - betNum(b));

      let subset = chrono;
      if (analyticsRange === "30b") {
        subset = chrono.slice(-30);
      } else if (analyticsRange === "7d") {
        const todayStr = String((currentData && currentData.today) || "").trim();
        let cutoffStr = "";
        if (/^\d{4}-\d{2}-\d{2}$/.test(todayStr)) {
          const d0 = new Date(`${todayStr}T12:00:00Z`);
          d0.setUTCDate(d0.getUTCDate() - 6);
          cutoffStr = d0.toISOString().slice(0, 10);
        }
        subset = cutoffStr ? chrono.filter(t => String(t.date || "") >= cutoffStr) : chrono.slice(-15);
      }

      if (!subset.length) {
        bodyEl.innerHTML = `<div class="empty-msg">No settled bets in this timeframe yet.</div>`;
        return;
      }

      let wins = 0, losses = 0, pushes = 0, staked = 0, netPl = 0;
      let bestWin = null, worstLoss = null;
      let curStreakType = "", curStreakLen = 0, bestWinStreak = 0, runWinStreak = 0;
      const clvList = [];
      const bySport = {};
      const byMarket = {};

      function accBucket(map, key, resL, st, pl) {
        if (!map[key]) map[key] = { name: key, w: 0, l: 0, p: 0, staked: 0, pl: 0 };
        const b = map[key];
        if (resL === "won") { b.w++; b.staked += st; b.pl += pl; }
        else if (resL === "lost") { b.l++; b.staked += st; b.pl += pl; }
        else if (resL === "push") { b.p++; }
      }

      subset.forEach(t => {
        const resL = String(t.result || "").trim().toLowerCase();
        const st = Number(t.stake || 0);
        const pl = Number(t.net_pl || 0);
        const sp = normalizeSport(t.sport || "Other") || "Other";
        const mkt = String(t.market_type || "Other").trim() || "Other";

        if (t.clv !== null && t.clv !== undefined && !isNaN(Number(t.clv))) {
          clvList.push(Number(t.clv));
        }

        if (resL === "won") {
          wins++; staked += st; netPl += pl;
          runWinStreak++;
          if (runWinStreak > bestWinStreak) bestWinStreak = runWinStreak;
          if (curStreakType === "W") curStreakLen++;
          else { curStreakType = "W"; curStreakLen = 1; }
          if (!bestWin || pl > bestWin.pl) bestWin = { pl, id: t.bet_id, sel: t.selections };
        } else if (resL === "lost") {
          losses++; staked += st; netPl += pl;
          runWinStreak = 0;
          if (curStreakType === "L") curStreakLen++;
          else { curStreakType = "L"; curStreakLen = 1; }
          if (!worstLoss || pl < worstLoss.pl) worstLoss = { pl, id: t.bet_id, sel: t.selections };
        } else if (resL === "push") {
          pushes++;
        }
        accBucket(bySport, sp, resL, st, pl);
        accBucket(byMarket, mkt, resL, st, pl);
      });

      const decTotal = wins + losses;
      const winPct = decTotal > 0 ? (wins / decTotal) * 100 : 0;
      const roi = staked > 0 ? (netPl / staked) * 100 : 0;
      const avgStake = decTotal > 0 ? staked / decTotal : 0;
      const avgClv = clvList.length > 0 ? clvList.reduce((a, b) => a + b, 0) / clvList.length : null;
      const plColor = netPl >= 0 ? "#34d399" : "#fb7185";
      const plSign = netPl >= 0 ? "+" : "-";
      const streakTxt = curStreakType ? `${curStreakType}${curStreakLen}` : "--";
      const streakCol = curStreakType === "W" ? "#34d399" : (curStreakType === "L" ? "#fb7185" : "var(--text)");

      function renderBreakdownRows(mapObj) {
        const rows = Object.values(mapObj)
          .filter(b => (b.w + b.l + b.p) > 0)
          .sort((a, b) => b.pl - a.pl || b.w - a.w);
        if (!rows.length) return `<div class="empty-msg">No data yet.</div>`;
        const maxAbsPl = Math.max(1, ...rows.map(r => Math.abs(r.pl)));
        return `<div class="breakdown-list">${rows.map(r => {
          const dec = r.w + r.l;
          const wp = dec > 0 ? (r.w / dec) * 100 : 0;
          const rRoi = r.staked > 0 ? (r.pl / r.staked) * 100 : 0;
          const isPos = r.pl >= 0;
          const col = isPos ? "#34d399" : "#fb7185";
          const barCol = isPos ? "#10b981" : "#f43f5e";
          const sgn = isPos ? "+" : "-";
          const barW = Math.max(6, Math.min(100, Math.round((Math.abs(r.pl) / maxAbsPl) * 100)));
          const recStr = `${r.w}W-${r.l}L${r.p > 0 ? `-${r.p}P` : ""}`;
          return `
            <div class="breakdown-row">
              <div class="breakdown-top">
                <span class="breakdown-name">${esc(r.name)}</span>
                <span class="breakdown-pl" style="color:${col};">${sgn}${fmtMoney(Math.abs(r.pl))} <span style="font-size:0.74rem;font-weight:700;opacity:0.9;">(${rRoi >= 0 ? "+" : ""}${rRoi.toFixed(1)}% ROI)</span></span>
              </div>
              <div class="breakdown-sub">
                <span>${esc(recStr)} (${wp.toFixed(1)}%)</span>
                <span>Staked ${fmtMoney(r.staked)}</span>
              </div>
              <div class="breakdown-bar-bg">
                <div class="breakdown-bar-fill" style="width:${barW}%;background:${barCol};"></div>
              </div>
            </div>
          `;
        }).join("")}</div>`;
      }

      const bestWinSub = bestWin ? `Best: +${fmtMoney(bestWin.pl)} (${esc(bestWin.id)})` : "Best: --";
      const clvSub = avgClv !== null ? `Avg CLV: ${avgClv >= 0 ? "+" : ""}${avgClv.toFixed(1)}% (${clvList.length} tracked)` : `Avg Stake: ${fmtMoney(avgStake)}`;

      // Build Model & Pillar Calibration Scorecard (server-computed or clean client fallback from recent shadow plays)
      function buildPillarScorecardHtml() {
        const sh = (currentData && currentData.shadow_stats) || {};
        let sc = sh.pillar_scorecard || null;
        if (!sc || !Array.isArray(sc.pillars)) {
          const defs = [
            ["mod_ml", "ModFav ML Sweet-Spot", /ModFav ML/i],
            ["bpi_ev", "ESPN BPI/FPI +EV", /BPI\/FPI \+/i],
            ["torvik_ev", "Bart Torvik AdjEff", /Torvik AdjEff/i],
            ["l5_form", "Last-5 Form & Margin", /(?:Major L5 Form|L5 Edge|Hot L5)/i],
            ["sharp_steam", "Sharp Line Steam", /Sharp Steam/i],
            ["b2b_fatigue", "B2B / 3-in-4 Fatigue", /(?:0d-Rest B2B|3-in-4 Fatigue)/i],
            ["goalie_edge", "NHL Goalie SV% / GSAx", /(?:NHL Goalie Mismatch|Goalie GSAx)/i],
            ["home_road_split", "Home / Road Splits", /(?:Home\/Road Split|Road Warrior Split)/i],
            ["net_diff", "Season Net Differential", /Season Net-Diff/i],
            ["moneypuck_xgf", "MoneyPuck 5v5 xGF%", /MoneyPuck xGF%/i],
          ];
          const recRows = Array.isArray(sh.recent) ? sh.recent : [];
          const totalG = Number(sh.wins || 0) + Number(sh.losses || 0);
          const pillarsArr = defs.map(([k, lbl, rx]) => {
            let w = 0, l = 0, u = 0;
            recRows.forEach(r => {
              const resL = String(r.result || "").toLowerCase();
              if (resL !== "won" && resL !== "lost") return;
              if (rx.test(String(r.pillars || ""))) {
                if (resL === "won") w++; else l++;
                u += Number(r.flat_pl || 0);
              }
            });
            const dec = w + l;
            return {
              key: k, label: lbl, wins: w, losses: l, pushes: 0, total: dec,
              win_pct: dec > 0 ? Math.round((w / dec) * 1000) / 10 : 0,
              flat_units: Math.round(u * 100) / 100,
              flat_roi: dec > 0 ? Math.round((u / dec) * 1000) / 10 : 0,
              weight: 1.0, active_calibrated: false,
            };
          }).sort((a, b) => (b.total > 0) - (a.total > 0) || b.flat_units - a.flat_units);
          sc = {
            total_graded: totalG,
            min_total_graded: 25,
            min_pillar_n: 8,
            is_active: totalG >= 25,
            note: totalG >= 25 ? `Self-Calibration Active (${totalG} shadow plays)` : `Calibration warming up (${totalG}/25 graded shadow plays)`,
            pillars: pillarsArr,
          };
        }

        const totalG = Number(sc.total_graded || 0);
        const minG = Number(sc.min_total_graded || 25);
        const progPct = Math.max(0, Math.min(100, Math.round((totalG / Math.max(1, minG)) * 100)));
        const isActive = Boolean(sc.is_active);
        const badgeBg = isActive ? "rgba(16,185,129,0.16)" : "rgba(59,130,246,0.16)";
        const badgeCol = isActive ? "#34d399" : "#93c5fd";
        const badgeTxt = isActive ? "CALIBRATION ACTIVE" : `WARMING UP (${totalG}/${minG})`;
        const plB = sh.placed || {};
        const skB = sh.skipped || {};
        const shadowSummary = (Number(sh.total || 0) > 0)
          ? `<div style="display:flex;justify-content:space-between;gap:8px;flex-wrap:wrap;font-size:0.75rem;color:var(--muted);margin-top:7px;">
               <span>Shadow All: <strong style="color:var(--text);">${sh.wins || 0}W-${sh.losses || 0}L</strong> (${Number(sh.flat_units || 0) >= 0 ? "+" : ""}${Number(sh.flat_units || 0).toFixed(2)}U)</span>
               <span>Placed: <strong style="color:#34d399;">${plB.wins || 0}W-${plB.losses || 0}L</strong> • Skipped: <strong style="color:#93c5fd;">${skB.wins || 0}W-${skB.losses || 0}L</strong></span>
             </div>`
          : "";

        const activePillars = (sc.pillars || []).filter(p => Number(p.total || 0) > 0);
        const maxAbsU = Math.max(1, ...activePillars.map(p => Math.abs(Number(p.flat_units || 0))));
        const rowsHtml = activePillars.length > 0
          ? `<div class="breakdown-list">${activePillars.map(p => {
              const u = Number(p.flat_units || 0);
              const isPos = u >= 0;
              const col = isPos ? "#34d399" : "#fb7185";
              const barCol = isPos ? "#10b981" : "#f43f5e";
              const barW = Math.max(6, Math.min(100, Math.round((Math.abs(u) / maxAbsU) * 100)));
              const wt = Number(p.weight || 1.0);
              const wtBg = wt > 1.04 ? "rgba(16,185,129,0.16)" : (wt < 0.96 ? "rgba(244,63,94,0.16)" : "rgba(148,163,184,0.14)");
              const wtCol = wt > 1.04 ? "#34d399" : (wt < 0.96 ? "#fda4af" : "#cbd5e1");
              const clvTag = (p.avg_clv !== null && p.avg_clv !== undefined && Number(p.clv_n || 0) > 0)
                ? ` • CLV ${Number(p.avg_clv) >= 0 ? "+" : ""}${Number(p.avg_clv).toFixed(1)}%`
                : "";
              return `
                <div class="breakdown-row">
                  <div class="breakdown-top">
                    <span class="breakdown-name" style="display:flex;align-items:center;gap:6px;flex-wrap:wrap;">
                      ${esc(p.label)}
                      <span class="weight-badge" style="background:${wtBg};color:${wtCol};">${wt.toFixed(2)}x</span>
                    </span>
                    <span class="breakdown-pl" style="color:${col};">${isPos ? "+" : ""}${u.toFixed(2)}U <span style="font-size:0.74rem;font-weight:700;opacity:0.9;">(${Number(p.flat_roi || 0) >= 0 ? "+" : ""}${Number(p.flat_roi || 0).toFixed(1)}% ROI)</span></span>
                  </div>
                  <div class="breakdown-sub">
                    <span>${p.wins}W-${p.losses}L (${Number(p.win_pct || 0).toFixed(1)}%)${clvTag}</span>
                    <span>${p.active_calibrated ? "Auto-Weighted" : `${p.wins + p.losses}/${sc.min_pillar_n || 8} min sample`}</span>
                  </div>
                  <div class="breakdown-bar-bg">
                    <div class="breakdown-bar-fill" style="width:${barW}%;background:${barCol};"></div>
                  </div>
                </div>
              `;
            }).join("")}</div>`
          : `<div class="empty-msg">No graded pillar signals logged yet.</div>`;

        return `
          <div class="analytics-sec-title">Model &amp; Pillar Calibration</div>
          <div class="cal-status-card">
            <div style="display:flex;justify-content:space-between;align-items:center;gap:8px;flex-wrap:wrap;">
              <span style="font-size:0.80rem;font-weight:700;color:#e2e8f0;">Self-Calibrating Weights (0.65x–1.25x)</span>
              <span class="weight-badge" style="background:${badgeBg};color:${badgeCol};">${esc(badgeTxt)}</span>
            </div>
            <div class="cal-prog-bar">
              <div class="cal-prog-fill" style="width:${progPct}%;background:${isActive ? "#10b981" : "#3b82f6"};"></div>
            </div>
            ${shadowSummary}
          </div>
          ${rowsHtml}
        `;
      }

      function buildRoadmapHtml() {
        const curBr = Math.max(0, Number((currentData && currentData.bankroll) || 0));
        const milestones = [
          { amt: 75, label: "$75 Growth Mode" },
          { amt: 100, label: "$100 Even" },
          { amt: 250, label: "$250" },
          { amt: 500, label: "$500" },
          { amt: 1000, label: "$1,000 Goal" },
        ];
        const nextM = milestones.find(m => curBr < m.amt) || milestones[milestones.length - 1];
        const pctGoal = Math.max(2, Math.min(100, Math.round((curBr / 1000) * 1000) / 10));
        const needed = Math.max(0, nextM.amt - curBr);
        // Compounding estimate: avg Tier 1/2 Half-Kelly win adds ~7.5% of bankroll (Drawdown) or ~11% (Growth)
        const stepRate = curBr < 75 ? 0.075 : 0.11;
        const estNetWins = (curBr > 0 && needed > 0)
          ? Math.max(1, Math.ceil(Math.log(nextM.amt / curBr) / Math.log(1 + stepRate)))
          : 0;
        const chipsHtml = milestones.map(m => {
          const isDone = curBr >= m.amt;
          const isNext = !isDone && m.amt === nextM.amt;
          const cls = isDone ? "done" : (isNext ? "next" : "");
          return `<span class="milestone-chip ${cls}">${esc(m.label)}</span>`;
        }).join("");
        const subTxt = curBr >= 1000
          ? "Goal achieved! Bankroll has crossed $1,000.00."
          : `Next target: ${esc(nextM.label)} (+${fmtMoney(needed)} needed • ~${estNetWins} net Tier 1/2 win${estNetWins === 1 ? "" : "s"} at Half-Kelly pace)`;
        return `
          <div class="milestone-card">
            <div style="display:flex;justify-content:space-between;align-items:baseline;gap:8px;flex-wrap:wrap;">
              <span style="font-size:0.84rem;font-weight:800;color:#e2e8f0;">Road to $1,000</span>
              <span style="font-size:0.82rem;font-weight:800;color:#34d399;">${fmtMoney(curBr)} / $1,000 <span style="color:var(--muted);font-weight:600;">(${pctGoal.toFixed(1)}%)</span></span>
            </div>
            <div class="cal-prog-bar" style="margin-top:8px;">
              <div class="cal-prog-fill" style="width:${pctGoal}%;background:linear-gradient(90deg,#10b981,#3b82f6);"></div>
            </div>
            <div style="font-size:0.74rem;color:var(--muted);margin-top:6px;">${subTxt}</div>
            <div class="milestone-steps">${chipsHtml}</div>
          </div>
        `;
      }

      bodyEl.innerHTML = `
        ${buildRoadmapHtml()}
        <div class="analytics-grid">
          <div class="analytics-card">
            <div class="analytics-card-lbl">Record &amp; Win Rate</div>
            <div class="analytics-card-val">${wins}W-${losses}L${pushes > 0 ? `-${pushes}P` : ""}</div>
            <div class="analytics-card-sub">${winPct.toFixed(1)}% Win Rate</div>
          </div>
          <div class="analytics-card">
            <div class="analytics-card-lbl">Net P&amp;L &amp; ROI</div>
            <div class="analytics-card-val" style="color:${plColor};">${plSign}${fmtMoney(Math.abs(netPl))}</div>
            <div class="analytics-card-sub">${roi >= 0 ? "+" : ""}${roi.toFixed(1)}% ROI on ${fmtMoney(staked)}</div>
          </div>
          <div class="analytics-card">
            <div class="analytics-card-lbl">Streak</div>
            <div class="analytics-card-val" style="color:${streakCol};">${esc(streakTxt)}</div>
            <div class="analytics-card-sub">Best Run: W${bestWinStreak}</div>
          </div>
          <div class="analytics-card">
            <div class="analytics-card-lbl">Highlights</div>
            <div class="analytics-card-val" style="font-size:0.86rem;">${bestWinSub}</div>
            <div class="analytics-card-sub">${esc(clvSub)}</div>
          </div>
        </div>
        <div class="analytics-sec-title">By Market Type</div>
        ${renderBreakdownRows(byMarket)}
        <div class="analytics-sec-title">By Sport</div>
        ${renderBreakdownRows(bySport)}
        ${buildPillarScorecardHtml()}
      `;
    }

    function getSportDurationMinutes(sport, selections) {
      const sp = normalizeSport(sport).toUpperCase();
      let mins = 165;
      if (sp === "EPL" || sp === "UCL" || sp === "UEL" || sp === "LALIGA" || sp === "SERIEA" || sp === "BUNDESLIGA" || sp === "LIGUE1" || sp === "SOCCER" || sp === "PREMIER LEAGUE") mins = 120;
      else if (sp === "NCAAM") mins = 130;
      else if (sp === "NBA") mins = 150;
      else if (sp === "NHL") mins = 160;
      else if (sp === "MLB") mins = 175;
      else if (sp === "NFL") mins = 200;
      else if (sp === "CFB" || sp === "NCAAF") mins = 215;
      if (/\b(?:1h|1st\s*half|first\s*half)\b/i.test(String(selections || ""))) {
        mins = Math.round(mins * 0.48);
      }
      return mins;
    }

    function estimateTicketFinishMs(ticket) {
      const dateStr = String(ticket.date || (currentData && currentData.today) || "").trim();
      const sel = String(ticket.selections || "");
      const durMs = getSportDurationMinutes(ticket.sport, sel) * 60000;
      let baseDayMs = Date.now();
      if (/^\d{4}-\d{2}-\d{2}$/.test(dateStr)) {
        const parsedDay = Date.parse(`${dateStr}T00:00:00-05:00`);
        if (!isNaN(parsedDay)) baseDayMs = parsedDay;
      }
      const tm = sel.match(/(\d{1,2}):(\d{2})\s*(AM|PM)/i);
      if (tm) {
        let hr = parseInt(tm[1], 10);
        const min = parseInt(tm[2], 10);
        const ampm = tm[3].toUpperCase();
        if (ampm === "PM" && hr !== 12) hr += 12;
        if (ampm === "AM" && hr === 12) hr = 0;
        const startMs = baseDayMs + (hr * 60 + min) * 60000;
        return startMs + durMs;
      }
      // Fallback if no time in selection: place after dated timed tickets for that day
      return baseDayMs + 24 * 3600000 + durMs;
    }

    function estimateLiveEspnFinish(match, ticket) {
      const state = match.status?.type?.state || "";
      const nowMs = Date.now();
      const durMins = getSportDurationMinutes(ticket.sport, ticket.selections);
      const is1H = /\b(?:1h|1st\s*half|first\s*half)\b/i.test(String(ticket.selections || ""));

      if (state === "post") {
        // Already finished (awaiting settlement) -> very top
        const endTs = match.date ? Date.parse(match.date) : nowMs;
        return { rank: 0, estFinishMs: isNaN(endTs) ? nowMs : endTs };
      }

      if (state === "in") {
        const sp = normalizeSport(ticket.sport).toUpperCase();
        const period = Number(match.status?.period || 1);
        const clockSec = Number(match.status?.clock || 0);
        const detail = String(match.status?.type?.shortDetail || match.status?.type?.detail || "").toLowerCase();

        // Soccer counts UP to 90'+
        if (sp === "EPL" || sp === "UCL" || sp === "UEL" || sp === "LALIGA" || sp === "SERIEA" || sp === "BUNDESLIGA" || sp === "LIGUE1" || sp === "SOCCER" || sp === "PREMIER LEAGUE") {
          if (detail.includes("ht") || detail.includes("half")) {
            return { rank: 1, estFinishMs: nowMs + (is1H ? 0 : 60) * 60000 };
          }
          const minMatch = detail.match(/(\d{1,3})/);
          const elapsed = minMatch ? parseInt(minMatch[1], 10) : Math.floor(clockSec / 60);
          const target = is1H ? 47 : 96;
          const remReal = Math.max(1, target - elapsed);
          return { rank: 1, estFinishMs: nowMs + remReal * 60000 };
        }

        // Timed period sports (NCAAM/NBA/NHL/NFL/CFB)
        let regPeriods = 4, periodLenSec = 900, realPerGameMin = 3.2;
        if (sp === "NCAAM") { regPeriods = 2; periodLenSec = 1200; realPerGameMin = 3.2; }
        else if (sp === "NBA") { regPeriods = 4; periodLenSec = 720; realPerGameMin = 3.1; }
        else if (sp === "NHL") { regPeriods = 3; periodLenSec = 1200; realPerGameMin = 2.6; }
        else if (sp === "NFL" || sp === "CFB" || sp === "NCAAF") { regPeriods = 4; periodLenSec = 900; realPerGameMin = 3.4; }

        if (is1H) {
          const halfEndPeriod = Math.ceil(regPeriods / 2);
          if (period > halfEndPeriod || detail.includes("half")) {
            return { rank: 0, estFinishMs: nowMs };
          }
          const remGameSec = Math.max(0, halfEndPeriod - period) * periodLenSec + clockSec;
          return { rank: 1, estFinishMs: nowMs + Math.max(1, (remGameSec / 60) * realPerGameMin) * 60000 };
        }

        if (period > regPeriods) {
          // Overtime -> finishes very soon
          const otRemMin = Math.max(1, (clockSec / 60) * realPerGameMin);
          return { rank: 1, estFinishMs: nowMs + otRemMin * 60000 };
        }
        const remPeriodsAfter = Math.max(0, regPeriods - period);
        const remGameMin = (remPeriodsAfter * periodLenSec + clockSec) / 60;
        const intermissionMin = detail.includes("half") ? 12 : (remPeriodsAfter > 0 ? remPeriodsAfter * 3 : 0);
        const remRealMin = Math.max(1, remGameMin * realPerGameMin + intermissionMin);
        return { rank: 1, estFinishMs: nowMs + remRealMin * 60000 };
      }

      // Upcoming game ("pre"): use ESPN exact UTC start time + typical game duration
      const startMs = match.date ? Date.parse(match.date) : NaN;
      if (!isNaN(startMs)) {
        return { rank: 2, estFinishMs: startMs + durMins * 60000 };
      }
      return { rank: 2, estFinishMs: estimateTicketFinishMs(ticket) };
    }

    function sortPendingByFinish(list) {
      list.sort((a, b) => {
        const rA = a.__finishRank != null ? a.__finishRank : 2;
        const rB = b.__finishRank != null ? b.__finishRank : 2;
        if (rA !== rB) return rA - rB;
        const fA = a.__estFinishMs != null ? a.__estFinishMs : Number.MAX_SAFE_INTEGER;
        const fB = b.__estFinishMs != null ? b.__estFinishMs : Number.MAX_SAFE_INTEGER;
        if (fA !== fB) return fA - fB;
        return (a.__origIdx || 0) - (b.__origIdx || 0);
      });
    }

    function normTeamStr(s) {
      return String(s || "").toLowerCase().replace(/[^a-z0-9\s]/g, " ").replace(/\s+/g, " ").trim();
    }

    function matchCompetitorForPick(away, home, teamText) {
      const normPick = normTeamStr(teamText);
      if (!normPick) return null;
      const pickTokens = normPick.split(" ").filter(w => w.length >= 3);

      function scoreComp(c) {
        const tm = c.team || {};
        const aliases = [tm.displayName, tm.shortDisplayName, tm.location, tm.name, tm.abbreviation]
          .map(normTeamStr)
          .filter(Boolean);
        let best = 0;
        for (const a of aliases) {
          if (a.length <= 3) {
            if (a.length >= 2 && new RegExp(`\\b${a}\\b`).test(normPick)) {
              best = Math.max(best, a.length + 1);
            }
          } else if (normPick.includes(a)) {
            best = Math.max(best, a.length + 10);
          } else if (normPick.length >= 4 && a.includes(normPick)) {
            best = Math.max(best, normPick.length + 6);
          }
        }
        if (best === 0 && pickTokens.length > 0) {
          const dispTokens = new Set(normTeamStr(tm.displayName).split(" ").filter(w => w.length >= 3));
          let hits = 0;
          pickTokens.forEach(w => { if (dispTokens.has(w)) hits++; });
          if (hits > 0) best = hits * 3;
        }
        return best;
      }

      const aScore = scoreComp(away);
      const hScore = scoreComp(home);
      if (aScore > hScore && aScore > 0) return { picked: away, opp: home };
      if (hScore > aScore && hScore > 0) return { picked: home, opp: away };
      return null;
    }

    function evaluateLiveTicketTrend(match, ticket) {
      const state = match.status?.type?.state || "";
      if (state !== "in" && state !== "post") return null;
      const comp = (match.competitions || [])[0];
      if (!comp) return null;
      const away = (comp.competitors || []).find(c => c.homeAway === "away");
      const home = (comp.competitors || []).find(c => c.homeAway === "home");
      if (!away || !home) return null;

      // Skip multi-leg parlays / SGPs
      const bType = String(ticket.bet_type || "").toLowerCase();
      if (bType.includes("parlay") || bType.includes("sgp") || bType.includes("teaser")) return null;

      let rawSel = String(ticket.selections || "").trim();
      if (!rawSel) return null;

      // Strip leading matchup prefix before em-dash / en-dash (e.g. "• Away @ Home (CBB) — Pick -5.5")
      const dashParts = rawSel.split(/\s*[—–]\s*/);
      let pickPart = rawSel;
      if (dashParts.length >= 2 && (/@|\bvs\.?\b/i.test(dashParts[0]))) {
        pickPart = dashParts.slice(1).join(" — ").trim();
      }
      // Reject obvious multi-leg separators
      if (/\s\+\s|[;|]/.test(pickPart)) return null;

      // Strip parenthetical time / odds / league tags like "(4:00 PM EST)", "(-110)", "(NCAAM)"
      const cleanPick = pickPart
        .replace(/\(\s*\d{1,2}:\d{2}\s*[AP]M[^)]*\)/gi, " ")
        .replace(/\(\s*[+-]\d{3,4}\s*\)/g, " ")
        .replace(/\(\s*(?:CBB|NCAAB|NCAAM|NBA|NHL|NFL|CFB|NCAAF|EPL|UCL|LALIGA|LA\s*LIGA|MLB|SOCCER|ATP|WTA)\s*\)/gi, " ")
        .replace(/\s+/g, " ")
        .trim();

      // Skip player props (team scoreboard cannot grade player stats)
      if (/\b(points|pts|rebounds|reb|assists|ast|shots|sog|goals|yards|yds|touchdowns|tds?|passing|rushing|receiving|pra|3pm|threes|strikeouts|saves|hits|bases|blocks|steals)\b/i.test(cleanPick)) {
        return null;
      }

      const sp = normalizeSport(ticket.sport).toUpperCase();
      const is1H = /\b(?:1h|1st\s*half|first\s*half)\b/i.test(cleanPick);
      const period = Number(match.status?.period || 1);
      const clockSec = Number(match.status?.clock || 0);
      const detailLow = String(match.status?.type?.shortDetail || match.status?.type?.detail || "").toLowerCase();

      function getScore(c) {
        if (is1H && Array.isArray(c.linescores) && c.linescores.length > 0) {
          const halfPeriods = (sp === "NCAAM") ? 1 : ((sp === "NBA" || sp === "NFL" || sp === "CFB" || sp === "NCAAF") ? 2 : 1);
          if (state === "post" || period > halfPeriods || detailLow.includes("half")) {
            let sum = 0;
            for (let i = 0; i < Math.min(halfPeriods, c.linescores.length); i++) {
              sum += Number(c.linescores[i]?.value || 0);
            }
            return sum;
          }
        }
        return Number(c.score || 0);
      }

      const aPts = getScore(away);
      const hPts = getScore(home);
      if (isNaN(aPts) || isNaN(hPts)) return null;

      const fmtSigned = (n) => {
        const rounded = Math.round(n * 10) / 10;
        return (rounded > 0 ? "+" : "") + rounded;
      };

      // 1. Game Totals (Over / Under)
      const totMatch = cleanPick.match(/\b(over|under)\s+(\d+(?:\.\d+)?)\b/i)
        || cleanPick.match(/(?:^|\s)([ou])\s*(\d+(?:\.\d+)?)\b/i);
      if (totMatch && !/\b(?:team\s*total|tt)\b/i.test(cleanPick)) {
        const isOver = totMatch[1].toLowerCase().startsWith("o");
        const line = parseFloat(totMatch[2]);
        if (!isNaN(line) && line >= 1.5) {
          const total = aPts + hPts;
          const halfOver = is1H && (state === "post" || detailLow.includes("half") || period > (sp === "NCAAM" ? 1 : 2));
          if (state === "post" || halfOver) {
            if (total === line) return { status: "push", note: `Push (${total})`, coverMargin: 0, isTotal: true, isOver, isFinal: true };
            const won = isOver ? total > line : total < line;
            return { status: won ? "win" : "loss", note: `${total} vs ${isOver ? "O" : "U"}${line}`, coverMargin: isOver ? (total - line) : (line - total), isTotal: true, isOver, isFinal: true };
          }
          if (isOver && total > line) return { status: "win", note: `Cashed (${total})`, coverMargin: total - line, isCashedOver: true, isTotal: true, isOver: true };
          if (!isOver && total > line) return { status: "loss", note: `Over (${total})`, coverMargin: line - total, isTotal: true, isOver: false };

          // Live pace projection
          let elapsedFrac = 0;
          if (sp === "EPL" || sp === "UCL" || sp === "UEL" || sp === "LALIGA" || sp === "SERIEA" || sp === "BUNDESLIGA" || sp === "LIGUE1" || sp === "SOCCER" || sp === "PREMIER LEAGUE") {
            const minM = detailLow.match(/(\d{1,3})/);
            const elapsedMin = minM ? parseInt(minM[1], 10) : Math.floor(clockSec / 60);
            elapsedFrac = Math.min(1, elapsedMin / (is1H ? 45 : 90));
          } else {
            let regP = 4, pLen = 900;
            if (sp === "NCAAM") { regP = 2; pLen = 1200; }
            else if (sp === "NBA") { regP = 4; pLen = 720; }
            else if (sp === "NHL") { regP = 3; pLen = 1200; }
            const targetP = is1H ? Math.ceil(regP / 2) : regP;
            const totalSec = targetP * pLen;
            const completedSec = Math.max(0, Math.min(period - 1, targetP)) * pLen;
            const curElapsed = period <= targetP ? Math.max(0, pLen - clockSec) : 0;
            elapsedFrac = Math.min(1, (completedSec + curElapsed) / totalSec);
          }
          if (elapsedFrac >= 0.05) {
            const proj = total / elapsedFrac;
            const rawMargin = isOver ? (total - line) : (line - total);
            if (Math.abs(proj - line) < 0.05) return { status: "push", note: `Pace ${proj.toFixed(1)}`, coverMargin: rawMargin, isTotal: true, isOver };
            const trendingWin = isOver ? proj > line : proj < line;
            return { status: trendingWin ? "win" : "loss", note: `Pace ${proj.toFixed(1)}`, coverMargin: rawMargin, isTotal: true, isOver };
          }
          return null;
        }
      }

      // 2. Spread (e.g. "Ole Miss Rebels -5.5", "Oregon State +6.5", "Team PK")
      const spreadMatch = cleanPick.match(/(?:^|\s)([+-]\d+(?:\.\d+)?)(?:\s|$)/)
        || cleanPick.match(/\b(pk|pick(?:\s*'?\s*em)?)\b/i);
      if (spreadMatch) {
        const rawVal = spreadMatch[1].toLowerCase();
        const spreadVal = (rawVal === "pk" || rawVal.startsWith("pick")) ? 0 : parseFloat(rawVal);
        if (!isNaN(spreadVal) && Math.abs(spreadVal) < 60) {
          const teamText = cleanPick.slice(0, spreadMatch.index)
            .replace(/\b(?:1h|1st\s*half|first\s*half|spread|puck\s*line|run\s*line|alt(?:ernate)?)\b/gi, " ")
            .trim();
          const matched = matchCompetitorForPick(away, home, teamText);
          if (matched) {
            const pickedScore = matched.picked === away ? aPts : hPts;
            const oppScore = matched.opp === away ? aPts : hPts;
            const coverMargin = pickedScore - oppScore + spreadVal;
            if (coverMargin > 0) return { status: "win", note: `Covering (${fmtSigned(coverMargin)})`, coverMargin };
            if (coverMargin < 0) return { status: "loss", note: `Trailing (${fmtSigned(coverMargin)})`, coverMargin };
            return { status: "push", note: "On number", coverMargin: 0 };
          }
        }
      }

      // 3. Moneyline (e.g. "Belmont Bruins ML", "Chiefs Moneyline", "Arsenal to win")
      const mlMatch = cleanPick.match(/\b(ml|moneyline|to\s+win)\b/i);
      const teamCandidate = (mlMatch ? cleanPick.slice(0, mlMatch.index) : cleanPick)
        .replace(/\b(?:1h|1st\s*half|first\s*half|3-way|3\s*way)\b/gi, " ")
        .trim();
      const matchedMl = matchCompetitorForPick(away, home, teamCandidate);
      if (matchedMl) {
        const pickedScore = matchedMl.picked === away ? aPts : hPts;
        const oppScore = matchedMl.opp === away ? aPts : hPts;
        const margin = pickedScore - oppScore;
        if (margin > 0) return { status: "win", note: `Ahead (+${margin})`, coverMargin: margin };
        if (margin < 0) return { status: "loss", note: `Behind (${margin})`, coverMargin: margin };
        if (state === "post") {
          const isSoccer = (sp === "EPL" || sp === "UCL" || sp === "UEL" || sp === "LALIGA" || sp === "SERIEA" || sp === "BUNDESLIGA" || sp === "LIGUE1" || sp === "SOCCER" || sp === "PREMIER LEAGUE");
          return isSoccer
            ? { status: "loss", note: "Tied (Final)", coverMargin: 0 }
            : { status: "push", note: "Tied (Push)", coverMargin: 0 };
        }
        return { status: "push", note: "Tied", coverMargin: 0 };
      }

      return null;
    }

    function isTicketFinalForSettlement(match, ticket) {
      if (!match) return false;
      const st = match.status?.type || {};
      const state = st.state || "";
      if (state === "post" || st.completed === true) return true;
      // Allow 1H straight bets to settle once the 1st half is officially over and linescores exist
      const sel = String((ticket && ticket.selections) || "");
      if (/\b(?:1h|1st\s*half|first\s*half)\b/i.test(sel) && state === "in") {
        const sp = normalizeSport(ticket && ticket.sport).toUpperCase();
        const period = Number(match.status?.period || 1);
        const detailLow = String(st.shortDetail || st.detail || "").toLowerCase();
        const halfPeriods = (sp === "NCAAM") ? 1 : ((sp === "NBA" || sp === "NFL" || sp === "CFB" || sp === "NCAAF") ? 2 : 1);
        const comp = (match.competitions || [])[0];
        const comps = (comp && comp.competitors) || [];
        const hasLines = comps.length === 2 && comps.every(c => Array.isArray(c.linescores) && c.linescores.length >= halfPeriods);
        if (hasLines && (period > halfPeriods || detailLow.includes("half"))) {
          return true;
        }
      }
      return false;
    }

    function evaluateBlowoutAnticipation(match, ticket, trend) {
      if (!match || !trend || trend.status !== "win") return { anticipated: false, reason: "" };
      if (isTicketFinalForSettlement(match, ticket)) {
        return { anticipated: true, reason: "Final (awaiting settle)" };
      }
      if (trend.isCashedOver) {
        return { anticipated: true, reason: "Over already cashed" };
      }
      const st = match.status?.type || {};
      if ((st.state || "") !== "in") return { anticipated: false, reason: "" };

      const coverMargin = Number(trend.coverMargin);
      if (isNaN(coverMargin) || coverMargin <= 0) return { anticipated: false, reason: "" };

      const sp = normalizeSport(ticket && ticket.sport).toUpperCase();
      const sel = String((ticket && ticket.selections) || "");
      const is1H = /\b(?:1h|1st\s*half|first\s*half)\b/i.test(sel);
      const period = Number(match.status?.period || 1);
      const clockSec = Number(match.status?.clock || 0);
      const detailLow = String(st.shortDetail || st.detail || "").toLowerCase();
      const isUnder = Boolean(trend.isTotal && !trend.isOver);
      const marginTxt = `+${Math.round(coverMargin * 10) / 10}`;

      if (sp === "EPL" || sp === "UCL" || sp === "UEL" || sp === "LALIGA" || sp === "SERIEA" || sp === "BUNDESLIGA" || sp === "LIGUE1" || sp === "SOCCER" || sp === "PREMIER LEAGUE") {
        const minM = detailLow.match(/(\d{1,3})/);
        const elapsedMin = minM ? parseInt(minM[1], 10) : Math.floor(clockSec / 60);
        const targetMin = is1H ? 45 : 90;
        const remMin = Math.max(0, targetMin - elapsedMin);
        const hit = (remMin <= 12 && coverMargin >= 2.5) || (remMin <= 6 && coverMargin >= 1.5);
        return hit ? { anticipated: true, reason: `Blowout (${marginTxt}, ${remMin}m left)` } : { anticipated: false, reason: "" };
      }

      if (sp === "MLB") {
        if (is1H) return { anticipated: false, reason: "" };
        const hit = (period >= 9 && coverMargin >= 4) || (period >= 8 && coverMargin >= 6);
        return hit ? { anticipated: true, reason: `Blowout (${marginTxt}, Inn ${period})` } : { anticipated: false, reason: "" };
      }

      let regP = 4, pLen = 900;
      if (sp === "NCAAM") { regP = 2; pLen = 1200; }
      else if (sp === "NBA") { regP = 4; pLen = 720; }
      else if (sp === "NHL") { regP = 3; pLen = 1200; }
      const targetP = is1H ? Math.ceil(regP / 2) : regP;
      const remSec = period <= targetP
        ? Math.max(0, targetP - period) * pLen + Math.max(0, clockSec)
        : Math.max(0, clockSec);
      const remMin = remSec / 60;

      let hit = false;
      if (sp === "NBA") {
        hit = isUnder
          ? ((remMin <= 5 && coverMargin >= 24) || (remMin <= 3 && coverMargin >= 18) || (remMin <= 1.5 && coverMargin >= 12))
          : ((remMin <= 5 && coverMargin >= 18) || (remMin <= 3 && coverMargin >= 14) || (remMin <= 1.5 && coverMargin >= 10));
      } else if (sp === "NCAAM") {
        hit = isUnder
          ? ((remMin <= 5 && coverMargin >= 22) || (remMin <= 3 && coverMargin >= 16) || (remMin <= 1.5 && coverMargin >= 11))
          : ((remMin <= 5 && coverMargin >= 16) || (remMin <= 3 && coverMargin >= 12) || (remMin <= 1.5 && coverMargin >= 9));
      } else if (sp === "NFL" || sp === "CFB" || sp === "NCAAF") {
        hit = isUnder
          ? ((remMin <= 4 && coverMargin >= 17) || (remMin <= 2 && coverMargin >= 11))
          : ((remMin <= 6 && coverMargin >= 17) || (remMin <= 3 && coverMargin >= 14) || (remMin <= 1.5 && coverMargin >= 10));
      } else if (sp === "NHL") {
        hit = isUnder
          ? ((remMin <= 4 && coverMargin >= 3.5) || (remMin <= 2 && coverMargin >= 2.5))
          : ((remMin <= 6 && coverMargin >= 3.5) || (remMin <= 3 && coverMargin >= 2.5) || (remMin <= 1.5 && coverMargin >= 1.5));
      }

      return hit
        ? { anticipated: true, reason: `Blowout (${marginTxt}, ${remMin.toFixed(1)}m left)` }
        : { anticipated: false, reason: "" };
    }

    const openPendingCards = new Set();
    function togglePendingCard(betKey) {
      if (openPendingCards.has(betKey)) openPendingCards.delete(betKey);
      else openPendingCards.add(betKey);
      renderPendingList(window.__pendingTickets || []);
    }

    function renderPendingList(pend) {
      const pList = document.getElementById("pending-list");
      const list = Array.isArray(pend) ? pend.slice() : [];
      // Show live/final games first, then upcoming minimized tickets
      list.sort((a, b) => {
        const ra = (a.__espnState === "in" || a.__espnState === "post") ? 0 : 1;
        const rb = (b.__espnState === "in" || b.__espnState === "post") ? 0 : 1;
        if (ra !== rb) return ra - rb;
        return (a.__estFinishMs || 0) - (b.__estFinishMs || 0);
      });
      window.__pendingTickets = list;
      if (list.length === 0) {
        pList.innerHTML = `<div class="empty-msg">No active pending bets right now.</div>`;
        return;
      }
      pList.innerHTML = list.map((t, idx) => {
        const betKey = String(t.bet_id || idx);
        const safeKey = esc(betKey).replace(/'/g, "\\'");
        const isLiveOrFinal = (t.__espnState === "in" || t.__espnState === "post");
        const isExpanded = isLiveOrFinal || openPendingCards.has(betKey);

        if (!isExpanded) {
          const spLbl = normalizeSport(t.sport);
          const timeNote = t.__liveText || `Placed ${t.date}`;
          return `
          <div class="bet-item bet-minimized" onclick="togglePendingCard('${safeKey}')">
            <div class="bet-min-row">
              <div class="bet-min-left">
                <div class="bet-min-title">${esc(t.bet_id)} &bull; ${esc(t.selections)}</div>
                <div class="bet-min-sub">${esc(spLbl)} &bull; ${esc(t.odds)} &bull; <span id="live-score-${idx}">${esc(timeNote)}</span></div>
              </div>
              <div class="bet-min-right">
                <span class="pill pill-amber">${fmtMoney(t.stake)} &rarr; ${fmtMoney(t.payout)}</span>
                <span class="bet-min-caret">&#9662;</span>
              </div>
            </div>
          </div>
          `;
        }

        const clvBadge = (t.clv !== null && t.clv !== undefined)
          ? ` <span class="pill ${t.clv >= 0 ? "pill-green" : "pill-red"}">CLV ${t.clv >= 0 ? "+" : ""}${t.clv}%</span>`
          : "";
        const trendCls = t.__trend === "win"
          ? " trend-win"
          : (t.__trend === "loss" ? " trend-loss" : (t.__trend === "push" ? " trend-push" : ""));
        const liveStyle = `font-weight:700;color:${t.__liveColor || "#60a5fa"};`;
        const minBtn = !isLiveOrFinal
          ? `<button class="btn-mini" onclick="event.stopPropagation(); togglePendingCard('${safeKey}')">Minimize &#9652;</button>`
          : "";
        let propTrackHtml = "";
        if (t.__propProgress) {
          const pr = t.__propProgress;
          const barCol = pr.status === "win" ? "#10b981" : (pr.status === "loss" ? "#f43f5e" : "#f59e0b");
          const statCol = pr.status === "win" ? "#34d399" : (pr.status === "loss" ? "#fb7185" : "#fbbf24");
          const dirLbl = pr.isOver ? "Over" : "Under";
          propTrackHtml = `
            <div class="prop-track">
              <div class="prop-track-head">
                <span><strong>${esc(pr.playerLabel)}</strong> &bull; ${pr.currentVal} / ${pr.line} ${esc(pr.statLabel)} (${dirLbl})</span>
                <span style="color:${statCol};font-weight:700;">${esc(pr.statusNote)}</span>
              </div>
              <div class="prop-bar-bg">
                <div class="prop-bar-fill" style="width:${Math.min(100, Math.max(0, pr.pct)).toFixed(1)}%;background:${barCol};"></div>
              </div>
            </div>
          `;
        }
        return `
        <div class="bet-item${trendCls}">
          <div class="bet-top">
            <div class="bet-title">${esc(t.bet_id)} • ${esc(t.selections)}</div>
            <div><span class="pill pill-amber">${esc(t.odds)} | ${fmtMoney(t.stake)} &rarr; ${fmtMoney(t.payout)}</span>${clvBadge}</div>
          </div>
          <div class="bet-meta" style="display:flex;justify-content:space-between;flex-wrap:wrap;gap:6px;">
            <span>${esc(normalizeSport(t.sport))} &bull; ${esc(t.bet_type)} &bull; Placed ${esc(t.date)}</span>
            <span id="live-score-${idx}" style="${liveStyle}">${esc(t.__liveText || "")}</span>
          </div>
          ${propTrackHtml}
          <div class="bet-actions">
            <button class="btn-mini" onclick="openEditModal(window.__pendingTickets[${idx}])">Edit / Cash Out</button>
            ${minBtn}
          </div>
        </div>
      `;
      }).join("");
    }

    function formatEspnTimeEst(isoDateStr) {
      if (!isoDateStr) return "";
      const dt = new Date(isoDateStr);
      if (isNaN(dt.getTime())) return "";
      try {
        const parts = new Intl.DateTimeFormat("en-US", {
          timeZone: "America/New_York",
          hour: "numeric",
          minute: "2-digit",
          hour12: true,
        }).format(dt);
        return `${parts} EST`;
      } catch (e) {
        return "";
      }
    }

    function findEspnMatchForText(evts, textLower) {
      const hay = String(textLower || "").toLowerCase();
      if (!hay) return null;
      let bestEv = null;
      let bestScore = 0;

      for (const ev of (evts || [])) {
        const comp = (ev.competitions || [])[0];
        if (!comp) continue;
        let evScore = 0;
        for (const c of (comp.competitors || [])) {
          const display = (c.team?.displayName || "").toLowerCase();
          const shortN = (c.team?.shortDisplayName || "").toLowerCase();
          const loc = (c.team?.location || "").toLowerCase();
          const name = (c.team?.name || "").toLowerCase();
          const abbr = (c.team?.abbreviation || "").toLowerCase();
          let tmBest = 0;
          if (display && hay.includes(display)) {
            tmBest = Math.max(tmBest, 100 + display.length);
          }
          for (const cand of [shortN, loc, name]) {
            if (cand && cand.length > 2) {
              const escC = cand.replace(/[.*+?^${}()|[\]\\]/g, "\\$&");
              if (new RegExp(`\\b${escC}\\b`).test(hay)) {
                tmBest = Math.max(tmBest, 50 + cand.length);
              } else if (hay.includes(cand)) {
                tmBest = Math.max(tmBest, 20 + cand.length);
              }
            }
          }
          if (abbr && abbr.length >= 3) {
            const escA = abbr.replace(/[.*+?^${}()|[\]\\]/g, "\\$&");
            if (new RegExp(`\\b${escA}\\b`).test(hay)) {
              tmBest = Math.max(tmBest, 35 + abbr.length);
            }
          }
          evScore += tmBest;
        }
        if (evScore > bestScore) {
          bestScore = evScore;
          bestEv = ev;
        }
      }
      return bestEv;
    }

    const ESPN_SPORT_ENDPOINTS = {
      "NBA": "https://site.api.espn.com/apis/site/v2/sports/basketball/nba/scoreboard",
      "NHL": "https://site.api.espn.com/apis/site/v2/sports/hockey/nhl/scoreboard",
      "NFL": "https://site.api.espn.com/apis/site/v2/sports/football/nfl/scoreboard",
      "CFB": "https://site.api.espn.com/apis/site/v2/sports/football/college-football/scoreboard?groups=80&limit=500",
      "NCAAF": "https://site.api.espn.com/apis/site/v2/sports/football/college-football/scoreboard?groups=80&limit=500",
      "NCAAM": "https://site.api.espn.com/apis/site/v2/sports/basketball/mens-college-basketball/scoreboard?groups=50&limit=500",
      "EPL": "https://site.api.espn.com/apis/site/v2/sports/soccer/eng.1/scoreboard",
      "SOCCER": "https://site.api.espn.com/apis/site/v2/sports/soccer/eng.1/scoreboard",
      "PREMIER LEAGUE": "https://site.api.espn.com/apis/site/v2/sports/soccer/eng.1/scoreboard",
      "UCL": "https://site.api.espn.com/apis/site/v2/sports/soccer/uefa.champions/scoreboard",
      "UEL": "https://site.api.espn.com/apis/site/v2/sports/soccer/uefa.europa/scoreboard",
      "LALIGA": "https://site.api.espn.com/apis/site/v2/sports/soccer/esp.1/scoreboard",
      "LA LIGA": "https://site.api.espn.com/apis/site/v2/sports/soccer/esp.1/scoreboard",
      "SERIEA": "https://site.api.espn.com/apis/site/v2/sports/soccer/ita.1/scoreboard",
      "BUNDESLIGA": "https://site.api.espn.com/apis/site/v2/sports/soccer/ger.1/scoreboard",
      "LIGUE1": "https://site.api.espn.com/apis/site/v2/sports/soccer/fra.1/scoreboard",
    };

    const ESPN_SUMMARY_BASE_BY_SPORT = {
      "NBA": "https://site.api.espn.com/apis/site/v2/sports/basketball/nba/summary?event=",
      "NCAAM": "https://site.api.espn.com/apis/site/v2/sports/basketball/mens-college-basketball/summary?event=",
      "NHL": "https://site.api.espn.com/apis/site/v2/sports/hockey/nhl/summary?event=",
      "NFL": "https://site.api.espn.com/apis/site/v2/sports/football/nfl/summary?event=",
      "CFB": "https://site.api.espn.com/apis/site/v2/sports/football/college-football/summary?event=",
      "NCAAF": "https://site.api.espn.com/apis/site/v2/sports/football/college-football/summary?event=",
    };

    function parsePlayerPropTicket(ticket) {
      const sel = String((ticket && ticket.selections) || "").trim();
      const sp = normalizeSport(ticket && ticket.sport).toUpperCase();
      if (!sel || !ESPN_SUMMARY_BASE_BY_SPORT[sp]) return null;
      const bt = String((ticket && ticket.bet_type) || "").toLowerCase();
      if (bt.includes("parlay") || bt.includes("sgp")) return null;

      // Strip trailing time/matchup parentheticals for stat/player parsing (keep original for fallback)
      const cleaned = sel
        .replace(/\([+-]\d{3,4}\)/g, " ")
        .replace(/\([^)]*(?:AM|PM|EST|EDT|CST|PST|@|vs\.?)[^)]*\)/gi, " ")
        .replace(/\[[^\]]*\]/g, " ")
        .replace(/\s+/g, " ")
        .trim();

      const ouMatch = cleaned.match(/\b(over|under)\s+(\d+(?:\.\d+)?)\b/i);
      if (!ouMatch) return null;
      const isOver = ouMatch[1].toLowerCase() === "over";
      const line = parseFloat(ouMatch[2]);
      if (isNaN(line) || line < 0.5) return null;

      const low = cleaned.toLowerCase();
      let statKey = "", statLabel = "";
      if (/\b(?:pass(?:ing)?)\s*(?:yards?|yds?)\b/.test(low)) { statKey = "PASS_YDS"; statLabel = "Pass Yds"; }
      else if (/\b(?:rush(?:ing)?)\s*(?:yards?|yds?)\b/.test(low)) { statKey = "RUSH_YDS"; statLabel = "Rush Yds"; }
      else if (/\b(?:rec(?:eiving)?)\s*(?:yards?|yds?)\b/.test(low)) { statKey = "REC_YDS"; statLabel = "Rec Yds"; }
      else if (/\b(?:pass(?:ing)?)\s*(?:tds?|touchdowns?)\b/.test(low)) { statKey = "PASS_TD"; statLabel = "Pass TD"; }
      else if (/\b(?:rush(?:ing)?)\s*att(?:empts)?|\bcarries\b/.test(low)) { statKey = "CAR"; statLabel = "Rush Att"; }
      else if (/\breceptions?\b/.test(low)) { statKey = "REC"; statLabel = "Rec"; }
      else if (/\b(?:pts\s*\+\s*reb\s*\+\s*ast|pts,\s*reb,?\s*&?\s*ast|pra|points\s*\+\s*rebounds\s*\+\s*assists)\b/.test(low)) { statKey = "PRA"; statLabel = "PRA"; }
      else if (/\b(?:pts\s*\+\s*reb|points\s*\+\s*rebounds)\b/.test(low)) { statKey = "PR"; statLabel = "Pts+Reb"; }
      else if (/\b(?:pts\s*\+\s*ast|points\s*\+\s*assists)\b/.test(low)) { statKey = "PA"; statLabel = "Pts+Ast"; }
      else if (/\b(?:reb\s*\+\s*ast|rebounds\s*\+\s*assists)\b/.test(low)) { statKey = "RA"; statLabel = "Reb+Ast"; }
      else if (/\b(?:shots?\s*on\s*goal|sog)\b/.test(low)) { statKey = "SOG"; statLabel = "SOG"; }
      else if (/\b(?:3-?pointers?|3-?point\s*field\s*goals?|3pm|threes)\b/.test(low)) { statKey = "3PM"; statLabel = "3PM"; }
      else if (/\brebounds?\b|\brebs?\b/.test(low)) { statKey = "REB"; statLabel = "Reb"; }
      else if (/\bassists?\b|\basts?\b/.test(low)) { statKey = "AST"; statLabel = "Ast"; }
      else if (/\bgoals?\b/.test(low) && sp === "NHL") { statKey = "G"; statLabel = "Goals"; }
      else if (/\b(?:points?|pts)\b/.test(low)) { statKey = "PTS"; statLabel = "Pts"; }
      else return null;

      // Extract player name before "Total ..." or before "Over/Under"
      let beforeOu = cleaned.slice(0, ouMatch.index).trim();
      beforeOu = beforeOu
        .replace(/\b(?:total|player|passing|rushing|receiving|pass|rush|rec|yards?|yds?|touchdowns?|tds?|receptions?|attempts?|carries|points?|pts|rebounds?|rebs?|assists?|asts?|3-?point(?:ers?)?|field\s*goals?|3pm|threes|shots?\s*on\s*goal|sog|pra|goals?)\b/gi, " ")
        .replace(/[,+&\-–—:•]+/g, " ")
        .replace(/\s+/g, " ")
        .trim();

      return { playerName: beforeOu, isOver, line, statKey, statLabel, sport: sp };
    }

    function _normPropName(s) {
      return String(s || "")
        .normalize("NFD")
        .replace(/[\u0300-\u036f]/g, "")
        .toLowerCase()
        .replace(/[^a-z0-9\s]/g, " ")
        .replace(/\b(?:jr|sr|ii|iii|iv)\b/g, " ")
        .replace(/\s+/g, " ")
        .trim();
    }

    function _namesMatchProp(targetName, candidateName) {
      const a = _normPropName(targetName);
      const b = _normPropName(candidateName);
      if (!a || !b) return false;
      if (a === b) return true;
      const aParts = a.split(" ");
      const bParts = b.split(" ");
      if (aParts.length >= 2 && bParts.length >= 2) {
        const aLast = aParts[aParts.length - 1];
        const bLast = bParts[bParts.length - 1];
        if (aLast === bLast && aParts[0][0] === bParts[0][0]) return true;
      }
      return false;
    }

    function extractLivePropFromSummary(summary, parsedProp, sport) {
      const playersGroups = (summary && summary.boxscore && summary.boxscore.players) || [];
      if (!playersGroups.length || !parsedProp) return null;
      const sp = String(sport || parsedProp.sport || "").toUpperCase();
      const wantName = parsedProp.playerName || "";
      const statKey = parsedProp.statKey;

      // Build unified stat map per athlete across all categories in boxscore.players
      const byAthlete = new Map();
      for (const teamBlock of playersGroups) {
        for (const statGrp of (teamBlock.statistics || [])) {
          const catName = String(statGrp.name || statGrp.type || "").toLowerCase();
          const labels = (statGrp.labels || statGrp.names || []).map(x => String(x || "").toUpperCase());
          for (const athRow of (statGrp.athletes || [])) {
            const dispName = (athRow.athlete && athRow.athlete.displayName) || "";
            if (!dispName) continue;
            const key = _normPropName(dispName);
            if (!byAthlete.has(key)) byAthlete.set(key, { name: dispName, stats: {} });
            const stObj = byAthlete.get(key).stats;
            const vals = athRow.stats || [];

            for (let i = 0; i < Math.min(labels.length, vals.length); i++) {
              const lbl = labels[i];
              const raw = String(vals[i] ?? "").trim();
              if (!raw || raw === "--" || raw === "-") continue;
              const numVal = parseFloat(raw.split(/[-/]/)[0]);
              if (isNaN(numVal)) continue;

              if (sp === "NFL" || sp === "CFB" || sp === "NCAAF") {
                if (catName === "passing") {
                  if (lbl === "YDS") stObj.PASS_YDS = numVal;
                  else if (lbl === "TD") stObj.PASS_TD = numVal;
                } else if (catName === "rushing") {
                  if (lbl === "YDS") stObj.RUSH_YDS = numVal;
                  else if (lbl === "CAR") stObj.CAR = numVal;
                  else if (lbl === "TD") stObj.RUSH_TD = numVal;
                } else if (catName === "receiving") {
                  if (lbl === "YDS") stObj.REC_YDS = numVal;
                  else if (lbl === "REC") stObj.REC = numVal;
                  else if (lbl === "TD") stObj.REC_TD = numVal;
                }
              } else if (sp === "NBA" || sp === "NCAAM") {
                if (lbl === "PTS") stObj.PTS = numVal;
                else if (lbl === "REB") stObj.REB = numVal;
                else if (lbl === "AST") stObj.AST = numVal;
                else if (lbl === "3PT") stObj["3PM"] = numVal;
              } else if (sp === "NHL") {
                if (lbl === "G") stObj.G = numVal;
                else if (lbl === "A") stObj.AST = numVal;
                else if (lbl === "S" || lbl === "SOG") stObj.SOG = numVal;
              }
            }
          }
        }
      }

      // Compute combo stats (PRA / PR / PA / RA / NHL PTS)
      for (const entry of byAthlete.values()) {
        const s = entry.stats;
        if (sp === "NBA" || sp === "NCAAM") {
          if (s.PTS != null || s.REB != null || s.AST != null) {
            const pts = s.PTS || 0, reb = s.REB || 0, ast = s.AST || 0;
            s.PRA = pts + reb + ast;
            s.PR = pts + reb;
            s.PA = pts + ast;
            s.RA = reb + ast;
          }
        } else if (sp === "NHL") {
          if (s.G != null || s.AST != null) {
            s.PTS = (s.G || 0) + (s.AST || 0);
          }
        }
      }

      // 1. Named player match
      if (wantName) {
        for (const entry of byAthlete.values()) {
          if (_namesMatchProp(wantName, entry.name)) {
            const val = entry.stats[statKey];
            if (val !== undefined && val !== null) {
              return { playerLabel: entry.name, currentVal: val };
            }
            // Player is in boxscore with 0 recorded in this category so far
            return { playerLabel: entry.name, currentVal: 0 };
          }
        }
        return null;
      }

      // 2. Nameless NFL/CFB Passing Yards fallback (pick QB with highest PASS_YDS)
      if (statKey === "PASS_YDS" && (sp === "NFL" || sp === "CFB" || sp === "NCAAF")) {
        let bestQb = null;
        for (const entry of byAthlete.values()) {
          if (entry.stats.PASS_YDS != null && (!bestQb || entry.stats.PASS_YDS > bestQb.currentVal)) {
            bestQb = { playerLabel: entry.name, currentVal: entry.stats.PASS_YDS };
          }
        }
        return bestQb;
      }
      return null;
    }

    function evaluateLivePropProgress(match, parsedProp, currentVal, playerLabel) {
      const state = match && match.status && match.status.type && match.status.type.state || "";
      const period = Number(match && match.status && match.status.period || 1);
      const clockSec = Number(match && match.status && match.status.clock || 0);
      const sp = parsedProp.sport;
      const line = parsedProp.line;
      const isOver = parsedProp.isOver;
      const pct = line > 0 ? Math.min(100, Math.max(0, (currentVal / line) * 100)) : 0;

      // Compute elapsed game fraction for live pace
      let regP = 4, pLen = 900;
      if (sp === "NCAAM") { regP = 2; pLen = 1200; }
      else if (sp === "NBA") { regP = 4; pLen = 720; }
      else if (sp === "NHL") { regP = 3; pLen = 1200; }
      const totalSec = regP * pLen;
      const completedSec = Math.max(0, Math.min(period - 1, regP)) * pLen;
      const curElapsed = period <= regP ? Math.max(0, pLen - clockSec) : 0;
      const elapsedFrac = state === "post" ? 1 : Math.min(1, (completedSec + curElapsed) / totalSec);

      let status = "push";
      let statusNote = "";
      let isCashedOver = false;

      if (isOver) {
        if (currentVal > line) {
          status = "win";
          statusNote = "Cashed";
          isCashedOver = true;
        } else if (state === "post") {
          status = currentVal === line ? "push" : "loss";
          statusNote = currentVal === line ? "Push" : `Missed by ${(line - currentVal).toFixed(1)}`;
        } else {
          const need = Math.max(0, line - currentVal);
          const needStr = Number.isInteger(need) ? String(need) : need.toFixed(1);
          if (elapsedFrac >= 0.08) {
            const pace = currentVal / elapsedFrac;
            status = pace >= line ? "win" : (pace >= line * 0.85 ? "push" : "loss");
            statusNote = `Pace ${pace.toFixed(1)} • Need ${needStr}`;
          } else {
            status = "push";
            statusNote = `Need ${needStr}`;
          }
        }
      } else {
        // Under prop
        if (currentVal > line) {
          status = "loss";
          statusNote = `Over (+${(currentVal - line).toFixed(1)})`;
        } else if (state === "post") {
          status = currentVal === line ? "push" : "win";
          statusNote = currentVal === line ? "Push" : "Cashed";
        } else {
          const cushion = Math.max(0, line - currentVal);
          const cushStr = Number.isInteger(cushion) ? String(cushion) : cushion.toFixed(1);
          if (elapsedFrac >= 0.08) {
            const pace = currentVal / elapsedFrac;
            status = pace <= line ? "win" : (pace <= line * 1.15 ? "push" : "loss");
            statusNote = `Pace ${pace.toFixed(1)} • ${cushStr} left`;
          } else {
            status = "win";
            statusNote = `${cushStr} cushion`;
          }
        }
      }

      return {
        playerLabel: playerLabel || parsedProp.playerName || "Player",
        currentVal,
        line,
        isOver,
        statLabel: parsedProp.statLabel,
        pct,
        status,
        statusNote,
        isCashedOver,
      };
    }

    async function fetchEspnEventsMap(pendingTickets, curatedPlays) {
      const todayYmd = ((currentData && currentData.today) || new Date().toISOString().slice(0, 10)).replace(/-/g, "");
      const pairs = new Map(); // key: `${sp}:${ymd}` -> { sp, ymd }
      (pendingTickets || []).forEach(t => {
        const sp = normalizeSport(t.sport).toUpperCase();
        if (!ESPN_SPORT_ENDPOINTS[sp]) return;
        const tYmd = String(t.date || "").replace(/-/g, "");
        if (/^\d{8}$/.test(tYmd)) pairs.set(`${sp}:${tYmd}`, { sp, ymd: tYmd });
        pairs.set(`${sp}:${todayYmd}`, { sp, ymd: todayYmd });
      });
      (curatedPlays || []).forEach(p => {
        const sp = normalizeSport(p.sport || parseTitleFallback(p.title).sport || "").toUpperCase();
        if (!ESPN_SPORT_ENDPOINTS[sp]) return;
        pairs.set(`${sp}:${todayYmd}`, { sp, ymd: todayYmd });
      });

      const eventsBySport = {};
      const seenBySport = {};
      await Promise.all([...pairs.values()].map(async ({ sp, ymd }) => {
        try {
          const base = ESPN_SPORT_ENDPOINTS[sp];
          const bases = (sp === "CFB" || sp === "NCAAF")
            ? [base, "https://site.api.espn.com/apis/site/v2/sports/football/college-football/scoreboard?groups=81&limit=500"]
            : [base];
          if (!eventsBySport[sp]) {
            eventsBySport[sp] = [];
            seenBySport[sp] = new Set();
          }
          await Promise.all(bases.map(async (u) => {
            try {
              const sep = u.includes("?") ? "&" : "?";
              const r = await fetch(`${u}${sep}dates=${ymd}`, { cache: "no-store" });
              const j = await r.json();
              for (const ev of (j.events || [])) {
                const id = String(ev.id || "");
                if (id && seenBySport[sp].has(id)) continue;
                if (id) seenBySport[sp].add(id);
                eventsBySport[sp].push(ev);
              }
            } catch (_e) {}
          }));
        } catch (e) {
          if (!eventsBySport[sp]) eventsBySport[sp] = [];
        }
      }));
      return eventsBySport;
    }

    async function settleFinalPendingFromBrowser(dash) {
      const pending = (dash && dash.pending_tickets) || [];
      if (pending.length === 0) return { settledCount: 0, notes: [], dashboard: dash };
      const eventsBySport = await fetchEspnEventsMap(pending, []);
      let latestDash = dash;
      let settledCount = 0;
      const notes = [];

      for (const t of pending) {
        const sp = normalizeSport(t.sport).toUpperCase();
        const match = findEspnMatchForText(eventsBySport[sp], (t.selections || "").toLowerCase());
        if (!match || !isTicketFinalForSettlement(match, t)) continue;
        const trend = evaluateLiveTicketTrend(match, t);
        if (!trend || !trend.status) continue;
        const finalRes = trend.status === "win" ? "Won" : (trend.status === "loss" ? "Lost" : (trend.status === "push" ? "Push" : ""));
        if (!finalRes) continue;
        try {
          const editRes = await postLiveApi({
            action: "edit_bet",
            row_index: t.row_index || null,
            bet_id: t.bet_id,
            result: finalRes,
          });
          if (editRes && editRes.ok) {
            settledCount++;
            notes.push(`${t.bet_id} ${finalRes}`);
            if (editRes.dashboard) latestDash = editRes.dashboard;
          }
        } catch (e) {
          console.warn(`Client settle failed for ${t.bet_id}:`, e);
        }
      }
      return { settledCount, notes, dashboard: latestDash };
    }

    let pendingScoreSeq = 0;
    async function fetchLiveScoresForPending(pendingTickets, curatedPlays) {
      const mySeq = ++pendingScoreSeq;
      const eventsBySport = await fetchEspnEventsMap(pendingTickets, curatedPlays);
      if (mySeq !== pendingScoreSeq) return;

      const summaryCache = new Map();
      async function getEspnSummary(sp, eventId) {
        const base = ESPN_SUMMARY_BASE_BY_SPORT[sp];
        if (!base || !eventId) return null;
        const ck = `${sp}:${eventId}`;
        if (summaryCache.has(ck)) return summaryCache.get(ck);
        try {
          const r = await fetch(`${base}${encodeURIComponent(eventId)}`, { cache: "no-store" });
          const j = r.ok ? await r.json() : null;
          summaryCache.set(ck, j);
          return j;
        } catch (e) {
          summaryCache.set(ck, null);
          return null;
        }
      }

      let finalReadyCount = 0;
      const propPendingTasks = [];

      (pendingTickets || []).forEach(t => {
        t.__anticipatedWin = false;
        t.__anticipatedReason = "";
        t.__propProgress = null;
        const sp = normalizeSport(t.sport).toUpperCase();
        const parsedProp = parsePlayerPropTicket(t);
        const match = findEspnMatchForText(eventsBySport[sp], (t.selections || "").toLowerCase());
        if (!match) {
          if (parsedProp && parsedProp.playerName && ESPN_SUMMARY_BASE_BY_SPORT[sp]) {
            propPendingTasks.push({ t, sp, parsedProp, match: null });
          }
          return;
        }
        const comp = match.competitions[0];
        const away = comp.competitors.find(c => c.homeAway === "away");
        const home = comp.competitors.find(c => c.homeAway === "home");
        const state = match.status?.type?.state || "";
        const detail = match.status?.type?.shortDetail || "";
        if (!away || !home) return;
        t.__espnState = state;
        if (match.date) {
          const sMs = Date.parse(match.date);
          if (!isNaN(sMs)) t.__startMs = sMs;
        }
        const aAbbr = away.team?.abbreviation || away.team?.shortDisplayName || "";
        const hAbbr = home.team?.abbreviation || home.team?.shortDisplayName || "";
        const trend = evaluateLiveTicketTrend(match, t);
        t.__trend = trend ? trend.status : "";
        if (isTicketFinalForSettlement(match, t)) finalReadyCount++;
        const ant = evaluateBlowoutAnticipation(match, t, trend);
        t.__anticipatedWin = ant.anticipated;
        t.__anticipatedReason = ant.reason;
        const trendSuffix = trend && trend.note ? ` • ${trend.note}` : "";
        const antSuffix = (ant.anticipated && state === "in") ? " • Projected Win" : "";
        if (state === "in") {
          t.__liveColor = trend
            ? (trend.status === "win" ? "#34d399" : (trend.status === "loss" ? "#f87171" : "#fbbf24"))
            : "#10b981";
          t.__liveText = `LIVE (${detail}) • ${aAbbr} ${away.score} - ${hAbbr} ${home.score}${trendSuffix}${antSuffix}`;
        } else if (state === "post") {
          t.__liveColor = trend
            ? (trend.status === "win" ? "#34d399" : (trend.status === "loss" ? "#f87171" : "#fbbf24"))
            : "#94a3b8";
          t.__liveText = `FINAL • ${aAbbr} ${away.score} - ${hAbbr} ${home.score}${trendSuffix}`;
        } else {
          t.__liveColor = "#60a5fa";
          t.__liveText = `${detail}`;
        }
        const est = estimateLiveEspnFinish(match, t);
        t.__finishRank = est.rank;
        t.__estFinishMs = est.estFinishMs;

        if (parsedProp && (state === "in" || state === "post")) {
          propPendingTasks.push({ t, sp, parsedProp, match });
        }
      });

      // Resolve live boxscore progress bars for any live/final player prop tickets
      if (propPendingTasks.length > 0) {
        await Promise.all(propPendingTasks.map(async ({ t, sp, parsedProp, match }) => {
          let resolvedMatch = match;
          let foundBox = null;
          if (resolvedMatch && resolvedMatch.id) {
            const sum = await getEspnSummary(sp, resolvedMatch.id);
            foundBox = extractLivePropFromSummary(sum, parsedProp, sp);
          } else {
            // Player-only prop (no team name in selection): scan active/final games in that sport
            const liveOrPost = (eventsBySport[sp] || []).filter(ev => {
              const st = ev && ev.status && ev.status.type && ev.status.type.state;
              return st === "in" || st === "post";
            }).slice(0, 12);
            for (const ev of liveOrPost) {
              const sum = await getEspnSummary(sp, ev.id);
              const box = extractLivePropFromSummary(sum, parsedProp, sp);
              if (box) {
                resolvedMatch = ev;
                foundBox = box;
                break;
              }
            }
          }
          if (!resolvedMatch || !foundBox) return;

          const comp = resolvedMatch.competitions && resolvedMatch.competitions[0];
          const away = comp && comp.competitors && comp.competitors.find(c => c.homeAway === "away");
          const home = comp && comp.competitors && comp.competitors.find(c => c.homeAway === "home");
          const state = resolvedMatch.status?.type?.state || "";
          const detail = resolvedMatch.status?.type?.shortDetail || "";
          const pr = evaluateLivePropProgress(resolvedMatch, parsedProp, foundBox.currentVal, foundBox.playerLabel);
          t.__espnState = state;
          t.__propProgress = pr;
          t.__trend = pr.status;
          if (pr.isCashedOver) {
            t.__anticipatedWin = true;
            t.__anticipatedReason = `${pr.playerLabel} Over cashed (${pr.currentVal}/${pr.line})`;
          }
          if (away && home) {
            const aAbbr = away.team?.abbreviation || "";
            const hAbbr = home.team?.abbreviation || "";
            if (state === "in") {
              t.__liveColor = pr.status === "win" ? "#34d399" : (pr.status === "loss" ? "#f87171" : "#fbbf24");
              t.__liveText = `LIVE (${detail}) • ${aAbbr} ${away.score} - ${hAbbr} ${home.score}`;
            } else if (state === "post") {
              t.__liveColor = pr.status === "win" ? "#34d399" : (pr.status === "loss" ? "#f87171" : "#94a3b8");
              t.__liveText = `FINAL • ${aAbbr} ${away.score} - ${hAbbr} ${home.score}`;
              if (!match) finalReadyCount++;
            }
            const est = estimateLiveEspnFinish(resolvedMatch, t);
            t.__finishRank = est.rank;
            t.__estFinishMs = est.estFinishMs;
          }
        }));
        if (mySeq !== pendingScoreSeq) return;
      }

      const autoBanner = document.getElementById("auto-settle-banner");
      const autoBannerTxt = document.getElementById("auto-settle-text");
      if (autoBanner) {
        if (finalReadyCount > 0) {
          autoBanner.style.display = "flex";
          if (autoBannerTxt) {
            autoBannerTxt.textContent = `${finalReadyCount} active pending ticket${finalReadyCount === 1 ? " is" : "s are"} FINAL on ESPN — ready to settle.`;
          }
        } else {
          autoBanner.style.display = "none";
        }
      }

      if (pendingTickets && pendingTickets.length > 0) {
        sortPendingByFinish(pendingTickets);
        renderPendingList(pendingTickets);
      }

      // Sync exact ESPN tipoff/kickoff times & live game state onto Curated Plays and re-sort earliest-to-latest
      if (curatedPlays && curatedPlays.length > 0) {
        curatedPlays.forEach(p => {
          const sp = normalizeSport(p.sport || parseTitleFallback(p.title).sport || "").toUpperCase();
          const match = findEspnMatchForText(eventsBySport[sp], `${p.selection || ""} ${p.title || ""}`.toLowerCase());
          if (!match) return;
          const state = match.status?.type?.state || "";
          const detail = match.status?.type?.shortDetail || "";
          if (state) p.__espnState = state;
          const comp = (match.competitions || [])[0];
          const away = comp && (comp.competitors || []).find(c => c.homeAway === "away");
          const home = comp && (comp.competitors || []).find(c => c.homeAway === "home");
          if (away && home) {
            const aAbbr = away.team?.abbreviation || away.team?.shortDisplayName || "";
            const hAbbr = home.team?.abbreviation || home.team?.shortDisplayName || "";
            if (state === "in") {
              p.__liveColor = "#10b981";
              p.__liveText = `LIVE (${detail}) • ${aAbbr} ${away.score} - ${hAbbr} ${home.score}`;
              p.__lineDrift = null;
            } else if (state === "post") {
              p.__liveColor = "#94a3b8";
              p.__liveText = `FINAL • ${aAbbr} ${away.score} - ${hAbbr} ${home.score}`;
              p.__lineDrift = null;
            } else {
              p.__liveColor = "";
              p.__liveText = "";
              // Live Line-Drift Check vs. Morning Curated Line (Zero extra API calls!)
              p.__lineDrift = null;
              const od0 = (comp.odds || [])[0];
              if (od0) {
                const selLow = String(p.selection || p.title || "").toLowerCase();
                const matchTeamSide = (compSide) => {
                  const t = compSide.team || {};
                  const cands = [t.displayName, t.shortDisplayName, t.name, t.abbreviation]
                    .map(x => String(x || "").toLowerCase().trim()).filter(Boolean);
                  let sc = 0;
                  cands.forEach(nm => {
                    if (nm.length >= 2 && new RegExp(`\\b${nm.replace(/[.*+?^${}()|[\]\\]/g, "\\$&")}\\b`).test(selLow)) {
                      sc += nm.length >= 5 ? 4 : 2;
                    }
                  });
                  return sc;
                };
                const hSc = matchTeamSide(home);
                const aSc = matchTeamSide(away);
                if (Math.max(hSc, aSc) >= 2) {
                  const sideKey = hSc >= aSc ? "home" : "away";
                  const parseOddsInt = (v) => {
                    if (v === null || v === undefined) return null;
                    const s = String(v).trim().toUpperCase();
                    if (s === "EVEN") return 100;
                    const n = parseInt(s.replace(/\+/g, ""), 10);
                    return isNaN(n) ? null : n;
                  };
                  const fmtO = (n) => (n > 0 ? `+${n}` : `${n}`);
                  if (/\bML\b/i.test(selLow) && p.odds != null) {
                    const liveMl = parseOddsInt(od0.moneyline?.[sideKey]?.close?.odds);
                    const origMl = Number(p.odds);
                    if (liveMl !== null && !isNaN(origMl)) {
                      if (liveMl < -155) {
                        p.__lineDrift = { cls: "pill-red", text: `Live ${fmtO(liveMl)} • Past -155 Cap` };
                      } else if (liveMl >= origMl + 5) {
                        p.__lineDrift = { cls: "pill-green", text: `Live ${fmtO(liveMl)} • Better Price` };
                      } else if (liveMl <= origMl - 15) {
                        p.__lineDrift = { cls: "pill-amber", text: `Live ${fmtO(liveMl)} • Line Moved` };
                      } else {
                        p.__lineDrift = { cls: "pill-blue", text: `Live ${fmtO(liveMl)} • On Line` };
                      }
                    }
                  } else if (!/\b(?:Over|Under)\b/i.test(selLow)) {
                    const mSp = selLow.match(/([+-]\d+(?:\.\d+)?)/);
                    const rawLiveSp = od0.pointSpread?.[sideKey]?.close?.line;
                    const liveSp = rawLiveSp != null ? parseFloat(String(rawLiveSp)) : NaN;
                    if (mSp && !isNaN(liveSp)) {
                      const origSp = parseFloat(mSp[1]);
                      const diff = origSp - liveSp; // positive = steeper/worse for user
                      const spTxt = liveSp > 0 ? `+${liveSp}` : `${liveSp}`;
                      if (diff >= 1.5) {
                        p.__lineDrift = { cls: "pill-red", text: `Live ${spTxt} • Moved ${diff.toFixed(1)} pts` };
                      } else if (diff >= 0.5) {
                        p.__lineDrift = { cls: "pill-amber", text: `Live ${spTxt} • Moved ${diff.toFixed(1)} pts` };
                      } else if (diff <= -0.5) {
                        p.__lineDrift = { cls: "pill-green", text: `Live ${spTxt} • Better Line` };
                      } else {
                        p.__lineDrift = { cls: "pill-blue", text: `Live ${spTxt} • On Line` };
                      }
                    }
                  }
                }
              }
            }
          }
          if (!match.date) return;
          const exactTime = formatEspnTimeEst(match.date);
          const startMs = Date.parse(match.date);
          if (!isNaN(startMs)) p.__startMs = startMs;
          if (!exactTime) return;
          p.__exactTime = exactTime;
          p.game_time = exactTime;
          let updatedTitle = String(p.title || "");
          if (/^\[Window\s*\d+:[^\]]*\]/i.test(updatedTitle)) {
            updatedTitle = updatedTitle.replace(/^\[Window\s*\d+:[^\]]*\]/i, `[${exactTime}]`);
          } else if (/^\[?\d{1,2}:\d{2}\s*[AP]M(?:\s*EST)?\]?/i.test(updatedTitle)) {
            updatedTitle = updatedTitle.replace(/^\[?\d{1,2}:\d{2}\s*[AP]M(?:\s*EST)?\]?/i, `[${exactTime}]`);
          }
          p.title = updatedTitle;
          if (p.selection) {
            if (/\(Window\s*\d+:[^)]*\)/i.test(p.selection)) {
              p.selection = p.selection.replace(/\(Window\s*\d+:[^)]*\)/i, `(${exactTime})`);
            } else if (/\(\d{1,2}:\d{2}\s*[AP]M(?:\s*EST)?\)/i.test(p.selection)) {
              p.selection = p.selection.replace(/\(\d{1,2}:\d{2}\s*[AP]M(?:\s*EST)?\)/i, `(${exactTime})`);
            }
          }
        });
        sortCuratedByStartTime(curatedPlays, currentData && (currentData.curated_date || currentData.today));
        computeSmartCuratedWagers(curatedPlays, pendingTickets, currentData || {});
        renderCuratedList(curatedPlays, currentData || {});
      }
    }

    function parseCuratedDisplayParts(play) {
      const rawTitle = String(play.title || "").trim();
      const isMarquee = Boolean(play.is_marquee) || /\[MARQUEE\]/i.test(rawTitle);
      const fb = parseTitleFallback(rawTitle.replace(/\s*\[MARQUEE\]\s*/gi, " ").trim());

      // 1. Clean Start Time (never show "Window X:")
      let startTime = play.__exactTime || "";
      if (!startTime) {
        const tmSrc = `${play.game_time || ""} ${rawTitle}`;
        const tm = tmSrc.match(/(\d{1,2}:\d{2}\s*[AP]M)(?:\s*EST)?/i);
        if (tm) startTime = `${tm[1].toUpperCase()} EST`;
      }

      // 2. Clean Sport
      let sport = String(play.sport || fb.sport || "").trim().toUpperCase();
      const spParen = rawTitle.match(/\((CBB|NCAAB|NCAAM|NBA|NHL|NFL|CFB|NCAAF|EPL|UCL|UEL|LALIGA|LA\s*LIGA|SERIEA|BUNDESLIGA|LIGUE1|MLB|UFC|SOCCER|ATP|WTA)\)/i);
      if (spParen) sport = spParen[1].toUpperCase();
      sport = normalizeSport(sport.replace(/\s*\([^)]*\)/g, "").trim());

      // 3. Clean Team Names (Matchup) + Clean Bet
      let stripped = rawTitle
        .replace(/\s*\[MARQUEE\]\s*/gi, " ")
        .replace(/^\[[^\]]*\]\s*/, "")
        .replace(/^\d{1,2}:\d{2}\s*[AP]M(?:\s*EST)?\s*/i, "")
        .replace(/^[•·]\s*/, "")
        .trim();

      // Remove trailing wager / confidence segments like "— [$21.08 (35% BR)]", "— $21.08 (2.3U)", or malformed "— 8.508.19 (2.3U)"
      stripped = stripped
        .replace(/\s*[—–]\s*\[?\d{2,3}%\s*[^\]]*\]?$/g, "")
        .replace(/\s*[—–]\s*\[?\$?[\d.,]+(?:\s*\([^)]*(?:U|BR|Bankroll)\))?[^\]]*\]?$/gi, "")
        .replace(/\s*[—–]\s*\[?\d{1,2}(?:\.\d+)?%\s*of\s+Resulting\s+BR[^\]]*\]?$/gi, "")
        .trim();

      let matchup = "";
      let betText = stripped;

      const mStream = stripped.match(/^([^—–]+?)\s*\(([A-Za-z0-9/ ]{2,10})\)\s*[—–]\s*(.+)$/);
      if (mStream) {
        matchup = mStream[1].trim();
        betText = mStream[3].trim();
      } else if (stripped.includes("—")) {
        const parts = stripped.split("—").map(s => s.trim()).filter(Boolean);
        if (parts.length >= 2 && (parts[0].includes("@") || /\bvs\.?\b/i.test(parts[0]))) {
          matchup = parts[0].replace(/\s*\([A-Za-z0-9/ ]{2,10}\)\s*$/, "").trim();
          betText = parts[1];
        } else {
          betText = parts[0];
        }
      }

      // Fallback matchup from game_line if not in title
      if (!matchup && play.game_line) {
        const firstSeg = String(play.game_line).split(/[•|]/)[0].trim();
        if (firstSeg.includes("@") || /\bvs\.?\b/i.test(firstSeg)) {
          matchup = firstSeg;
        }
      }

      // Final cleanup on betText (remove any stray trailing wager, brackets, or Window tags)
      betText = betText
        .replace(/\s*\[MARQUEE\]\s*/gi, " ")
        .replace(/\s*[—–]\s*\[?\$?\d[\d.,]*.*$/g, "")
        .replace(/\s*\(Window\s*\d+:[^)]*\)/gi, "")
        .trim();

      const wagerVal = Number(play.stake || fb.stake || 0);
      const brRef = Number((play.__wagerBreakdown && play.__wagerBreakdown.unitSize) ? play.__wagerBreakdown.unitSize * 20 : ((currentData && currentData.bankroll) || 0));
      const unitsVal = (play.units != null && Number(play.units) > 0)
        ? Number(play.units)
        : (wagerVal > 0 && brRef > 0 ? Math.round((wagerVal / (brRef * 0.05)) * 10) / 10 : 0);
      const wagerText = wagerVal > 0
        ? (unitsVal > 0 ? `${fmtMoney(wagerVal)} (${unitsVal.toFixed(1)}U)` : fmtMoney(wagerVal))
        : "";

      return { startTime, sport, matchup, betText, wagerText, unitsVal, isMarquee };
    }

    function estimateCuratedStartMs(play, dateStr) {
      if (play.__startMs && !isNaN(play.__startMs)) return play.__startMs;
      const parts = parseCuratedDisplayParts(play);
      const dStr = String(dateStr || (currentData && currentData.today) || "").trim();
      let baseDayMs = Date.now();
      if (/^\d{4}-\d{2}-\d{2}$/.test(dStr)) {
        const parsedDay = Date.parse(`${dStr}T00:00:00-05:00`);
        if (!isNaN(parsedDay)) baseDayMs = parsedDay;
      }
      const tm = String(parts.startTime || play.title || "").match(/(\d{1,2}):(\d{2})\s*(AM|PM)/i);
      if (tm) {
        let hr = parseInt(tm[1], 10);
        const min = parseInt(tm[2], 10);
        const ampm = tm[3].toUpperCase();
        if (ampm === "PM" && hr !== 12) hr += 12;
        if (ampm === "AM" && hr === 12) hr = 0;
        return baseDayMs + (hr * 60 + min) * 60000;
      }
      return baseDayMs + 24 * 3600000;
    }

    function isCuratedPlayStarted(play, dateStr, nowMs) {
      if (play.__espnState === "in" || play.__espnState === "post") return true;
      if (play.__espnState === "pre") return false;
      const now = nowMs != null ? nowMs : Date.now();
      return now >= estimateCuratedStartMs(play, dateStr);
    }

    function sortCuratedByStartTime(plays, dateStr) {
      (plays || []).sort((a, b) => {
        const sA = estimateCuratedStartMs(a, dateStr);
        const sB = estimateCuratedStartMs(b, dateStr);
        if (sA !== sB) return sA - sB;
        return (a.__origIdx || 0) - (b.__origIdx || 0);
      });
    }

    function buildCuratedCardsHtml(subsetPlays, data, domPrefix) {
      const pendingList = (data && data.pending_tickets) || [];
      const todaySettledList = (data && data.today_stats && data.today_stats.tickets) || [];

      function findMatchingPending(play) {
        return findMatchingTicketForPlay(pendingList, play);
      }

      function findMatchingSettledToday(play) {
        return findMatchingTicketForPlay(todaySettledList, play);
      }

      return subsetPlays.map((p, i) => {
        const globalIdx = p.__allIdx != null ? p.__allIdx : i;
        const domId = `${domPrefix}-${i}`;
        const isPass = Boolean(p.is_pass) || (p.title || "").includes("⛔") || /\bPASS\b/.test(p.title || "") || /NO GOOD PLAY/i.test(p.title || "");
        const existingPend = isPass ? null : findMatchingPending(p);
        const existingSettled = (isPass || existingPend) ? null : findMatchingSettledToday(p);
        const cp = isPass ? null : p.confidence_pct;
        const dParts = parseCuratedDisplayParts(p);
        const wb = p.__wagerBreakdown || null;
        const drawerKey = p.__key || String(globalIdx);
        const isOpen = openDrawers.has(drawerKey);

        let meterHtml = "";
        let pillCls = isPass ? "pill-red" : "pill-blue";
        let pillTxt = isPass ? "PASS" : "CURATED";
        if (cp !== null && cp !== undefined) {
          const barColor = cp >= 88 ? "#10b981" : (cp >= 78 ? "#3b82f6" : (cp >= 68 ? "#f59e0b" : "#ef4444"));
          pillCls = cp >= 88 ? "pill-green" : (cp >= 78 ? "pill-blue" : (cp >= 68 ? "pill-amber" : "pill-red"));
          pillTxt = `${cp}%`;
          meterHtml = `
            <div style="margin-top:8px;">
              <div style="display:flex;justify-content:space-between;align-items:center;font-size:0.75rem;font-weight:700;color:${barColor};margin-bottom:4px;">
                <span>${esc(stripEmojis(p.confidence_tier || "Confidence Meter"))}</span>
                <span style="color:var(--muted);font-weight:500;" id="curated-caret-${domId}">${isOpen ? "▴ Hide details" : "▾ Tap for details"}</span>
              </div>
              <div style="width:100%;height:6px;background:rgba(255,255,255,0.08);border-radius:999px;overflow:hidden;">
                <div style="width:${Math.min(100, Math.max(0, cp))}%;height:100%;background:${barColor};border-radius:999px;"></div>
              </div>
            </div>
          `;
        } else if (!isPass && (p.game_line || p.confidence_math || p.edge)) {
          meterHtml = `
            <div style="margin-top:6px;display:flex;justify-content:flex-end;font-size:0.75rem;color:var(--muted);">
              <span id="curated-caret-${domId}">${isOpen ? "▴ Hide details" : "▾ Tap for details"}</span>
            </div>
          `;
        }

        const rawMath = p.confidence_math || p.edge || "";
        const pillarItems = rawMath.split(",").map(s => s.trim()).filter(Boolean);
        const pillarChipsHtml = pillarItems.length > 0
          ? `<div style="display:flex;flex-wrap:wrap;gap:6px;margin-top:6px;">
              <span class="pill pill-blue" style="font-size:0.74rem;">Base Score: 50%</span>
              ${pillarItems.map(item => {
                const isNeg = item.includes("(-");
                const isPos = item.includes("(+");
                const cls = isNeg ? "pill-red" : (isPos ? "pill-green" : "pill-blue");
                return `<span class="pill ${cls}" style="font-size:0.74rem;">${esc(item)}</span>`;
              }).join("")}
             </div>`
          : `<div class="bet-meta">Standard quantitative model evaluation.</div>`;

        const gameLineHtml = p.game_line
          ? p.game_line.split("|").map(seg => `<div style="margin-bottom:3px;">• ${esc(seg.trim())}</div>`).join("")
          : `<div style="margin-bottom:3px;">• ${esc(dParts.matchup || dParts.betText)}</div>`;

        let wagerBreakdownHtml = "";
        if (wb && !existingSettled) {
          const oddsTxt = wb.oddsVal > 0 ? `+${wb.oddsVal}` : `${wb.oddsVal}`;
          const overlapLabel = wb.overlapCount > 0 ? `${wb.overlapCount} overlapping game${wb.overlapCount === 1 ? "" : "s"}` : "solo window";
          const extraLines = [];
          if (wb.antIds && wb.antIds.length > 0) {
            extraLines.push(`<div style="color:#34d399;margin-top:4px;">Anticipates ${esc(wb.antIds.join(", "))} win (+${fmtMoney(wb.antProfit)} projected profit → ${fmtMoney(wb.effBr)} sizing base; displayed bankroll stays untouched until final).</div>`);
          }
          if (wb.cashNowNote) {
            extraLines.push(`<div style="color:#fbbf24;margin-top:4px;">${esc(wb.cashNowNote)}</div>`);
          }
          if (wb.isDrawdown) {
            extraLines.push(`<div style="color:#fbbf24;margin-top:4px;">Drawdown Brake active: caps tightened to ${wb.maxSinglePct}% single / ${wb.maxConcPct}% concurrent.</div>`);
          }
          if (wb.goalBrake) {
            extraLines.push(`<div style="color:#34d399;margin-top:4px;">$1,000 Goal-Lock Brake: stake trimmed so a win crosses $1,000 cleanly without extra risk.</div>`);
          }
          wagerBreakdownHtml = `
            <div style="margin-top:12px;padding-top:10px;border-top:1px dashed rgba(255,255,255,0.1);">
              <div style="font-weight:700;color:#e2e8f0;margin-bottom:6px;">Wager Sizing Breakdown</div>
              <div style="display:flex;flex-wrap:wrap;gap:6px;">
                <span class="pill pill-blue" style="font-size:0.74rem;">1U = ${fmtMoney(wb.unitSize)} (5% BR)</span>
                <span class="pill pill-blue" style="font-size:0.74rem;">Win Prob: ${wb.probPct}% @ ${esc(oddsTxt)}</span>
                <span class="pill pill-blue" style="font-size:0.74rem;">Half-Kelly: ${wb.kellyPct}% (${esc(wb.mktTag || "0.50x")}, cap ${wb.maxSinglePct}%)</span>
                <span class="pill ${wb.peakConcPct >= wb.maxConcPct - 2 ? "pill-amber" : "pill-green"}" style="font-size:0.74rem;">Concurrent: ${wb.peakConcPct}% / ${wb.maxConcPct}% (${esc(overlapLabel)})</span>
              </div>
              ${extraLines.join("")}
            </div>
          `;
        }

        const drawerHtml = isPass ? "" : `
          <div id="curated-detail-${domId}" style="display:${isOpen ? "block" : "none"};margin-top:12px;padding-top:12px;border-top:1px solid var(--card-border);font-size:0.83rem;">
            <div style="font-weight:700;color:#e2e8f0;margin-bottom:5px;">Game &amp; Line Info</div>
            <div style="color:var(--muted);line-height:1.45;margin-bottom:10px;">
              ${gameLineHtml}
            </div>
            <div style="font-weight:700;color:#e2e8f0;margin-bottom:4px;">How Confidence (${cp !== null && cp !== undefined ? cp + "%" : "--"}) Was Chosen</div>
            ${pillarChipsHtml}
            ${wagerBreakdownHtml}
          </div>
        `;

        let actionHtml = "";
        if (!isPass) {
          if (existingPend) {
            const pendUnit = (data && data.bankroll > 0) ? ` • ${(Number(existingPend.stake || 0) / (data.bankroll * 0.05)).toFixed(1)}U` : "";
            const recalcNote = (p.recalculated_stake && Math.abs(p.recalculated_stake - existingPend.stake) >= 0.01)
              ? `<span class="pill pill-blue">${esc(p.wager_pct || "")}% of ${fmtMoney(data.bankroll)} BR = ${fmtMoney(p.recalculated_stake)}</span>`
              : "";
            actionHtml = `
              <div class="bet-actions" onclick="event.stopPropagation()">
                <span class="pill pill-green">Placed • Pending (${esc(existingPend.bet_id)} • ${fmtMoney(existingPend.stake)}${pendUnit})</span>
                ${recalcNote}
                <button class="btn-mini" onclick="event.stopPropagation(); if(confirm('You already have ${esc(existingPend.bet_id)} pending on this team. Log another bet anyway?')) openLogModal(window.__curatedPlays[${globalIdx}])">+ Log Again</button>
              </div>`;
          } else if (existingSettled) {
            const resU = String(existingSettled.result || "").toUpperCase();
            const resCls = resU === "WON" ? "pill-green" : (resU === "PUSH" ? "pill-amber" : "pill-red");
            const plSign = Number(existingSettled.net_pl || 0) >= 0 ? "+" : "";
            actionHtml = `
              <div class="bet-actions" onclick="event.stopPropagation()">
                <span class="pill ${resCls}">Settled: ${esc(resU)} (${esc(existingSettled.bet_id)} • ${plSign}${fmtMoney(existingSettled.net_pl)})</span>
              </div>`;
          } else {
            const statusPills = [];
            if (dParts.sport === "NBA" || dParts.sport === "NHL") {
              const tmHold = String(dParts.startTime || p.title || "").match(/(\d{1,2}):(\d{2})\s*(AM|PM)/i);
              if (tmHold) {
                let sHr = parseInt(tmHold[1], 10);
                const sMin = parseInt(tmHold[2], 10);
                const sAmPm = tmHold[3].toUpperCase();
                if (sAmPm === "PM" && sHr !== 12) sHr += 12;
                if (sAmPm === "AM" && sHr === 12) sHr = 0;
                const startEstHr = sHr + (sMin / 60);
                const nowD = new Date();
                const nowEstHr = ((nowD.getUTCHours() - 5 + 24) % 24) + (nowD.getUTCMinutes() / 60);
                if (startEstHr >= 18.0 && nowEstHr >= 5.0 && nowEstHr < 16.5) {
                  statusPills.push(`<span class="pill pill-amber">Hold for 5:00 PM Lineup/Goalie Check</span>`);
                }
              }
            }
            if (p.__lineDrift && p.__lineDrift.text) {
              statusPills.push(`<span class="pill ${esc(p.__lineDrift.cls || "pill-blue")}">${esc(p.__lineDrift.text)}</span>`);
            }
            if (wb && wb.antIds && wb.antIds.length > 0) {
              statusPills.push(`<span class="pill pill-green">Anticipates ${esc(wb.antIds.join(", "))} (+${fmtMoney(wb.antProfit)})</span>`);
            }
            if (wb && wb.cashNowNote) {
              statusPills.push(`<span class="pill pill-amber">${esc(wb.cashNowNote)}</span>`);
            }
            if (wb && wb.isDrawdown) {
              statusPills.push(`<span class="pill pill-amber">Drawdown Brake (${wb.maxSinglePct}%/${wb.maxConcPct}%)</span>`);
            }
            if (wb && wb.goalBrake) {
              statusPills.push(`<span class="pill pill-green">$1k Goal-Lock</span>`);
            }
            if (wb && wb.cappedByOverlap) {
              actionHtml = `
                <div class="bet-actions" onclick="event.stopPropagation()">
                  <span class="pill pill-amber">Concurrent ${wb.maxConcPct}% Cap Reached</span>
                  ${statusPills.join("")}
                  <button class="btn-mini" onclick="event.stopPropagation(); openLogModal(window.__curatedPlays[${globalIdx}])">+ Log Manually</button>
                </div>`;
            } else if (wb && wb.lowEdgePass) {
              actionHtml = `
                <div class="bet-actions" onclick="event.stopPropagation()">
                  <span class="pill pill-amber">Pass • Low Edge at ${wb.oddsVal > 0 ? "+" + wb.oddsVal : wb.oddsVal} (&lt;$2 min)</span>
                  ${statusPills.join("")}
                  <button class="btn-mini" onclick="event.stopPropagation(); openLogModal(window.__curatedPlays[${globalIdx}])">+ Log Manually</button>
                </div>`;
            } else {
              const btnLabel = dParts.unitsVal > 0
                ? `Quick Log (${fmtMoney(p.stake)} • ${dParts.unitsVal.toFixed(1)}U)`
                : `Quick Log (${fmtMoney(p.stake)})`;
              actionHtml = `
                <div class="bet-actions" onclick="event.stopPropagation()">
                  <button class="btn-mini" style="border-color:rgba(59,130,246,0.55);color:#93c5fd;background:rgba(59,130,246,0.16);font-weight:700;padding:6px 12px;" onclick="event.stopPropagation(); quickLogCuratedPlay(${globalIdx}, this)">${btnLabel}</button>
                  <button class="btn-mini" onclick="event.stopPropagation(); openLogModal(window.__curatedPlays[${globalIdx}])">Adjust</button>
                  ${statusPills.join("")}
                </div>`;
            }
          }
        }

        const safeKeyAttr = esc(drawerKey).replace(/'/g, "\\'");
        const isLoggedCard = Boolean(existingPend || existingSettled);
        const isPlacedExpanded = isLoggedCard && openPlacedCuratedCards.has(drawerKey);

        if (isLoggedCard && !isPlacedExpanded) {
          const statusCardClsMin = existingPend ? " curated-placed" : " curated-settled";
          const subBits = [];
          if (dParts.startTime) subBits.push(esc(dParts.startTime));
          if (dParts.sport) subBits.push(esc(dParts.sport));
          if (dParts.isMarquee) subBits.push(`<span style="color:#60a5fa;font-weight:700;">MARQUEE</span>`);
          if (existingPend) subBits.push(esc(existingPend.bet_id));
          else if (existingSettled) subBits.push(esc(existingSettled.bet_id));
          if (p.__liveText) subBits.push(`<span style="color:${p.__liveColor || "#94a3b8"};font-weight:700;">${esc(p.__liveText)}</span>`);

          let rightPill = "";
          if (existingPend) {
            rightPill = `<span class="pill pill-green">PLACED &bull; ${fmtMoney(existingPend.stake)}</span>`;
          } else if (existingSettled) {
            const resU = String(existingSettled.result || "").toUpperCase();
            const resCls = resU === "WON" ? "pill-green" : (resU === "PUSH" ? "pill-amber" : "pill-red");
            const plSign = Number(existingSettled.net_pl || 0) >= 0 ? "+" : "";
            rightPill = `<span class="pill ${resCls}">${esc(resU)} ${plSign}${fmtMoney(existingSettled.net_pl)}</span>`;
          }
          return `
          <div class="bet-item${statusCardClsMin} bet-minimized" onclick="togglePlacedCuratedCard('${safeKeyAttr}')">
            <div class="bet-min-row">
              <div class="bet-min-left">
                <div class="bet-min-title">${esc(stripEmojis(dParts.betText))}</div>
                <div class="bet-min-sub">${subBits.join(" &bull; ")}</div>
              </div>
              <div class="bet-min-right">
                ${rightPill}
                <span class="bet-min-caret">&#9662;</span>
              </div>
            </div>
          </div>
          `;
        }

        const clickAttr = isPass ? "" : ` style="cursor:pointer;transition:background 0.15s;" onclick="toggleCuratedDetail('${domId}', '${safeKeyAttr}')"`;
        const liveScoreBadge = p.__liveText
          ? `<span style="font-size:0.74rem;font-weight:700;color:${p.__liveColor || "#94a3b8"};">${esc(p.__liveText)}</span>`
          : "";
        const marqueeBadge = dParts.isMarquee
          ? `<span class="pill pill-blue" style="font-size:0.68rem;padding:2px 7px;letter-spacing:0.04em;">MARQUEE</span>`
          : "";
        const metaRow = `
          <div class="curated-meta">
            ${dParts.startTime ? `<span class="curated-time">${esc(dParts.startTime)}</span>` : ""}
            ${dParts.sport ? `<span class="curated-sport">${esc(dParts.sport)}</span>` : ""}
            ${marqueeBadge}
            ${liveScoreBadge}
          </div>
        `;
        const matchupRow = dParts.matchup ? `<div class="curated-matchup">${esc(dParts.matchup)}</div>` : "";
        const betRow = `
          <div class="curated-bet-row">
            <span class="curated-bet">${esc(stripEmojis(dParts.betText))}</span>
            ${(!isPass && dParts.wagerText) ? `<span class="curated-wager">&bull; ${esc(dParts.wagerText)}</span>` : ""}
          </div>
        `;

        const statusCardCls = existingPend
          ? " curated-placed"
          : (existingSettled ? " curated-settled" : "");
        const placedTopPill = existingPend
          ? `<span class="pill pill-green" style="flex-shrink:0;">PLACED</span>`
          : "";
        const minPlacedBtn = isLoggedCard
          ? `<button class="btn-mini" onclick="event.stopPropagation(); togglePlacedCuratedCard('${safeKeyAttr}')">Minimize &#9652;</button>`
          : "";
        const finalActionHtml = (isLoggedCard && actionHtml)
          ? actionHtml.replace(/<\/div>\s*$/, `${minPlacedBtn}</div>`)
          : actionHtml;

        return `
        <div class="bet-item${statusCardCls}"${clickAttr}>
          <div class="bet-top" style="align-items:flex-start;">
            <div style="flex:1;min-width:0;">
              ${metaRow}
              ${matchupRow}
              ${betRow}
            </div>
            <div style="display:flex;align-items:center;gap:6px;flex-shrink:0;">
              ${placedTopPill}
              <span class="pill ${pillCls}">${esc(pillTxt)}</span>
            </div>
          </div>
          ${meterHtml}
          ${drawerHtml}
          ${finalActionHtml}
        </div>
      `;
      }).join("");
    }

    const openPlacedCuratedCards = new Set();
    function togglePlacedCuratedCard(key) {
      if (openPlacedCuratedCards.has(key)) openPlacedCuratedCards.delete(key);
      else openPlacedCuratedCards.add(key);
      renderCuratedList(window.__curatedPlays || [], currentData || {});
    }

    let curatedFilterMode = "all";
    function setCuratedFilter(mode) {
      curatedFilterMode = mode || "all";
      ["all", "open", "placed"].forEach(k => {
        const el = document.getElementById(`cfilt-${k}`);
        if (el) el.classList.toggle("active", k === curatedFilterMode);
      });
      renderCuratedList(window.__curatedPlays || [], currentData || {});
    }

    function isCuratedPlayHiddenPass(p, pendList, todayList) {
      if (!p) return true;
      const title = String(p.title || "");
      const explicitPass = Boolean(p.is_pass) || p.status === "pass" || title.includes("⛔") || /\bPASS\b/.test(title) || /NO GOOD PLAY/i.test(title);
      if (explicitPass) return true;
      // Never hide a play the user already placed or settled
      if (findMatchingTicketForPlay(pendList, p) || findMatchingTicketForPlay(todayList, p)) return false;
      // Strict Tier 1 & Tier 2 gate (>= 78% confidence ONLY)
      if (p.confidence_pct != null && Number(p.confidence_pct) < 78) return true;
      const wb = p.__wagerBreakdown || null;
      const effMinStake = (wb && wb.minStake) ? Number(wb.minStake) : 0.50;
      if (wb && wb.lowEdgePass) return true;
      if (p.status === "remaining" && Number(p.stake || 0) < effMinStake && !(wb && wb.cappedByOverlap)) return true;
      return false;
    }

    function renderCuratedList(plays, data) {
      const cList = document.getElementById("curated-list");
      const allPlays = plays || [];
      allPlays.forEach((p, idx) => {
        p.__allIdx = idx;
        if (!p.__key) p.__key = String(p.selection || p.title || idx);
      });
      window.__curatedPlays = allPlays;
      const dateStr = (data && (data.curated_date || data.today)) || "";
      const pendList = (data && data.pending_tickets) || [];
      const todayList = (data && data.today_stats && data.today_stats.tickets) || [];

      const upcomingPlays = [];
      const startedPlays = [];
      const passedPlays = [];
      allPlays.forEach(p => {
        if (isCuratedPlayStarted(p, dateStr)) {
          startedPlays.push(p);
        } else if (isCuratedPlayHiddenPass(p, pendList, todayList)) {
          passedPlays.push(p);
        } else {
          upcomingPlays.push(p);
        }
      });
      window.__startedCuratedPlays = startedPlays;
      window.__passedCuratedPlays = passedPlays;
      window.__upcomingCuratedPlays = upcomingPlays;

      const placedUpcomingCount = upcomingPlays.filter(p => Boolean(findMatchingTicketForPlay(pendList, p))).length;
      const openUpcomingCount = Math.max(0, upcomingPlays.length - placedUpcomingCount);
      const cntEl = document.getElementById("curated-count");
      if (cntEl) {
        cntEl.textContent = placedUpcomingCount > 0
          ? `${openUpcomingCount} Open • ${placedUpcomingCount} Placed`
          : `${upcomingPlays.length} Playable`;
      }
      const velBar = document.getElementById("curated-velocity-bar");
      if (velBar) {
        const playableWithTime = upcomingPlays
          .filter(p => Number(p.stake || 0) >= ((p.__wagerBreakdown && p.__wagerBreakdown.minStake) || 0.50))
          .map(p => {
            const sMs = estimateCuratedStartMs(p, dateStr);
            const durMs = getSportDurationMinutes(p.sport || parseTitleFallback(p.title).sport, p.selection || p.title) * 60000;
            const dP = parseCuratedDisplayParts(p);
            return { p, sMs, eMs: sMs + durMs, timeLbl: dP.startTime || "TBD", stake: Number(p.stake || 0) };
          })
          .sort((a, b) => a.sMs - b.sMs);

        // Group into sequential non-overlapping cash-rollover waves
        const waves = [];
        playableWithTime.forEach(item => {
          const lastW = waves.length > 0 ? waves[waves.length - 1] : null;
          if (!lastW || item.sMs >= lastW.endMs - 15 * 60000) {
            waves.push({ startLabel: item.timeLbl.replace(/\s*EST$/i, ""), endMs: item.eMs, totalStake: item.stake, count: 1 });
          } else {
            lastW.endMs = Math.max(lastW.endMs, item.eMs);
            lastW.totalStake += item.stake;
            lastW.count += 1;
          }
        });

        if (waves.length >= 2) {
          const totalDeployed = waves.reduce((acc, w) => acc + w.totalStake, 0);
          const waveHtml = waves.map((w, idx) =>
            `<span class="velocity-wave">Wave ${idx + 1} (${esc(w.startLabel)}) • ${fmtMoney(w.totalStake)} (${w.count})</span>`
          ).join(`<span style="color:var(--muted);font-weight:700;">→</span>`);
          velBar.innerHTML = `
            <div style="display:flex;justify-content:space-between;align-items:center;gap:6px;flex-wrap:wrap;">
              <span style="font-weight:700;color:#93c5fd;">Cash-Rollover Velocity (${waves.length} Sequential Waves)</span>
              <span style="color:var(--muted);">Total Action: ${fmtMoney(totalDeployed)} • Recycles settled cash between waves</span>
            </div>
            <div class="velocity-waves">${waveHtml}</div>
          `;
          velBar.style.display = "flex";
        } else {
          velBar.style.display = "none";
          velBar.innerHTML = "";
        }
      }

      const filtBar = document.getElementById("curated-filter-bar");
      if (filtBar) {
        filtBar.style.display = (upcomingPlays.length > 0 && placedUpcomingCount > 0) ? "flex" : "none";
        const fAll = document.getElementById("cfilt-all");
        const fOpen = document.getElementById("cfilt-open");
        const fPl = document.getElementById("cfilt-placed");
        if (fAll) fAll.textContent = `All (${upcomingPlays.length})`;
        if (fOpen) fOpen.textContent = `Open Only (${openUpcomingCount})`;
        if (fPl) fPl.textContent = `Placed (${placedUpcomingCount})`;
      }
      const hintEl = document.getElementById("curated-started-hint");
      if (hintEl) {
        const hintParts = [];
        if (startedPlays.length > 0) hintParts.push(`${startedPlays.length} Started`);
        if (passedPlays.length > 0) hintParts.push(`${passedPlays.length} Filtered`);
        hintEl.textContent = hintParts.length > 0
          ? `${hintParts.join(" • ")} →`
          : (allPlays.length > 0 ? "Full Slate →" : "");
      }

      const filteredUpcoming = upcomingPlays.filter(p => {
        const isPl = Boolean(findMatchingTicketForPlay(pendList, p));
        if (curatedFilterMode === "open") return !isPl;
        if (curatedFilterMode === "placed") return isPl;
        return true;
      });

      if (allPlays.length === 0) {
        cList.innerHTML = `<div class="empty-msg">${esc((data && data.curated_raw) || "No curated plays found yet.").replace(/\n/g, "<br>")}</div>`;
      } else if (upcomingPlays.length === 0 && passedPlays.length > 0) {
        cList.innerHTML = `<div class="empty-msg" style="cursor:pointer;" onclick="openCuratedArchiveModal('all')">No Tier 1 or Tier 2 (78%+) curated bets left right now (${passedPlays.length} filtered below 78% / low edge). Tap here to view Full Slate &rarr;</div>`;
      } else if (upcomingPlays.length === 0) {
        cList.innerHTML = `<div class="empty-msg" style="cursor:pointer;" onclick="openCuratedArchiveModal('started')">All ${startedPlays.length} curated game${startedPlays.length === 1 ? "" : "s"} for today have already started. Tap here or the title above to view them &rarr;</div>`;
      } else if (filteredUpcoming.length === 0) {
        cList.innerHTML = `<div class="empty-msg">No ${curatedFilterMode === "open" ? "open" : "placed"} curated bets right now.</div>`;
      } else {
        cList.innerHTML = buildCuratedCardsHtml(filteredUpcoming, data, "main");
      }

      // If the Started / All Today modal is open, refresh it live too
      const archModal = document.getElementById("curated-archive-modal");
      if (archModal && archModal.classList.contains("open")) {
        renderCuratedArchiveModal(window.__activeCuratedTab || "started");
      }
    }

    function renderCuratedArchiveModal(tab) {
      tab = tab || "started";
      window.__activeCuratedTab = tab;
      const startedPlays = window.__startedCuratedPlays || [];
      const allPlays = window.__curatedPlays || [];
      const sCntEl = document.getElementById("curated-tab-started-cnt");
      const aCntEl = document.getElementById("curated-tab-all-cnt");
      if (sCntEl) sCntEl.textContent = String(startedPlays.length);
      if (aCntEl) aCntEl.textContent = String(allPlays.length);

      const tStarted = document.getElementById("curated-tab-started");
      const tAll = document.getElementById("curated-tab-all");
      if (tStarted) tStarted.classList.toggle("active", tab === "started");
      if (tAll) tAll.classList.toggle("active", tab === "all");

      const titleEl = document.getElementById("curated-archive-title");
      const dateLbl = (currentData && currentData.curated_date) ? ` (${currentData.curated_date})` : "";
      if (titleEl) {
        titleEl.textContent = tab === "started"
          ? `Started Curated Bets${dateLbl}`
          : `All Today's Curated Bets${dateLbl}`;
      }

      const listEl = document.getElementById("curated-archive-list");
      const subset = tab === "started" ? startedPlays : allPlays;
      if (!subset || subset.length === 0) {
        listEl.innerHTML = tab === "started"
          ? `<div class="empty-msg">No curated games have started yet today.</div>`
          : `<div class="empty-msg">No curated plays found yet.</div>`;
      } else {
        listEl.innerHTML = buildCuratedCardsHtml(subset, currentData || {}, "modal");
      }
    }

    function openCuratedArchiveModal(tab) {
      let targetTab = tab || "started";
      if (targetTab === "started" && (window.__startedCuratedPlays || []).length === 0 && (window.__curatedPlays || []).length > 0) {
        targetTab = "all";
      }
      renderCuratedArchiveModal(targetTab);
      openModal("curated-archive-modal");
    }

    async function loadData() {
      const btn = document.getElementById("refresh-btn");
      btn.textContent = "Refreshing...";
      try {
        // 1. Prefer Live Apps Script Web App if configured
        const cfg = getLiveConfig();
        if (cfg.url && cfg.pin) {
          const sep = cfg.url.includes("?") ? "&" : "?";
          const r = await fetch(`${cfg.url}${sep}action=dashboard&pin=${encodeURIComponent(cfg.pin)}&t=${Date.now()}`, {
            redirect: "follow",
            cache: "no-store",
          });
          if (r.ok) {
            const j = await r.json();
            if (j.ok && j.dashboard) {
              const liveDash = j.dashboard;
              if ((!liveDash.curated_plays || liveDash.curated_plays.length === 0)) {
                try {
                  const sr = await fetch(`./data.json?t=${Date.now()}`, { cache: "no-store" });
                  if (sr.ok) {
                    const sd = await sr.json();
                    if (sd && sd.curated_plays && sd.curated_plays.length > 0 && sd.curated_date === liveDash.today) {
                      liveDash.curated_plays = sd.curated_plays;
                      liveDash.curated_date = sd.curated_date;
                    }
                  }
                } catch (_) {}
              }
              render(liveDash);
              btn.textContent = "↻ Refresh Live";
              return;
            }
          }
        }

        // 2. Local Python server mode
        if ((window.location.protocol.startsWith("http") && !STATIC_DATA) || window.location.hostname === "localhost" || window.location.hostname === "127.0.0.1") {
          const r = await fetch("/api/dashboard");
          const d = await r.json();
          render(d);
          btn.textContent = "↻ Refresh Live";
          return;
        }

        // 3. Fallback: GitHub Pages static data.json
        const r = await fetch(`./data.json?t=${Date.now()}`, { cache: "no-store" });
        if (r.ok) {
          const freshData = await r.json();
          render(freshData);
        } else if (STATIC_DATA) {
          render(STATIC_DATA);
        }
      } catch (e) {
        if (STATIC_DATA && !currentData) render(STATIC_DATA);
        console.error(e);
      }
      const nowStr = new Date().toLocaleTimeString([], { hour: "2-digit", minute: "2-digit", second: "2-digit" });
      const upEl = document.getElementById("updated-at");
      if (upEl && !upEl.textContent.includes("checked")) {
        upEl.textContent += ` (checked ${nowStr})`;
      }
      btn.textContent = "↻ Refresh Live";
    }

    populateOddsDropdowns();
    populateLineDropdown();
    if (STATIC_DATA) {
      render(STATIC_DATA);
      loadData();
    } else {
      loadData();
    }
    // Auto-refresh live sheet & scores every 60 seconds
    setInterval(loadData, 60000);
  </script>
</body>
</html>
"""


def build_static_html(out_path="docs/index.html"):
    data = fetch_dashboard_data()
    out_dir = os.path.dirname(out_path)
    os.makedirs(out_dir, exist_ok=True)
    html = HTML_TEMPLATE.replace("__INITIAL_DATA_JSON__", json.dumps(data))
    with open(out_path, "w", encoding="utf-8") as f:
        f.write(html)
    json_path = os.path.join(out_dir, "data.json")
    with open(json_path, "w", encoding="utf-8") as f:
        json.dump(data, f)
    print(f"Built static dashboard at {out_path} and {json_path} ({data['updated_at']}).")


class DashboardHandler(BaseHTTPRequestHandler):
    def do_GET(self):
        if self.path == "/api/dashboard":
            try:
                data = fetch_dashboard_data()
                body = json.dumps(data).encode("utf-8")
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.end_headers()
                self.wfile.write(body)
            except Exception as exc:
                self.send_response(500)
                self.end_headers()
                self.wfile.write(json.dumps({"error": str(exc)}).encode("utf-8"))
        elif self.path == "/api/settle":
            self._handle_settle()
        else:
            html = HTML_TEMPLATE.replace("__INITIAL_DATA_JSON__", "null").encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.end_headers()
            self.wfile.write(html)

    def do_POST(self):
        if self.path == "/api/settle":
            self._handle_settle()
        else:
            self.send_response(404)
            self.end_headers()
            self.wfile.write(json.dumps({"ok": False, "error": "Not found"}).encode("utf-8"))

    def _handle_settle(self):
        try:
            import settler

            res = settler.run_settlement()
            res["dashboard"] = fetch_dashboard_data()
            body = json.dumps(res).encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.end_headers()
            self.wfile.write(body)
        except Exception as exc:
            self.send_response(500)
            self.send_header("Content-Type", "application/json")
            self.end_headers()
            self.wfile.write(json.dumps({"ok": False, "error": str(exc)}).encode("utf-8"))

    def log_message(self, format, *args):
        return


def main():
    if "--build-static" in sys.argv:
        build_static_html("docs/index.html")
        return

    port = int(os.environ.get("PORT", "5050"))
    print(f"Starting Betting Curator Web App on http://localhost:{port} ...", flush=True)
    HTTPServer(("0.0.0.0", port), DashboardHandler).serve_forever()


if __name__ == "__main__":
    main()

