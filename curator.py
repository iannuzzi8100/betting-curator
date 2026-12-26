import os
import re
import html
import json
import time
import datetime
import requests
import gspread
from dotenv import load_dotenv
from google.oauth2.service_account import Credentials
from googleapiclient.discovery import build
from google import genai
from google.genai import types
import gemini_models
import quant_signals

load_dotenv()

# Environment / GitHub Secrets
GCP_SA_KEY = os.environ.get("GCP_SA_KEY") or os.environ.get("GCP_SERVICE_ACCOUNT_JSON") or ""
SHEET_ID = (
    os.environ.get("SHEET_ID")
    or os.environ.get("MASTER_SHEET_ID")
    or os.environ.get("SPREADSHEET_ID")
    or os.environ.get("TRACKER_SHEET_ID")
    or os.environ.get("GOOGLE_SHEET_ID")
    or "1TClaBQb82kDz1ddgileMesO3IZ3ePrAp-8G-ScxYkP8"
)
SHEET_NAME = "Betting Tracker & Strategy Log - $100 to $1,000 Challenge"
INTEL_DOC_ID = os.environ.get("INTEL_DOC_ID") or "1vTMvUyr_DABrrzVBU7ah1A8RYn9-sfO1Uu-0Syk2jnU"
GEMINI_API_KEY = os.environ.get("GEMINI_API_KEY", "")
TELEGRAM_BOT_TOKEN = os.environ.get("TELEGRAM_BOT_TOKEN", "")
TELEGRAM_CHAT_ID = os.environ.get("TELEGRAM_CHAT_ID", "")


def get_google_clients():
    scopes = [
        "https://www.googleapis.com/auth/spreadsheets",
        "https://www.googleapis.com/auth/drive",
        "https://www.googleapis.com/auth/documents",
    ]
    if GCP_SA_KEY:
        creds_dict = json.loads(GCP_SA_KEY)
        creds = Credentials.from_service_account_info(creds_dict, scopes=scopes)
    else:
        creds = Credentials.from_service_account_file("credentials.json", scopes=scopes)
    gc = gspread.authorize(creds)
    docs_service = build("docs", "v1", credentials=creds)
    return gc, docs_service


def open_tracker_workbook(gc):
    try:
        return gc.open(SHEET_NAME)
    except Exception:
        return gc.open_by_key(SHEET_ID)


def read_google_doc_text(docs_service, doc_id, today_str=None):
    doc = docs_service.documents().get(documentId=doc_id).execute()
    chunks = []
    for elem in doc.get("body", {}).get("content", []):
        para = elem.get("paragraph")
        if para:
            text = "".join(r.get("textRun", {}).get("content", "") for r in para.get("elements", []))
            chunks.append(text)
    full_text = "".join(chunks)
    if today_str and f"## {today_str} Slate Intel" in full_text:
        start_pos = full_text.index(f"## {today_str} Slate Intel")
        rest = full_text[start_pos:]
        next_sec = re.search(r"\n## \d{4}-\d{2}-\d{2} Slate Intel", rest[1:])
        if next_sec:
            return rest[: next_sec.start() + 1]
        return rest
    return full_text


def _parse_dollar(val):
    if not val:
        return 0.0
    cleaned = str(val).replace("$", "").replace(",", "").strip()
    if cleaned.startswith("(") and cleaned.endswith(")"):
        cleaned = "-" + cleaned[1:-1]
    try:
        return float(cleaned)
    except Exception:
        return 0.0


def _get_min_stake_and_step(eff_br):
    """Dynamic minimum wager floor & rounding step so low bankrolls never deadlock on a hardcoded $2 floor."""
    br = float(eff_br or 0.0)
    if br < 25.0:
        return 0.50, 0.25
    if br < 50.0:
        return 1.00, 0.50
    return 2.00, 0.50


def _round_kelly_stake(raw_amt, eff_br):
    min_st, step = _get_min_stake_and_step(eff_br)
    val = float(raw_amt or 0.0)
    if val <= 0.0:
        return 0.0
    rounded = round(round(val / step) * step, 2)
    return rounded if rounded >= min_st else 0.0


def _calc_half_kelly_target(pick_txt, sport_txt, conf_pct, odds_i, eff_br, is_drawdown, is_alt_line=False):
    """
    Calibrated Variance-Adjusted Fractional Kelly Wager Sizing:
    - Maps Confidence Meter 70-99% -> empirically calibrated win prob 55.0%-63.0%
    - Applies sport & market-type Kelly multiplier:
        * Straight 2-way Moneyline (NBA/NFL/CFB/NCAAM/MLB): 0.50x Kelly
        * High-Variance Leagues (NHL / EPL / UCL / LALIGA): 0.30x Kelly + max 6% drawdown / 8% growth cap
        * Spreads / Totals / Player Props: 0.35x Kelly
    - Tentpole Postseason Adjusted Lines (`is_alt_line=True`, odds -156 to -165): disciplined event stake
      capped at 1.0U (5% BR) and floored at min_st so cash-flow alt cushions are safely sized without heavy vig drag.
    - Hard caps: 15% single / 50% concurrent (Growth) | 10% single / 35% concurrent (Drawdown Brake)
    - $1,000 Goal-Lock Brake: never risk more than needed to cross $1,000.00
    """
    sp_u = str(sport_txt or "").upper()
    pk_u = str(pick_txt or "")
    is_ml = bool(re.search(r"\b(ml|moneyline|to\s+win)\b", pk_u, flags=re.I)) and not bool(
        re.search(r"\b(over|under)\s+\d", pk_u, flags=re.I)
    )
    is_high_var = sp_u in ("NHL", "EPL", "UCL", "UEL", "LALIGA", "SERIEA", "BUNDESLIGA", "LIGUE1")
    if is_high_var:
        k_mult = 0.30
    elif is_ml:
        k_mult = 0.50
    else:
        k_mult = 0.35

    max_single_pct = 0.10 if is_drawdown else 0.15
    if is_high_var:
        max_single_pct = min(max_single_pct, 0.06 if is_drawdown else 0.08)

    b_mult = (odds_i / 100.0) if odds_i > 0 else (100.0 / max(1, abs(odds_i)))
    cp = conf_pct if conf_pct is not None else 74
    p_win = 0.55 + (max(0, min(99, cp) - 70) / 29.0) * 0.08
    if is_alt_line and -165 <= odds_i <= -125:
        # Adjusted postseason cushion (-125 to -165): true win prob reflects the bought cushion (~57-65%),
        # capped at a disciplined 1.0U (5% BR) and floored at min_st so cash-flow alt lines never drop to $0.
        imp_p = abs(odds_i) / (abs(odds_i) + 100.0)
        p_win = min(0.66, max(p_win, imp_p + 0.018))
        full_kelly = max(0.0, (p_win * b_mult - (1.0 - p_win)) / b_mult) if b_mult > 0 else 0.0
        adj_kelly = max(0.035, min(0.05, full_kelly * 0.35))
        max_single_pct = min(max_single_pct, 0.05)
        min_st, _ = _get_min_stake_and_step(eff_br)
        raw_st = max(min_st, min(eff_br * max_single_pct, eff_br * adj_kelly))
    else:
        full_kelly = max(0.0, (p_win * b_mult - (1.0 - p_win)) / b_mult) if b_mult > 0 else 0.0
        adj_kelly = full_kelly * k_mult
        if is_alt_line:
            max_single_pct = min(max_single_pct, 0.05)
            min_st, _ = _get_min_stake_and_step(eff_br)
            raw_st = max(min_st, min(eff_br * max_single_pct, eff_br * adj_kelly))
        else:
            raw_st = min(eff_br * max_single_pct, eff_br * adj_kelly)

    if eff_br < 1000.0 and b_mult > 0:
        raw_st = min(raw_st, (1000.0 - eff_br) / b_mult)
    return {
        "p_win": p_win,
        "full_kelly": full_kelly,
        "adj_kelly": adj_kelly,
        "k_mult": k_mult,
        "max_single_amt": eff_br * max_single_pct,
        "raw_st": raw_st,
    }


def read_tracker_context(gc):
    sh = open_tracker_workbook(gc)
    tracker_ws = sh.worksheet("Challenge Tracker ($100-$1k)")
    rules_ws = sh.worksheet("Unit & Tier Rules")
    audit_ws = sh.worksheet("Strategy Edge & Mistake Audit")

    tracker_rows = tracker_ws.get_all_values()
    rules_rows = rules_ws.get_all_values()
    audit_rows = audit_ws.get_all_values()

    # Deterministic calculation of Settled Bankroll, Pending Wagers, and Available Bankroll
    settled_bankroll = _parse_dollar(tracker_rows[4][0]) if len(tracker_rows) > 4 and tracker_rows[4] else 0.0
    pending_lines = []
    pending_total = 0.0

    header_idx = next((i for i, r in enumerate(tracker_rows) if "Bet ID" in r and "Result" in r), 12)

    def _bet_num(row):
        try:
            return int(str(row[0]).strip().split("-")[1])
        except Exception:
            return 0

    bet_rows_chrono = sorted(
        [r for r in tracker_rows[header_idx + 1 :] if r and r[0].strip().startswith("BET-")],
        key=_bet_num,
    )
    peak_bankroll = max(100.0, settled_bankroll)
    for r in bet_rows_chrono:
        if len(r) > 10 and r[0].strip() and r[10].strip().lower() == "pending":
            bet_id = r[0].strip()
            bet_type = r[3].strip() if len(r) > 3 else ""
            selection = r[5].strip() if len(r) > 5 else ""
            odds = r[6].strip() if len(r) > 6 else ""
            stake_val = _parse_dollar(r[8]) if len(r) > 8 else 0.0
            pending_total += stake_val
            pending_lines.append(f"- {bet_id} (${stake_val:.2f}) [{bet_type}]: {selection} ({odds})")
        elif len(r) > 13 and r[0].strip() and r[10].strip().lower() in ("won", "lost", "push"):
            rb = _parse_dollar(r[13])
            if rb > 0:
                settled_bankroll = rb
                if rb > peak_bankroll:
                    peak_bankroll = rb

    available_bankroll = max(0.0, round(settled_bankroll - pending_total, 2))
    is_drawdown = (settled_bankroll < 75.0) or (peak_bankroll > 0 and ((peak_bankroll - settled_bankroll) / peak_bankroll) > 0.20)
    max_conc_ratio = 0.35 if is_drawdown else 0.50
    max_exposure_cap = round(settled_bankroll * max_conc_ratio, 2)
    remaining_cap_amt = max(0.0, round(max_exposure_cap - pending_total, 2))
    unit_val_banner = round(settled_bankroll * 0.05, 2)

    if is_drawdown:
        active_tier = f"Drawdown Brake Active (< $75 or >20% off ${peak_bankroll:.2f} peak | 1U = ${unit_val_banner:.2f} | Half-Kelly 10% Single / 35% Concurrent)"
    else:
        active_tier = f"Growth Mode (1U = ${unit_val_banner:.2f} = 5% BR | Half-Kelly 15% Single / 50% Concurrent)"

    verified_bankroll_banner = (
        f"VERIFIED LEDGER NUMBERS (USE EXACTLY THESE IN OUTPUT HEADER):\n"
        f"- Settled Bankroll: ${settled_bankroll:.2f} (Challenge Peak: ${peak_bankroll:.2f})\n"
        f"- Active Mode: {active_tier}\n"
        f"- Pending Wagers Total: ${pending_total:.2f} ({len(pending_lines)} active ticket(s))\n"
        f"- Available Unstaked Bankroll: ${available_bankroll:.2f}\n"
        f"- {int(max_conc_ratio * 100)}% Max Concurrent Exposure Cap: ${max_exposure_cap:.2f} (Remaining Headroom: ${remaining_cap_amt:.2f})\n"
        f"- Active Pending Tickets:\n"
        + ("\n".join(pending_lines) if pending_lines else "  * None")
    )

    summary_block = verified_bankroll_banner + "\n\n" + "\n".join([" | ".join(r[:20]) for r in tracker_rows[:12]])
    recent_bets = "\n".join([" | ".join(r[:20]) for r in bet_rows_chrono[-15:]])
    rules_text = "\n".join([" | ".join(r[:8]) for r in rules_rows])
    audit_text = "\n".join([" | ".join(r[:8]) for r in audit_rows])

    ledger_meta = {
        "settled": settled_bankroll,
        "peak": peak_bankroll,
        "is_drawdown": is_drawdown,
        "pending_total": pending_total,
        "available": available_bankroll,
        "max_cap": max_exposure_cap,
        "remaining_cap": remaining_cap_amt,
        "pending_lines": pending_lines,
    }
    return summary_block, recent_bets, rules_text, audit_text, ledger_meta


def _get_gemini_flash_models(client, max_models=6):
    """Delegates to centralized version-aware Gemini Flash model resolver (live discovery + verified manifest)."""
    return gemini_models.get_flash_models(client=client, max_models=max_models)


def run_argon_curation(today_str, summary_block, recent_bets, rules_text, audit_text, intel_text, ledger_meta=None):
    ledger_meta = ledger_meta or {"settled": 20.0, "peak": 100.0, "is_drawdown": True, "pending_total": 0.0, "available": 20.0, "max_cap": 7.0, "remaining_cap": 7.0, "pending_lines": []}
    remaining_cap = ledger_meta["remaining_cap"]
    available_bankroll = ledger_meta["available"]
    settled_bankroll = float(ledger_meta.get("settled", 0.0) or 0.0)
    min_stake, stake_step = _get_min_stake_and_step(settled_bankroll)

    # Deterministic Concurrent Exposure Cap Guardrail:
    # If active slate is already at/near the max concurrent cap,
    # switch into PRE-TIPOFF ACTIVE-TICKET RISK & INJURY AUDIT MODE instead of recommending extra bets!
    if remaining_cap < min_stake:
        if not ledger_meta["pending_lines"]:
            return (
                f"🎯 *{today_str} Hard Rock Bet Slate*\n"
                f"Bankroll: ${settled_bankroll:.2f} | Pending: $0.00 | Available: ${available_bankroll:.2f}\n\n"
                f"• Holding — remaining exposure cap (${remaining_cap:.2f}) is below minimum ${min_stake:.2f} stake."
            )
        return run_active_ticket_audit(today_str, summary_block, intel_text, ledger_meta)

    # Phase 1 Half-Kelly Smart Wager Engine (1U = 5% BR, 15% single / 50% concurrent; Drawdown Brake -> 10% / 35%)
    peak_bankroll = float(ledger_meta.get("peak") or max(100.0, settled_bankroll))
    unit_val = round(settled_bankroll * 0.05, 2)
    is_drawdown = bool(ledger_meta.get("is_drawdown")) or (settled_bankroll < 75.0) or (peak_bankroll > 0 and ((peak_bankroll - settled_bankroll) / peak_bankroll) > 0.20)
    max_single_pct = 10 if is_drawdown else 15
    max_conc_pct = 35 if is_drawdown else 50
    max_single_amt = round(min(available_bankroll, max(min_stake, settled_bankroll * (max_single_pct / 100.0))), 2)
    max_conc_amt = round(settled_bankroll * (max_conc_pct / 100.0), 2)
    stake_t1_solo = round(round(max_single_amt / stake_step) * stake_step, 2)
    stake_t2_solo = round(round(min(max_single_amt, max(min_stake, settled_bankroll * (0.06 if is_drawdown else 0.09))) / stake_step) * stake_step, 2)
    stake_t3_solo = round(round(min(max_single_amt, max(min_stake, settled_bankroll * (0.04 if is_drawdown else 0.06))) / stake_step) * stake_step, 2)

    # Always run All-League Best-EV Mode 7 days a week — never block any sport on weekends
    est_now = datetime.datetime.now(datetime.timezone(datetime.timedelta(hours=-5)))
    dow = est_now.weekday()
    league_rule = (
        "**ALL-LEAGUE BEST-EV TIME-SLOT MODE (7 DAYS A WEEK — NEVER BLOCK A SPORT):** Pick the highest-conviction plays across EVERY active league today "
        "(CFB FBS/FCS, NFL, NBA, NHL, NCAAM, EPL, UCL, UEL, LALIGA, SERIEA, BUNDESLIGA, LIGUE1, MLB) — staggered across every remaining ~3-hour betting window "
        "so each window settles and compounds the resulting bankroll into the next window. "
        "Use exact league tags `UCL`, `UEL`, `LALIGA`, `SERIEA`, `BUNDESLIGA`, `LIGUE1`."
    )
    slate_header_tag = "All-League Confidence Meter Time-Slot Slate"

    # Deterministic-First Curation Engine:
    # Whenever Section 3 contains Python-computed [CONFIDENCE METER: XX%] quant lines (Full-Game Sides,
    # Game Totals, L10-Verified Player Props, and [MARQUEE BEST BET] tags), build the curated slate
    # deterministically so every refresh is 100% stable, strictly 1-bet-per-game, and immune to
    # lightweight LLM (Flash-Lite) truncation or hallucinated lines/times.
    if "[CONFIDENCE METER:" in (intel_text or ""):
        print(
            "Using Deterministic Confidence Meter Curation Engine (structured quant tags detected; zero LLM truncation risk).",
            flush=True,
        )
        return _build_deterministic_curated_slate(
            today_str=today_str,
            slate_header_tag=slate_header_tag,
            intel_text=intel_text,
            ledger_meta=ledger_meta,
            est_now=est_now,
            dow=dow,
        )

    client = genai.Client(
        api_key=GEMINI_API_KEY,
        http_options=types.HttpOptions(api_version="v1beta", timeout=30_000),
    )

    prompt = f"""
You are the Argon Quantitative Sports Betting Engine driving a rapid-compounding $100 to $1,000 Hard Rock Bet Challenge using our **Deterministic 0–100 Confidence Meter** and **Sequential Time-Slot Compounding**.
Today's Date: {today_str} | Current Time: {est_now.strftime('%I:%M %p EST').lstrip('0')}

### 1. LIVE BANKROLL & RECENT LEDGER
{summary_block}

Recent Bets:
{recent_bets}

### 2. UNIT & TIER RULES + HISTORICAL MISTAKE AUDIT
{rules_text}

{audit_text}

### 3. SCRAPED SLATE INTEL (INCLUDES `[MARQUEE BEST BET]` & `[CONFIDENCE METER: XX% ...]` TAGS)
{intel_text[:95000]}

### 4. DATA-CALIBRATED QUALIFICATION FLOORS + MARQUEE BEST-BET RULES (10 HARD MANDATES):
1. **CALIBRATED MARKET FLOORS (ZERO LOW-CONFIDENCE OR PASS ROWS):**
   - **Spreads & Game Totals (`>= 74%` when backed by a proven winning pillar — `HRB Stale Line`, `L5 Form/Pace`, or `Sharp Steam`; otherwise `>= 78%`):** Spreads and Game Totals are our highest-ROI markets (`+7.1% ROI` across `239` shadow plays) — prioritize them!
   - **Moneylines (`>= 78%`):** Include Tier 1 (`88%–99%`) and Tier 2 (`78%–87%`) Moneylines only.
   - **Player Props (STRICT BAR: `>= 80%` if backed by Pinnacle/HRB sharp discrepancy `[SHARP PROP QUANT]`, else `>= 86%` `[QUANT PROP VERIFIED]`):** Player Props are historically negative ROI (`-10.0%` shadow) unless backed by a real sharp price gap or elite `86%+` confluence — skip ordinary `74–85%` ESPN props (they are still shadow-graded automatically).
   - **DETERMINISTIC SCORE ANCHOR (ZERO INFLATION):** Copy the exact `[CONFIDENCE METER: XX%]` score from Section 3 verbatim (adjust by at most `-5%` to `+3%` ONLY for verified breaking injury/lineup news; NEVER invent extra bonus points or inflate unverified single-book player props past `75%`).
   - **NEVER** include any play below its calibrated floor (no leans, no `PASS` rows). If a window has no qualifying play, simply omit that window.
   - Cover remaining upcoming games strictly after `{est_now.strftime('%I:%M %p EST').lstrip('0')}` in chronological order.
   - {league_rule}
2. **MARQUEE / PLAYOFF / BOWL / CHAMPIONSHIP MANDATE:**
   - Section 3 has already scanned ALL Hard Rock Bet markets (Full-Game ML, Spread, Total, 1H, Player Props, and **Live Alternate Lines `[ALT LINE]`** for Playoffs, Big Bowls, Championships & Major Tournaments) and emitted `[MARQUEE BEST BET]` lines.
   - For every `[MARQUEE BEST BET]` in an allowed league today, include that exact bet and tag it with `[MARQUEE]` (plus `[ALT LINE]` if it is a postseason/bowl adjusted line, which is authorized down to `-165`): e.g. `8:00 PM EST • Away @ Home (CFB) [MARQUEE] [ALT LINE] — Away +7.5 (-150) — $XX.XX (X.XU) — 82% 💎`.
   - Regular-season games marked `[MARQUEE SKIP]` must still be **OMITTED COMPLETELY** — never force a weak regular-season bet.
3. **CALIBRATED HALF-KELLY & OVERLAP-SAFE WAGER SIZING (CURRENT BR = ${settled_bankroll:.2f} | 1U = ${unit_val:.2f} = 5% BR):**
   - **NO ARTIFICIAL PER-WINDOW PLAY CAP (GOVERNED BY MARKET FLOORS & EXPOSURE CAP):** Include **all** qualifying plays that fit within your concurrent exposure cap (1 game market + optional uncorrelated sharp prop per game). Every play MUST have an explicit `$XX.XX (X.XU)` wager.
   - **HARD CONCURRENT OVERLAP CAP ({max_conc_pct}% BR = ${max_conc_amt:.2f}) & SINGLE-BET CAP ({max_single_pct}% BR = ${max_single_amt:.2f}):** Never let overlapping games exceed {max_conc_pct}% of bankroll at risk simultaneously.
   - **ODDS-ADJUSTED HALF-KELLY GUIDELINES (0.50x ML | 0.35x Spread/Total/Prop | 0.30x NHL/Soccer Cap):**
     * **🔥 TIER 1 (`88%–99%`):** Up to ~{max_single_pct}% BR (~${stake_t1_solo:.2f}, trimmed slightly on heavier `-130` to `-150` juice or spreads).
     * **💎 TIER 2 (`78%–87%`) & PROVEN-PILLAR SPREAD/TOTAL (`74%–77%`):** ~5%–12% BR (~${stake_t2_solo:.2f}), scaled down on heavier juice (`-130+`) or overlapping windows.
     * **🎯 $1,000 GOAL-LOCK BRAKE:** Never wager more than needed to reach `$1,000.00` total bankroll.
     * **⛔ BELOW MARKET FLOOR:** DO NOT OUTPUT (strictly omit).
4. **100% STRAIGHT-BET COMPOUNDING ENGINE (ZERO SGPs / ZERO PARLAYS):**
   - Recommend **100% Straight Bets** (Moneyline, Spread, Total, 1st-Half, or Straight Player Prop). Never recommend SGPs or Parlays.
5. **MONEYLINE SWEET-SPOT PRIORITY & "-155 TO +130" BAND:**
   - **STRONGLY PRIORITIZE STRAIGHT MONEYLINES (`-110` to `-155`)** whenever a strong favorite is available on the ML at `-155` or better over laying `-4.5` to `-6.5`!
   - Restrict all plays to **`-155` to `+130`**. Never lay `-175+` heavy juice and never chase `+150+` longshots.
6. **STRICT SPREAD DISCIPLINE (`-3.5` PREFERRED, `-6.5` HARD CAP / `-7.5` CFB):**
   - Prefer small spreads (`-0.5` to `-3.5`). Only lay `-4.0` to `-6.5` when 2+ independent quantitative edges align. Never lay steeper than `-6.5` (`-7.5` in CFB).
7. **NEVER CHASE LATE STEAM:**
   - Strictly ignore any side or total tagged `[⚠️ ... ALREADY STEAMED — DO NOT CHASE LATE]`.
8. **STRICT 1-BET-PER-GAME DIVERSIFICATION:**
   - Never recommend 2 bets from the same game.
9. **STRICT FACTUAL GROUNDING (ZERO HALLUCINATIONS):**
   - ONLY cite odds, records, L5 form, FPI/BPI numbers, prop lines, and Confidence Meter scores that appear **verbatim** in Section 3 above.
10. **LINEUP GUARDRAIL:** If any recommended play involves a key player listed as `Questionable` or `Day-To-Day`, append `[WAIT FOR LINEUP]`.

### STRICT FORMATTING RULES (STREAMLINED HEADLINE + EXPANDABLE DRAWER DATA):
- Output ONLY the template below. NO extra paragraphs, NO UTC timestamps, NO `PASS` rows.
- **EXACT GAME START TIME ONLY:** On every numbered play, use the game's **EXACT start time in EST** from Section 3 (e.g. `3:00 PM EST`, `7:00 PM EST`).
- On each numbered headline (`1.`, `2.`, etc.), show ONLY: `Exact Time EST • Away @ Home (League) — Bet (Odds) — $XX.XX (X.XU) — XX% Icon` (adding `[MARQUEE]` right after `(League)` for marquee/primetime games).
- Underneath each numbered headline, include the two structured drawer lines (`- Game & Line:` and `- Confidence Math:`).

🎯 *{today_str} {slate_header_tag}*
Bankroll: $XX.XX | Pending: $XX.XX | Available: $XX.XX

*Pending ($XX.XX):*
• *None* (or list active pending BET-XXX rows if any)

*Today's Curated Plays:*

1. 3:00 PM EST • Away Team @ Home Team (NFL) [MARQUEE] — Player Name Over 64.5 Rush Yds (-110) — $XX.XX (X.XU) — 84% 💎
   - Game & Line: [Records, Full Spread / ML / Total O/U, Marquee reason, and sharp book comparison from Section 3]
   - Confidence Math: [Base 50% + exact comma-separated Pillar/EV points from Section 3 = XX% (Tier Name)]

2. 7:00 PM EST • Away Team @ Home Team (NBA) — Pick Name ML (-130) — $XX.XX (X.XU) — 89% 🔥
   - Game & Line: [Records, Full Spread / ML / Total O/U, L5 Form & avg margin, ESPN BPI/FPI Win Prob, and any line steam from Section 3]
   - Confidence Math: [Base 50% + exact comma-separated Pillar points from Section 3 = XX% (Tier Name)]
(Continue in chronological order for all qualifying Tier 1 & Tier 2 78%+ plays; if ZERO plays clear 78% all day, output `• Holding — no plays cleared the Tier 1/2 (78%+ confidence) floor today.`)
"""
    candidate_models = _get_gemini_flash_models(client, max_models=4)
    model_errors = []
    for round_idx in range(2):
        round_models = candidate_models if round_idx == 0 else candidate_models[:2]
        if round_idx == 1:
            print("Retrying top Gemini Flash models after brief 3s backoff...", flush=True)
            time.sleep(3)
        for model_id in round_models:
            try:
                response = client.models.generate_content(
                    model=model_id,
                    contents=prompt,
                )
                if response and response.text:
                    txt = response.text.strip()
                    if available_bankroll >= min_stake and ("Holding —" in txt or "1." not in txt) and "no plays cleared" not in txt.lower():
                        msg = f"{model_id}: returned stub without numbered plays ({txt[:80]})"
                        print(msg)
                        model_errors.append(msg)
                        continue
                    return _filter_and_size_gemini_slate(txt, ledger_meta, intel_text=intel_text)
            except Exception as exc:
                err_s = f"{model_id}: {type(exc).__name__}: {str(exc)[:140]}"
                print(f"Model {err_s}")
                model_errors.append(err_s)

    print(
        f"::warning::All Gemini models unavailable ({' | '.join(model_errors[:4])}); falling back to deterministic Confidence Meter slate.",
        flush=True,
    )
    return _build_deterministic_curated_slate(
        today_str=today_str,
        slate_header_tag=slate_header_tag,
        intel_text=intel_text,
        ledger_meta=ledger_meta,
        est_now=est_now,
        dow=dow,
    )


def _extract_intel_confidence_index(intel_text):
    """
    Indexes deterministic `[CONFIDENCE METER: XX% ...]` lines from the scraped Intel Doc so
    `_filter_and_size_gemini_slate` can anchor Gemini's final confidence % to Python's quant score
    (preventing LLM optimism inflation).
    """
    entries = []
    stop_words = {
        "the", "and", "for", "with", "over", "under", "total", "points", "rebounds",
        "assists", "yards", "shots", "goals", "est", "window", "quant", "marquee",
        "best", "bet", "prop", "steam", "line", "sharp", "play", "top", "pass",
        "base", "tier", "high", "edge", "open", "now", "from", "fav", "dog",
    }
    for ln in (intel_text or "").splitlines():
        if "[CONFIDENCE METER:" not in ln:
            continue
        m_cm = re.search(r"\[CONFIDENCE METER:\s*(\d{2,3})%", ln)
        if not m_cm:
            continue
        score_i = min(99, int(m_cm.group(1)))
        m_sp = re.search(
            r"\[(CFB|NCAAF|NFL|NBA|NCAAM|NCAAB|CBB|NHL|MLB|EPL|UCL|UEL|LALIGA|LA LIGA|SERIEA|BUNDESLIGA|LIGUE1)\b",
            ln,
            flags=re.I,
        )
        sp = (m_sp.group(1).upper() if m_sp else "")
        if sp in ("CBB", "NCAAB"):
            sp = "NCAAM"
        elif sp == "NCAAF":
            sp = "CFB"
        elif sp == "LA LIGA":
            sp = "LALIGA"
        prefix = ln.split("[CONFIDENCE METER:")[0]
        toks = {
            w.lower()
            for w in re.findall(r"[A-Za-z]{3,}", prefix)
            if w.lower() not in stop_words
        }
        has_pinnacle = bool(re.search(r"Pinnacle|Multi-Book Sharp Consensus|QUANT PROP VERIFIED", ln, flags=re.I))
        if toks:
            entries.append({"sport": sp, "score": score_i, "tokens": toks, "has_pinnacle": has_pinnacle})
    return entries


def _match_intel_confidence(sport, clean_hl, sublines, intel_entries):
    """Matches a Gemini curated play block back to its scraped deterministic Confidence Meter entry."""
    if not intel_entries:
        return None
    blob = clean_hl + " " + " ".join(sublines[:1])
    play_toks = {w.lower() for w in re.findall(r"[A-Za-z]{3,}", blob)}
    best = None
    best_overlap = 0
    for ent in intel_entries:
        if sport and ent["sport"] and sport != ent["sport"]:
            continue
        ov = len(play_toks & ent["tokens"])
        if ov > best_overlap:
            best_overlap = ov
            best = ent
    if best and best_overlap >= 2:
        return best
    return None


def _is_player_prop_pick(pick_seg, clean_hl):
    txt = f"{pick_seg} {clean_hl}"
    return bool(
        re.search(
            r"\b(?:rebounds?|assists?|points?\s+(?:over|under)|(?:over|under)\s+\d+(?:\.\d+)?\s+(?:pts|points?|rebs?|rebounds?|asts?|assists?|pra|pr|pa|ra|3pm|threes?|sog|shots?|saves?|goals?|pass(?:ing)?\s+yds?|rush(?:ing)?\s+yds?|rec(?:eiving)?\s+yds?|yards?|tds?|touchdowns?|blocks?|steals?|strikeouts?|hits?)|total\s+(?:rebounds?|assists?|passing|rushing|receiving|shots|saves))\b",
            txt,
            flags=re.I,
        )
    )


def _filter_and_size_gemini_slate(txt, ledger_meta, intel_text=""):
    """
    Post-processes Gemini's curated slate with our exact Tier 1/2 (>=78%) & Half-Kelly engine so that:
    - Each play's confidence % is anchored within [-5%, +3%] of Python's deterministic Section 3
      [CONFIDENCE METER: XX%] score (preventing LLM score inflation).
    - Unmodeled single-book Player Props (without Pinnacle/Multi-Book Sharp Consensus or QUANT PROP VERIFIED L10 backing) are capped <= 75%.
    - Any explicit PASS, sub-78% (Tier 3/4), or low-edge play whose Half-Kelly stake rounds below $2.00 is dropped
      before reaching Telegram or Curator Feed.
    - Surviving plays have exact $0.50-rounded Half-Kelly $XX.XX (X.XU) wagers and clean 1..N numbering.
    """
    settled_br = float((ledger_meta or {}).get("settled", 0.0) or 0.0)
    if settled_br <= 0 or not txt or not re.search(r"^\s*1\.\s+", txt, flags=re.M):
        return txt

    intel_entries = _extract_intel_confidence_index(intel_text)
    peak_br = float((ledger_meta or {}).get("peak") or max(100.0, settled_br))
    is_dd = bool((ledger_meta or {}).get("is_drawdown")) or (settled_br < 75.0) or (peak_br > 0 and ((peak_br - settled_br) / peak_br) > 0.20)
    unit_val = max(0.01, settled_br * 0.05)

    lines = txt.splitlines()
    header_lines = []
    blocks = []
    cur_block = None
    in_plays = False

    for ln in lines:
        m_num = re.match(r"^\s*\d+\.\s+(.+)$", ln)
        if m_num:
            in_plays = True
            if cur_block:
                blocks.append(cur_block)
            cur_block = {"headline": m_num.group(1).strip(), "sublines": []}
        elif not in_plays:
            header_lines.append(ln)
        elif cur_block is not None:
            if ln.strip() or (cur_block["sublines"] and ln.strip()):
                cur_block["sublines"].append(ln)
    if cur_block:
        blocks.append(cur_block)

    if not blocks:
        return txt

    kept_blocks = []
    dropped_cnt = 0
    for blk in blocks:
        hl = blk["headline"]
        clean_hl = hl.replace("*", "").strip()
        if "⛔" in clean_hl or "NO GOOD PLAY" in clean_hl.upper() or re.search(r"\bPASS\b(?!\s+(?:YDS?|YARDS?|TDS?|ATT|COMP|INT))", clean_hl.upper()):
            dropped_cnt += 1
            continue

        # Extract sport
        sport = ""
        m_sp = re.search(r"[\(\[•]\s*(CFB|NCAAF|NFL|NBA|NCAAM|NCAAB|CBB|NHL|MLB|EPL|UCL|UEL|LALIGA|LA LIGA|SERIEA|BUNDESLIGA|LIGUE1|SOCCER)\s*[\)\]]", clean_hl, flags=re.I)
        if m_sp:
            sport = m_sp.group(1).strip().upper()
            if sport in ("CBB", "NCAAB"):
                sport = "NCAAM"

        # Extract pick segment
        pick_seg = clean_hl
        if "—" in clean_hl:
            parts = [p.strip() for p in clean_hl.split("—") if p.strip()]
            if len(parts) >= 2:
                pick_seg = parts[1]

        # Extract American odds
        m_odds = re.search(r"\(([+-]\d{3,4})\)", pick_seg) or re.search(r"\(([+-]\d{3,4})\)", clean_hl)
        odds_i = int(m_odds.group(1)) if m_odds else -110

        # Extract confidence %
        conf_pct = None
        m_tail_c = re.search(r"[—-]\s*\[?(\d{2,3})%\s*([^\]]*)\]?$", clean_hl)
        if m_tail_c:
            ctx = (m_tail_c.group(2) or "").upper()
            if "BR" not in ctx and "BANKROLL" not in ctx:
                conf_pct = int(m_tail_c.group(1))
        for sl in blk["sublines"]:
            low_sl = sl.lower()
            if "confidence math:" in low_sl or "confidence:" in low_sl:
                pm = re.search(r"=\s*(\d{2,3})\s*%", sl) or re.search(r"(\d{2,3})\s*%", sl)
                if pm:
                    conf_pct = int(pm.group(1))
                    break

        if conf_pct is not None:
            conf_pct = min(99, conf_pct)

        # Anchor Gemini's confidence % to Python's deterministic Section 3 Confidence Meter (max -5% / +3% drift)
        anchored_changed = False
        intel_hit = _match_intel_confidence(sport, clean_hl, blk["sublines"], intel_entries)
        if intel_hit and conf_pct is not None:
            lo_cap = max(20, intel_hit["score"] - 5)
            hi_cap = min(99, intel_hit["score"] + 3)
            clamped_c = max(lo_cap, min(hi_cap, conf_pct))
            if clamped_c != conf_pct:
                conf_pct = clamped_c
                anchored_changed = True

        # Data-calibrated market floor:
        # - Player Props: 80% when backed by Pinnacle/HRB sharp discrepancy, else 86% strict floor
        # - Spreads & Game Totals: 74% when backed by proven winning pillar (HRB Stale Line / L5 Form / Sharp Steam), else 78%
        # - Moneylines & Other: 78%
        sublines_blob = " ".join(blk["sublines"])
        is_prop_pick = _is_player_prop_pick(pick_seg, clean_hl)
        is_sharp_prop_pick = is_prop_pick and (
            bool(intel_hit and intel_hit.get("has_pinnacle"))
            or bool(quant_signals.SHARP_PROP_BACKED_RE.search(sublines_blob))
        )
        if is_prop_pick:
            has_any_prop_ver = is_sharp_prop_pick or bool(
                re.search(r"QUANT PROP VERIFIED|L10 Hit Rate", sublines_blob, flags=re.I)
            )
            if not has_any_prop_ver and (conf_pct is None or conf_pct > 75):
                conf_pct = 75
                anchored_changed = True

        min_req_conf = quant_signals.get_min_conf_floor(
            pick_seg or clean_hl,
            reasons_txt=sublines_blob,
            is_prop=is_prop_pick,
            is_sharp_prop=is_sharp_prop_pick,
            sport=sport,
        )
        if conf_pct is not None and conf_pct < min_req_conf:
            dropped_cnt += 1
            continue

        is_alt_line_pick = bool(re.search(r"\[ALT LINE\]|Tentpole Adjusted|HRB Live Alt Line", f"{clean_hl} {sublines_blob}", flags=re.I))
        min_allowed_odds = -165 if is_alt_line_pick else -155
        if odds_i < min_allowed_odds or odds_i > 130:
            dropped_cnt += 1
            continue

        kp = _calc_half_kelly_target(pick_seg, sport, conf_pct, odds_i, settled_br, is_dd, is_alt_line=is_alt_line_pick)
        min_st, _step = _get_min_stake_and_step(settled_br)
        stake = _round_kelly_stake(kp["raw_st"], settled_br)
        if stake < min_st:
            dropped_cnt += 1
            continue

        units = round(stake / unit_val, 1)
        wager_str = f"${stake:.2f} ({units:.1f}U)"

        # Replace existing "$XX.XX (X.XU)" or "$XX.XX" in headline with exact Half-Kelly wager
        new_hl = re.sub(
            r"\$\d+(?:\.\d{1,2})?(?:\s*\(\d+(?:\.\d+)?U\))?",
            lambda _m: wager_str,
            hl,
            count=1,
        )
        # Sync anchored / clamped confidence % into headline & confidence math sublines before Telegram dispatch
        if conf_pct is not None and (anchored_changed or re.search(r"(?<!\+)\b1\d{2}%", new_hl)):
            new_hl = re.sub(r"([—-]\s*\[?)\d{2,3}%", rf"\g<1>{conf_pct}%", new_hl)
        new_hl = re.sub(r"(?<!\+)\b1\d{2}%", "99%", new_hl)
        clean_sublines = []
        for sl in blk["sublines"]:
            if "confidence" in sl.lower():
                if conf_pct is not None and anchored_changed:
                    sl = re.sub(r"=\s*\d{2,3}\s*%", f"= {conf_pct}%", sl)
                sl = re.sub(r"(?<!\+)\b1\d{2}\s*%", "99%", sl)
            clean_sublines.append(sl)
        kept_blocks.append({"headline": new_hl, "sublines": clean_sublines})

    min_st_msg, _ = _get_min_stake_and_step(settled_br)
    if dropped_cnt:
        print(
            f"Tier 1/2 & Half-Kelly Slate Filter: Kept {len(kept_blocks)} Tier 1/2 (78%+) play(s), dropped {dropped_cnt} sub-78% / PASS / <${min_st_msg:.2f} play(s).",
            flush=True,
        )

    out_lines = list(header_lines)
    while out_lines and not out_lines[-1].strip():
        out_lines.pop()

    if not kept_blocks:
        out_lines.append("")
        out_lines.append(f"• Holding — no plays cleared the Tier 1/2 (78%+ confidence) & ${min_st_msg:.2f} Half-Kelly edge floor.")
        return "\n".join(out_lines)

    for idx, blk in enumerate(kept_blocks, start=1):
        out_lines.append("")
        out_lines.append(f"{idx}. {blk['headline']}")
        for sl in blk["sublines"]:
            if sl.strip():
                out_lines.append(sl)

    return "\n".join(out_lines)


def _build_deterministic_curated_slate(today_str, slate_header_tag, intel_text, ledger_meta, est_now, dow):
    """
    Deterministic fallback curator when Gemini API experiences 503/504 high-demand outages.
    Parses the Python-computed [CONFIDENCE METER: XX% ...] quant lines from today's scraped Intel Doc
    and formats them identically to Gemini's output so the dashboard and Telegram never miss a slate.
    """
    settled_br = float(ledger_meta.get("settled", 0.0) or 0.0)
    pending_tot = float(ledger_meta.get("pending_total", 0.0) or 0.0)
    avail_br = float(ledger_meta.get("available", 0.0) or 0.0)
    pending_lines = ledger_meta.get("pending_lines") or []

    # Never block any league on weekends — always evaluate all active sports
    allowed_leagues = None

    def _time_to_min(t_str):
        m_t = re.search(r"(\d{1,2}):(\d{2})\s*(AM|PM)", t_str or "", flags=re.I)
        if not m_t:
            return 24 * 60
        hr = int(m_t.group(1))
        mn = int(m_t.group(2))
        ap = m_t.group(3).upper()
        if ap == "PM" and hr != 12:
            hr += 12
        if ap == "AM" and hr == 12:
            hr = 0
        return hr * 60 + mn

    now_min = est_now.hour * 60 + est_now.minute
    candidates = []
    seen_matchups = set()

    # Pass 1: Parse [MARQUEE BEST BET] lines first so a marquee game's highest-confidence play
    # across ALL markets (Full-Game ML/Spread/Total, 1H, or Player Props) takes precedence.
    for ln in (intel_text or "").splitlines():
        if "[MARQUEE BEST BET]" not in ln or "[CONFIDENCE METER:" not in ln or " -> " not in ln:
            continue
        hdr_part, rest_body = ln.strip().split(" -> ", 1)
        m_mq = re.match(
            r"^\s*-\s*\[MARQUEE BEST BET\]\s*\[([A-Z0-9]+)\]\s*\[WINDOW\s*(\d+):[^\]]*\]\s*\(([^)]+)\)\s*(.+?)\s*\((.+)\)$",
            hdr_part.strip(),
        )
        if not m_mq:
            continue
        league = m_mq.group(1).strip().upper()
        if league in ("CBB", "NCAAB"):
            league = "NCAAM"
        if allowed_leagues and league not in allowed_leagues:
            continue
        win_num = int(m_mq.group(2))
        time_est = m_mq.group(3).strip()
        matchup = m_mq.group(4).strip()
        mq_reason = m_mq.group(5).strip()
        rest_body = rest_body.strip()

        m_cm = re.search(
            r"\[CONFIDENCE METER:\s*(\d{2,3})%\s*\|[^|]+\|\s*([^->]+?)\s*->\s*Top Play:\s*([^\]]+)\]",
            rest_body,
        )
        if not m_cm:
            continue
        conf_pct = min(99, int(m_cm.group(1)))
        tier_txt = m_cm.group(2).strip()
        top_play_full = m_cm.group(3).strip()

        pick_str = top_play_full
        reasons_str = ""
        m_pr = re.match(r"^(.+?\([+-]\d{3,4}\))\s*\((.+)\)$", top_play_full)
        if m_pr:
            pick_str = m_pr.group(1).strip()
            reasons_str = m_pr.group(2).strip()

        mq_is_prop = _is_player_prop_pick(pick_str, rest_body)
        mq_min_conf = quant_signals.get_min_conf_floor(
            pick_str,
            reasons_txt=f"{reasons_str} {rest_body}",
            is_prop=mq_is_prop,
            sport=league,
        )
        if conf_pct < mq_min_conf:
            continue

        mq_is_alt = "[ALT LINE]" in rest_body
        m_tb = re.search(r"\[(CFP PLAYOFF|BOWL GAME|CHAMPIONSHIP|SUPER BOWL|NFL PLAYOFF|NBA FINALS|NBA CUP|NBA PLAYOFF|STANLEY CUP|NHL PLAYOFF|MARCH MADNESS|TOURNAMENT|UCL KNOCKOUT|UEL KNOCKOUT)\]", rest_body)
        mq_badge = m_tb.group(1) if m_tb else ""

        m_odds = re.search(r"\(([+-]\d{3,4})\)", pick_str)
        if m_odds:
            o_int = int(m_odds.group(1))
            min_o = -165 if mq_is_alt else -155
            if o_int < min_o or o_int > 130:
                continue

        t_min = _time_to_min(time_est)
        if t_min < now_min - 5:
            continue

        gl_m = re.search(r"\|\s*Game & Line:\s*(.+)$", rest_body)
        game_line = f"{mq_reason} | {gl_m.group(1).strip()}" if gl_m else f"{mq_reason} | {matchup}"
        mk_key = f"{league}:{' '.join(matchup.lower().split())}"
        mq_bucket = "prop" if mq_is_prop else "game"
        bk_key = (mk_key, mq_bucket)
        if bk_key in seen_matchups:
            continue
        seen_matchups.add(bk_key)

        candidates.append({
            "win_num": win_num,
            "t_min": t_min,
            "time_est": time_est,
            "league": league,
            "matchup": matchup,
            "mkt_bucket": mq_bucket,
            "pick": pick_str,
            "conf_pct": conf_pct,
            "tier": tier_txt,
            "reasons": reasons_str,
            "game_line": game_line,
            "is_marquee": True,
            "is_alt_line": mq_is_alt,
            "tentpole_badge": mq_badge,
        })

    # Pass 2: Parse standard [LEAGUE QUANT], [LEAGUE TOTAL QUANT], [SHARP QUANT], [SHARP PROP QUANT], and [QUANT PROP VERIFIED] lines
    # using calibrated market floors (74%+ proven-pillar Spread/Total, 78%+ ML, 80%+ Sharp Prop, 86%+ ESPN Prop).
    # Allow up to 2 independent market buckets per game: 1 Game Market (best of Side/Total/1H) + 1 uncorrelated Player Prop.
    per_game_best = {}
    for bk_k in seen_matchups:
        per_game_best[bk_k] = 999  # Marquee Pass 1 takes priority within its bucket

    for ln in (intel_text or "").splitlines():
        if "[CONFIDENCE METER:" not in ln:
            continue
        if "DO NOT CHASE LATE" in ln:
            continue
        is_total_q = "TOTAL QUANT]" in ln
        is_side_q = ("QUANT]" in ln and not is_total_q)
        is_prop_q = ("[QUANT PROP VERIFIED]" in ln and "PROP STEAM]" in ln)
        if not (is_side_q or is_total_q or is_prop_q):
            continue

        if is_prop_q:
            m_ph = re.match(
                r"^\s*-\s*\[([A-Z0-9]+)\s+PROP\s+STEAM\]\s*\[WINDOW\s*(\d+):[^\]]*\]\s*\(([^)]+)\)\s*(.+?)\s*\(([^)]+)\)\s+(.+?)\s*\[QUANT PROP VERIFIED\]",
                ln.strip(),
            )
            if not m_ph:
                continue
            league = m_ph.group(1).strip().upper()
            if league in ("CBB", "NCAAB"):
                league = "NCAAM"
            if allowed_leagues and league not in allowed_leagues:
                continue
            win_num = int(m_ph.group(2))
            time_est = m_ph.group(3).strip()
            p_name = m_ph.group(4).strip()
            matchup = m_ph.group(5).strip()
            prop_tail = m_ph.group(6).strip()
            rest_body = ln.strip()
            m_cm = re.search(
                r"\[CONFIDENCE METER:\s*(\d{2,3})%\s*\|[^|]+\|\s*([^->\]]+?)(?:\s*->\s*Top Play:\s*([^\]]+))?\]",
                rest_body,
            )
            if not m_cm:
                continue
            conf_pct = min(99, int(m_cm.group(1)))
            tier_txt = m_cm.group(2).strip()
            top_play_full = (m_cm.group(3) or "").strip()
            pick_str = f"{p_name} {prop_tail}"
            reasons_str = ""
            if top_play_full:
                m_pr = re.match(r"^(.+?\([+-]\d{3,4}\))\s*\((.+)\)$", top_play_full)
                if m_pr:
                    pick_str = m_pr.group(1).strip()
                    reasons_str = m_pr.group(2).strip()
            prop_min_conf = quant_signals.get_min_conf_floor(
                pick_str,
                reasons_txt=f"{reasons_str} {rest_body}",
                is_prop=True,
                is_sharp_prop=False,
                sport=league,
            )
            if conf_pct < prop_min_conf:
                continue
            m_odds = re.search(r"\(([+-]\d{3,4})\)", pick_str)
            if m_odds:
                o_int = int(m_odds.group(1))
                if o_int < -155 or o_int > 130:
                    continue
            t_min = _time_to_min(time_est)
            if t_min < now_min - 5:
                continue
            mk_key = f"{league}:{' '.join(matchup.lower().split())}"
            bk_key = (mk_key, "prop")
            if per_game_best.get(bk_key, -1) >= conf_pct:
                continue
            per_game_best[bk_key] = conf_pct
            candidates = [
                c for c in candidates
                if (f"{c['league']}:{' '.join(c['matchup'].lower().split())}", c.get("mkt_bucket", "game")) != bk_key
            ]
            candidates.append({
                "win_num": win_num,
                "t_min": t_min,
                "time_est": time_est,
                "league": league,
                "matchup": matchup,
                "mkt_bucket": "prop",
                "pick": pick_str,
                "conf_pct": conf_pct,
                "tier": tier_txt,
                "reasons": reasons_str or "Quant Prop Verified (L10 + Usage)",
                "game_line": f"Quant Player Prop | {matchup}",
                "is_marquee": False,
            })
            continue

        is_sharp_prop_q = "SHARP PROP QUANT]" in ln
        is_sharp_q = ("SHARP QUANT]" in ln or is_sharp_prop_q)
        m_hdr = re.match(
            r"^\s*-\s*\[([A-Z0-9]+)(?:\s+(?:TOTAL|SHARP|SHARP\s+PROP))?\s+QUANT\]\s*\[WINDOW\s*(\d+):[^\]]*\]\s*\(([^)]+)\)\s*(.+?)\s*->\s*(.+)$",
            ln.strip(),
        )
        if not m_hdr:
            continue
        league = m_hdr.group(1).strip().upper()
        if league in ("CBB", "NCAAB"):
            league = "NCAAM"
        if allowed_leagues and league not in allowed_leagues:
            continue
        win_num = int(m_hdr.group(2))
        time_est = m_hdr.group(3).strip()
        matchup_and_rec = m_hdr.group(4).strip()
        rest_body = m_hdr.group(5).strip()

        m_cm = re.search(
            r"\[CONFIDENCE METER:\s*(\d{2,3})%\s*\|[^|]+\|\s*([^->]+?)\s*->\s*Top Play:\s*([^\]]+)\]",
            rest_body,
        )
        if not m_cm:
            continue
        conf_pct = min(99, int(m_cm.group(1)))
        tier_txt = m_cm.group(2).strip()
        top_play_full = m_cm.group(3).strip()

        # Split Top Play into pick + reasons: "ARS ML (-135) (Base 50%, ...)"
        pick_str = top_play_full
        reasons_str = ""
        m_pr = re.match(r"^(.+?\([+-]\d{3,4}\))\s*\((.+)\)$", top_play_full)
        if m_pr:
            pick_str = m_pr.group(1).strip()
            reasons_str = m_pr.group(2).strip()
        else:
            m_pr2 = re.match(r"^([^(]+?)\s*\((.+)\)$", top_play_full)
            if m_pr2:
                pick_str = m_pr2.group(1).strip()
                reasons_str = m_pr2.group(2).strip()

        req_conf = quant_signals.get_min_conf_floor(
            pick_str,
            reasons_txt=f"{reasons_str} {rest_body}",
            is_prop=is_sharp_prop_q,
            is_sharp_prop=is_sharp_prop_q,
            sport=league,
        )
        if conf_pct < req_conf:
            continue

        # Enforce -155 to +130 odds sweet spot & -6.5 spread cap (-7.5 CFB)
        m_odds = re.search(r"\(([+-]\d{3,4})\)", pick_str)
        if m_odds:
            o_int = int(m_odds.group(1))
            if o_int < -155 or o_int > 130:
                continue
        if not is_total_q and not is_sharp_prop_q:
            m_sp = re.search(r"\s(-\d+(?:\.\d+)?)\b", pick_str)
            if m_sp:
                sp_val = float(m_sp.group(1))
                max_lay = -7.5 if league == "CFB" else -6.5
                if sp_val < max_lay:
                    continue

        # Clean matchup & expand abbr in pick_str (e.g. "ARS ML" -> "Arsenal ML")
        rec_m = re.search(r"\(([^()]*@[^()]*)\)\s*$", matchup_and_rec)
        matchup = matchup_and_rec[: rec_m.start()].strip() if rec_m else matchup_and_rec
        rec_raw = rec_m.group(1).strip() if rec_m else ""
        mk_key = f"{league}:{' '.join(matchup.lower().split())}"
        mkt_bucket = "prop" if is_sharp_prop_q else "game"
        bk_key = (mk_key, mkt_bucket)
        eff_rank = conf_pct + (0.5 if is_sharp_q else 0.0)
        if per_game_best.get(bk_key, -1) >= eff_rank:
            continue

        if "@" in matchup and not is_total_q and not is_sharp_prop_q:
            a_full, h_full = [x.strip() for x in matchup.split("@", 1)]
            if "@" in rec_raw:
                a_rec_part, h_rec_part = [x.strip() for x in rec_raw.split("@", 1)]
                a_ab = a_rec_part.split()[0] if a_rec_part else ""
                h_ab = h_rec_part.split()[0] if h_rec_part else ""
                if a_ab and re.match(rf"^{re.escape(a_ab)}\b", pick_str):
                    pick_str = re.sub(rf"^{re.escape(a_ab)}\b", a_full, pick_str, count=1)
                elif h_ab and re.match(rf"^{re.escape(h_ab)}\b", pick_str):
                    pick_str = re.sub(rf"^{re.escape(h_ab)}\b", h_full, pick_str, count=1)

        t_min = _time_to_min(time_est)
        if t_min < now_min - 5:
            continue

        per_game_best[bk_key] = eff_rank
        candidates = [
            c for c in candidates
            if (f"{c['league']}:{' '.join(c['matchup'].lower().split())}", c.get("mkt_bucket", "game")) != bk_key
        ]
        odds_part = rest_body.split("->")[0].strip()
        game_line = f"{matchup_and_rec} | {odds_part}"
        candidates.append({
            "win_num": win_num,
            "t_min": t_min,
            "time_est": time_est,
            "league": league,
            "matchup": matchup,
            "mkt_bucket": mkt_bucket,
            "pick": pick_str,
            "conf_pct": conf_pct,
            "tier": tier_txt,
            "reasons": reasons_str,
            "game_line": game_line,
            "is_marquee": "[MARQUEE:" in rest_body,
        })

    # Keep ALL qualifying Tier 1/2 (>= 78%) plays — no artificial per-window count cap.
    # Allocation below prioritizes highest Half-Kelly edge & marquee plays within the concurrent exposure cap.
    selected = sorted(candidates, key=lambda x: (-x["conf_pct"], 0 if x.get("is_marquee") else 1, x["t_min"]))

    # Smart Wager Engine: Calibrated Fractional Kelly + 1U=5% BR + 35% single / 80% concurrent overlap cap + Drawdown & $1,000 Goal-Lock Brakes
    def _sport_dur_min(sp_lbl):
        u = str(sp_lbl or "").upper()
        if u in ("EPL", "UCL", "UEL", "LALIGA", "SERIEA", "BUNDESLIGA", "LIGUE1", "SOCCER"):
            return 120
        if u == "NCAAM":
            return 130
        if u == "NBA":
            return 150
        if u == "NHL":
            return 160
        if u == "MLB":
            return 175
        if u == "NFL":
            return 200
        if u in ("CFB", "NCAAF"):
            return 215
        return 165

    def _peak_overlap_risk(intervals, s_m, e_m):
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

    peak_br = float(ledger_meta.get("peak") or max(100.0, settled_br))
    is_dd = bool(ledger_meta.get("is_drawdown")) or (settled_br < 75.0) or (peak_br > 0 and ((peak_br - settled_br) / peak_br) > 0.20)
    max_conc_pct = 0.35 if is_dd else 0.50
    unit_val = max(0.01, settled_br * 0.05)
    max_conc_amt = settled_br * max_conc_pct
    min_st, _ = _get_min_stake_and_step(settled_br)

    # Pre-load any active pending tickets into overlap intervals if times are present
    allocated_intervals = []
    for pln in pending_lines:
        pm_st = re.search(r"\(\$(\d+(?:\.\d{1,2})?)\)", pln)
        pm_tm = re.search(r"(\d{1,2}:\d{2}\s*[AP]M)", pln, flags=re.I)
        st_v = float(pm_st.group(1)) if pm_st else 0.0
        if st_v > 0:
            ps_m = _time_to_min(pm_tm.group(1)) if pm_tm else now_min
            allocated_intervals.append({"start": ps_m, "end": ps_m + 150, "stake": st_v})

    for item in selected:
        m_o = re.search(r"\(([+-]\d{3,4})\)", item["pick"])
        odds_i = int(m_o.group(1)) if m_o else -110
        kp = _calc_half_kelly_target(
            item["pick"], item["league"], item["conf_pct"], odds_i, settled_br, is_dd,
            is_alt_line=bool(item.get("is_alt_line")),
        )
        item["odds_i"] = odds_i
        item["kelly_f"] = kp["adj_kelly"]
        item["max_single_amt"] = kp["max_single_amt"]
        item["raw_st"] = kp["raw_st"]
        item["e_min"] = item["t_min"] + _sport_dur_min(item["league"])

    # Allocate in priority order (highest Half-Kelly edge first) so stronger plays reserve concurrent room first.
    # Keep all qualifying Tier 1/2 plays whose standalone Kelly stake clears the dynamic min_st floor (up to 12 max).
    for item in sorted(selected, key=lambda x: (-x["kelly_f"], x["t_min"])):
        pk = _peak_overlap_risk(allocated_intervals, item["t_min"], item["e_min"])
        room = max(0.0, max_conc_amt - pk)
        standalone_st = min(item["raw_st"], item["max_single_amt"])
        st = _round_kelly_stake(min(standalone_st, room), settled_br)
        item["allocated_stake"] = st
        if st >= min_st:
            allocated_intervals.append({"start": item["t_min"], "end": item["e_min"], "stake": st})
            item["stake"] = st
            item["units"] = round(st / unit_val, 1)
        elif standalone_st >= min_st:
            disp_st = _round_kelly_stake(standalone_st, settled_br)
            item["stake"] = disp_st
            item["units"] = round(disp_st / unit_val, 1)
        else:
            item["stake"] = 0.0
            item["units"] = 0.0

    selected = [x for x in selected if x.get("stake", 0.0) >= min_st]
    if len(selected) > 12:
        selected.sort(key=lambda x: (0 if x.get("allocated_stake", 0.0) >= min_st else 1, -x["conf_pct"], -x["kelly_f"], x["t_min"]))
        selected = selected[:12]
    selected.sort(key=lambda x: (x["t_min"], -x["conf_pct"]))

    pend_block = "\n".join(ln.replace("- ", "• ", 1) for ln in pending_lines) if pending_lines else "• *None*"
    out = [
        f"🎯 *{today_str} {slate_header_tag}*",
        f"Bankroll: ${settled_br:.2f} | Pending: ${pending_tot:.2f} | Available: ${avail_br:.2f}",
        "",
        f"*Pending (${pending_tot:.2f}):*",
        pend_block,
        "",
        "*Today's Curated Plays:*",
    ]
    if not selected:
        out.append("")
        out.append(f"• Holding — no plays cleared the calibrated confidence & ${min_st:.2f} Half-Kelly edge floor.")
    else:
        for idx, p in enumerate(selected, start=1):
            icon = "🔥" if p["conf_pct"] >= 88 else ("💎" if p["conf_pct"] >= 78 else "✅")
            mq_tag = f" [{p['tentpole_badge']}]" if p.get("tentpole_badge") else (" [MARQUEE]" if p.get("is_marquee") else "")
            alt_tag = " [ALT LINE]" if p.get("is_alt_line") else ""
            out.append("")
            out.append(
                f"{idx}. {p['time_est']} • {p['matchup']} ({p['league']}){mq_tag}{alt_tag} — {p['pick']} — ${p['stake']:.2f} ({p['units']:.1f}U) — {p['conf_pct']}% {icon}"
            )
            out.append(f"   - Game & Line: {p['game_line']}")
            out.append(f"   - Confidence Math: {p['reasons'] or 'Deterministic 6-Pillar Score'} = {p['conf_pct']}% ({p['tier']})")
    return "\n".join(out)


def run_active_ticket_audit(today_str, summary_block, intel_text, ledger_meta):
    """
    Primetime Pre-Tipoff Risk & Injury Audit Mode:
    Triggered automatically when the 50% exposure cap is already deployed.
    Scrubs fresh 5:00 PM ESPN injuries, breaking news, NHL goalies, and afternoon sharp line movement
    specifically for the user's locked-in pending tickets to flag HOLD / WATCH / CASH OUT + 1 Pivot Play.
    """
    client = genai.Client(
        api_key=GEMINI_API_KEY,
        http_options=types.HttpOptions(api_version="v1beta", timeout=30_000),
    )
    prompt = f"""
You are the Argon Pre-Tipoff Risk & Lineup Auditor.
The user has ALREADY locked in their bets for today ({today_str}) and deployed their 50% exposure cap.
Do NOT recommend adding 4 extra bets on top of their existing slate!

Instead, scrub the freshly scraped 5:00 PM Slate Intel (ESPN injury reports, breaking news, NHL starting goalies, and current line/prop movement) specifically for EACH of the user's Active Pending Tickets below.

### 1. USER'S ACTIVE PENDING TICKETS
{summary_block}

### 2. FRESH 5:00 PM SLATE INTEL (ODDS MOVEMENT + PROPS + ESPN NEWS & INJURIES)
{intel_text[:65000]}

### AUDIT RULES FOR EACH PENDING TICKET (WITH CASHOUT PRICING & LINE-MOVEMENT MATH):
- Remember how sportsbook cashouts work:
  * If the line moved **AGAINST** our ticket (negative CLV, e.g. `+130 -> +150`), Hard Rock Bet drops the cashout offer **below our original stake** (charging both the line move AND an extra ~8%–12% cashout vig haircut). NEVER recommend cashing out solely for a minor adverse line move!
  * If the line moved **IN OUR FAVOR** (positive CLV, e.g. `+120 -> -132`), Hard Rock may offer a small profit cashout, but it still taxes our true EV — **HOLD** to capture the full edge!
  * ONLY recommend 🔴 **CASH OUT ALERT** when:
    1. A major late **injury scratch / starting goalie change** craters the ticket's true win probability by more than the cashout penalty (damage-control exit), OR
    2. The line has **not moved against us** (so Hard Rock still offers a **100% full-stake refund** with $0 penalty) AND a clearly superior A+ play opened up.
- Assign one of three exact statuses to EVERY pending ticket:
  * 🟢 **HOLD** — No negative injury news, lineup confirmed/healthy, or line moved in our favor (positive CLV).
  * 🟡 **WATCH** — Key player/teammate is Questionable/Day-To-Day, or minor adverse line move (note that cashout will be discounted below stake, so hold unless injury news worsens).
  * 🔴 **CASH OUT ALERT** — Player ruled OUT/Doubtful, goalie scratched, or major injury damage-control exit needed (or $0-penalty full-refund swap).
- If ANY ticket is marked 🔴 **CASH OUT ALERT**, include a single **1-Play Backup Pivot** at the bottom. Otherwise, confirm **"All Clear — Let Your Active Slate Ride."**

### STRICT TELEGRAM FORMATTING (COMPACT & SCANNABLE):
🛡️ *{today_str} Primetime Pre-Tipoff Audit*
Bankroll: ${ledger_meta['settled']:.2f} | Pending: ${ledger_meta['pending_total']:.2f} | Available: ${ledger_meta['available']:.2f}

*Active Ticket Check:*
• 🟢/🟡/🔴 *BET-XXX* — [Short Pick] ([Odds])
  - Status: [1 crisp line: latest injury status, goalie update, or current line vs our locked odds]

*Action Plan:*
• [Either "All Clear — Hold all active tickets." OR "If Hard Rock offers full refund on BET-XXX, pivot to: [1 single best replacement play + edge]"]
"""
    for model_id in _get_gemini_flash_models(client, max_models=3):
        try:
            resp = client.models.generate_content(model=model_id, contents=prompt)
            if resp and resp.text:
                return resp.text.strip()
        except Exception as exc:
            print(f"Audit model {model_id} skipped: {exc}")

    p_formatted = [line.replace("- ", "• ") for line in ledger_meta["pending_lines"]]
    return (
        f"🛡️ *{today_str} Primetime Pre-Tipoff Audit*\n"
        f"Bankroll: ${ledger_meta['settled']:.2f} | Pending: ${ledger_meta['pending_total']:.2f} | Available: ${ledger_meta['available']:.2f}\n\n"
        + "\n".join(p_formatted)
        + "\n\n• 50% exposure cap already deployed — hold active tickets."
    )


def append_to_curator_feed(gc, today_str, curated_message):
    sh = open_tracker_workbook(gc)
    feed_ws = sh.worksheet("Curator Feed")
    est_now = datetime.datetime.now(datetime.timezone(datetime.timedelta(hours=-5)))
    ts_label = est_now.strftime("%Y-%m-%d %H:%M EST")
    status_tag = "SENT_PRIMETIME_AUDIT" if est_now.hour >= 16 else "SENT_MORNING"
    feed_ws.append_row([
        today_str,
        ts_label,
        "Argon Daily Curation Summary",
        "Daily Brief",
        "-",
        "-",
        "-",
        "-",
        "-",
        "-",
        status_tag,
        curated_message[:25000],
    ])


SHADOW_WATCHLIST_TAB = "Shadow Watchlist"
SHADOW_WATCHLIST_HEADERS = [
    "Date",
    "Sport",
    "Market",
    "Selection",
    "Odds",
    "Confidence %",
    "Pillars",
    "Matchup",
    "Source",
    "Logged At",
]


def _classify_watchlist_market(pick_str, is_prop=False, is_total=False):
    if is_prop:
        return "Player Prop"
    if is_total:
        return "Game Total"
    s = str(pick_str or "").lower()
    if re.search(r"\b(?:ml|moneyline|to\s+win)\b", s):
        return "Moneyline"
    if re.search(r"\b(?:over|under)\s+\d", s):
        return "Game Total"
    if re.search(r"(?:^|\s)[+-]\d+(?:\.\d+)?(?:\s|$)", re.sub(r"\([^)]*\)", "", s)):
        return "Spread"
    return "Other"


def extract_shadow_watchlist_candidates(intel_text, today_str, est_now=None, curated_message="", max_items=75):
    """
    Extracts shadow-only learning candidates (Near-Miss 60-77%, Cap-Overflow/High-Bar 78%+, and Chased/Filtered Controls)
    from today's scraped Intel Doc so settler.py can grade 3-5x more labeled outcomes + CLV without risking cash
    or cluttering Telegram / live slates. Uses stratified (sport, market) diversity selection so high-volume
    NBA/NCAAM slates never starve NHL, Soccer, NFL/CFB, or under-sampled pillars.
    """
    curated_low = str(curated_message or "").lower()
    candidates = []
    seen = set()

    def _norm_pick_key(sport, sel):
        core = re.sub(r"\([^)]*\)", "", str(sel or "")).lower()
        core = re.sub(r"[^a-z0-9.+ -]", " ", core)
        core = " ".join(core.split())
        return f"{sport}|{core}"

    def _add_candidate(sport, market, pick_str, odds_str, conf_pct, reasons_str, matchup, is_chased=False):
        if conf_pct < 60 or conf_pct > 99:
            return
        sel_clean = re.sub(r"\s*\([+-]\d{3,4}\)\s*$", "", str(pick_str or "")).strip()
        if not sel_clean or "EXCEEDS" in sel_clean.upper() or "NO PLAYABLE" in sel_clean.upper():
            return
        # Skip plays already on today's live curated slip (already shadow-graded via Curator Feed)
        if sel_clean.lower() in curated_low:
            return
        key = _norm_pick_key(sport, sel_clean)
        if key in seen:
            return
        seen.add(key)

        if is_chased or "Chased" in reasons_str or "ALREADY STEAMED" in reasons_str or "Soccer -1.5" in reasons_str:
            source = "Control (Filtered)"
        elif conf_pct >= 78:
            source = "Cap-Overflow (78%+)"
        else:
            source = "Near-Miss (60-77%)"

        # Prioritize under-sampled quantitative & sharp Pinnacle +EV pillars so self-calibration converges rapidly
        rarity_bonus = 0
        for rare_tag in ("Sharp No-Vig", "HRB Stale Line", "Season Net-Diff", "MoneyPuck", "0d-Rest B2B", "3-in-4 Fatigue", "Torvik", "Goalie", "Home/Road Split", "Road Warrior", "Early Prop Steam", "L5 Total Pace", "Sharp Total Steam"):
            if rare_tag in reasons_str:
                rarity_bonus += 6

        candidates.append({
            "priority": conf_pct + rarity_bonus + (10 if source == "Near-Miss (60-77%)" else (14 if source == "Cap-Overflow (78%+)" else 0)),
            "date": today_str,
            "sport": sport,
            "market": market,
            "selection": sel_clean,
            "odds": odds_str,
            "confidence_pct": conf_pct,
            "pillars": reasons_str[:300],
            "matchup": matchup,
            "source": source,
        })

    for ln in (intel_text or "").splitlines():
        if "[CONFIDENCE METER:" not in ln:
            continue
        is_chased = ("DO NOT CHASE LATE" in ln) or ("Chased Prop Steam" in ln)
        is_total_q = "TOTAL QUANT]" in ln
        is_prop_q = "PROP STEAM]" in ln
        is_side_q = ("QUANT]" in ln and not is_total_q)
        if not (is_side_q or is_total_q or is_prop_q):
            continue

        if is_prop_q:
            m_ph = re.match(
                r"^\s*-\s*\[([A-Z0-9]+)\s+PROP\s+STEAM\]\s*\[WINDOW\s*\d+:[^\]]*\]\s*\([^)]+\)\s*(.+?)\s*\(([^)]+)\)\s+(.+?)\s*(?:\[QUANT PROP VERIFIED\]|\[Open|\[CONFIDENCE)",
                ln.strip(),
            )
            if not m_ph:
                continue
            league = m_ph.group(1).strip().upper()
            if league in ("CBB", "NCAAB"):
                league = "NCAAM"
            p_name = m_ph.group(2).strip()
            matchup = m_ph.group(3).strip()
            m_cm = re.search(
                r"\[CONFIDENCE METER:\s*(\d{2,3})%\s*\|[^|]+\|[^->\]]+(?:\s*->\s*Top Play:\s*([^\]]+))?\]",
                ln.strip(),
            )
            if not m_cm:
                continue
            conf_pct = min(99, int(m_cm.group(1)))
            top_play_full = (m_cm.group(2) or "").strip()
            if not top_play_full:
                continue
            pick_str = top_play_full
            reasons_str = ""
            m_pr = re.match(r"^(.+?\([+-]\d{3,4}\))\s*\((.+)\)$", top_play_full)
            if m_pr:
                pick_str = m_pr.group(1).strip()
                reasons_str = m_pr.group(2).strip()
            m_odds = re.search(r"\(([+-]\d{3,4})\)", pick_str)
            if not m_odds:
                continue
            o_int = int(m_odds.group(1))
            if o_int < -155 or o_int > 130:
                continue
            _add_candidate(league, "Player Prop", pick_str, m_odds.group(1), conf_pct, reasons_str, matchup, is_chased=is_chased)
            continue

        is_sharp_prop_q = "SHARP PROP QUANT]" in ln
        m_hdr = re.match(
            r"^\s*-\s*\[([A-Z0-9]+)(?:\s+(?:TOTAL|SHARP|SHARP\s+PROP))?\s+QUANT\]\s*\[WINDOW\s*\d+:[^\]]*\]\s*\([^)]+\)\s*(.+?)\s*->\s*(.+)$",
            ln.strip(),
        )
        if not m_hdr:
            continue
        league = m_hdr.group(1).strip().upper()
        if league in ("CBB", "NCAAB"):
            league = "NCAAM"
        matchup_and_rec = m_hdr.group(2).strip()
        rest_body = m_hdr.group(3).strip()
        m_cm = re.search(
            r"\[CONFIDENCE METER:\s*(\d{2,3})%\s*\|[^|]+\|[^->]+->\s*Top Play:\s*([^\]]+)\]",
            rest_body,
        )
        if not m_cm:
            continue
        conf_pct = min(99, int(m_cm.group(1)))
        top_play_full = m_cm.group(2).strip()
        pick_str = top_play_full
        reasons_str = ""
        m_pr = re.match(r"^(.+?\([+-]\d{3,4}\))\s*\((.+)\)$", top_play_full)
        if m_pr:
            pick_str = m_pr.group(1).strip()
            reasons_str = m_pr.group(2).strip()
        m_odds = re.search(r"\(([+-]\d{3,4})\)", pick_str)
        if not m_odds:
            continue
        o_int = int(m_odds.group(1))
        if o_int < -155 or o_int > 130:
            continue

        rec_m = re.search(r"\(([^()]*@[^()]*)\)\s*$", matchup_and_rec)
        matchup = matchup_and_rec[: rec_m.start()].strip() if rec_m else matchup_and_rec
        rec_raw = rec_m.group(1).strip() if rec_m else ""
        if "@" in matchup and not is_total_q and not is_sharp_prop_q:
            a_full, h_full = [x.strip() for x in matchup.split("@", 1)]
            if "@" in rec_raw:
                a_rec_part, h_rec_part = [x.strip() for x in rec_raw.split("@", 1)]
                a_ab = a_rec_part.split()[0] if a_rec_part else ""
                h_ab = h_rec_part.split()[0] if h_rec_part else ""
                if a_ab and re.match(rf"^{re.escape(a_ab)}\b", pick_str):
                    pick_str = re.sub(rf"^{re.escape(a_ab)}\b", a_full, pick_str, count=1)
                elif h_ab and re.match(rf"^{re.escape(h_ab)}\b", pick_str):
                    pick_str = re.sub(rf"^{re.escape(h_ab)}\b", h_full, pick_str, count=1)

        mkt = _classify_watchlist_market(pick_str, is_prop=is_sharp_prop_q, is_total=is_total_q)
        _add_candidate(league, mkt, pick_str, m_odds.group(1), conf_pct, reasons_str, matchup, is_chased=is_chased)

    # Stratified round-robin selection across (sport, market) buckets so every active league & market builds shadow sample
    candidates.sort(key=lambda x: (-x["priority"], -x["confidence_pct"], x["sport"]))
    if len(candidates) <= max_items:
        return candidates

    buckets = {}
    for c in candidates:
        bk = (c["sport"], c["market"])
        buckets.setdefault(bk, []).append(c)

    selected = []
    bucket_keys = sorted(buckets.keys(), key=lambda k: (-buckets[k][0]["priority"], k))
    # Pass A: take up to 3 top candidates from every (sport, market) bucket in round-robin waves
    for wave in range(3):
        for bk in bucket_keys:
            if len(selected) >= max_items:
                break
            if wave < len(buckets[bk]):
                selected.append(buckets[bk][wave])
        if len(selected) >= max_items:
            break

    # Pass B: fill any remaining capacity with highest-priority leftover candidates
    if len(selected) < max_items:
        picked_ids = {id(c) for c in selected}
        for c in candidates:
            if id(c) not in picked_ids:
                selected.append(c)
                if len(selected) >= max_items:
                    break

    selected.sort(key=lambda x: (-x["priority"], -x["confidence_pct"], x["sport"]))
    return selected[:max_items]


def log_shadow_watchlist(gc, today_str, intel_text, est_now=None, curated_message=""):
    """Appends deduplicated daily Shadow Watchlist plays to the dedicated 'Shadow Watchlist' tab."""
    try:
        cands = extract_shadow_watchlist_candidates(intel_text, today_str, est_now=est_now, curated_message=curated_message)
        if not cands:
            return 0
        sh = open_tracker_workbook(gc)
        try:
            ws = sh.worksheet(SHADOW_WATCHLIST_TAB)
        except Exception:
            ws = sh.add_worksheet(title=SHADOW_WATCHLIST_TAB, rows=1000, cols=len(SHADOW_WATCHLIST_HEADERS))
            ws.append_row(SHADOW_WATCHLIST_HEADERS, value_input_option="USER_ENTERED")
        existing_rows = ws.get_all_values()
        existing_keys = set()
        for r in existing_rows[1:]:
            if len(r) >= 4 and str(r[0]).strip() == today_str:
                existing_keys.add(f"{str(r[1]).strip().upper()}|{' '.join(str(r[3]).lower().split())}|{str(r[2]).strip().lower()}")

        est_now = est_now or datetime.datetime.now(datetime.timezone(datetime.timedelta(hours=-5)))
        ts_label = est_now.strftime("%Y-%m-%d %I:%M %p EST")
        to_add = []
        for c in cands:
            k = f"{c['sport'].upper()}|{' '.join(c['selection'].lower().split())}|{c['market'].lower()}"
            if k in existing_keys:
                continue
            existing_keys.add(k)
            to_add.append([
                c["date"],
                c["sport"],
                c["market"],
                c["selection"],
                c["odds"],
                c["confidence_pct"],
                c["pillars"],
                c["matchup"],
                c["source"],
                ts_label,
            ])
        if to_add:
            ws.append_rows(to_add, value_input_option="USER_ENTERED")
            print(f"Shadow Watchlist: Logged {len(to_add)} near-miss / control shadow candidate(s) for {today_str}.", flush=True)
        return len(to_add)
    except Exception as exc:
        print(f"Shadow Watchlist warning (non-fatal): {exc}", flush=True)
        return 0


def _build_curated_inline_keyboard(message):
    rows = []
    play_idx = 0
    for ln in (message or "").splitlines():
        plain_ln = html.unescape(re.sub(r"<[^>]+>", "", ln))
        m = re.match(r"^\s*\d+\.\s*(.+)$", plain_ln)
        if not m:
            continue
        clean = m.group(1).replace("*", "").strip()
        # Keep play_idx aligned with Curator Feed parser, but don't add a Log button for PASS windows
        if "⛔" in clean or re.search(r"\bPASS\b", clean):
            play_idx += 1
            continue
        # Strip leading [Time — Sport] bracket or [MARQUEE] tag for a crisp iPhone button label
        short_label = re.sub(r"^\[[^\]]+\]\s*", "", clean).strip()
        short_label = re.sub(r"\s*\[MARQUEE\]\s*", " ", short_label, flags=re.I).strip()
        parts = [p.strip() for p in re.split(r"\s+[—–]\s+", short_label) if p.strip()]
        if len(parts) >= 2:
            short_label = parts[1]
            if len(parts) >= 3 and "$" in parts[2]:
                st_m = re.search(r"\$\d+(?:\.\d{1,2})?", parts[2])
                if st_m:
                    short_label = f"{short_label} ({st_m.group(0)})"
        if len(short_label) > 40:
            short_label = short_label[:37].rstrip() + "..."
        rows.append([{
            "text": f"✅ Log #{play_idx + 1}: {short_label}",
            "callback_data": f"log_curated:{play_idx}",
        }])
        play_idx += 1
        if len(rows) >= 10:
            break
    rows.append([
        {"text": "📊 Live Status", "callback_data": "status"},
        {"text": "📱 Open Dashboard", "url": "https://iannuzzi8100.github.io/betting-curator/"},
    ])
    return {"inline_keyboard": rows}


def format_telegram_slate(curated_message, ledger_meta=None, today_str=None):
    """
    Deterministically formats the Telegram alert in HTML mode to match the clean scannable card layout:
      🎯 <b>YYYY-MM-DD Confidence Meter Time-Slot Slate</b>
      Bankroll: $XX.XX | Pending: $XX.XX | Available: $XX.XX

      <b>Pending ($XX.XX):</b>
      • <b>None</b>

      <b>Today's Curated Plays:</b>

      1. 7:00 PM EST • Away @ Home (NBA) — Pick (-110) — $XX.XX (X.XU) — 87% 💎

      2. ...
    Also enforces exact Smart Wager Engine stakes ($XX.XX (X.XU)) and strict Tier 1 & Tier 2 (>=78%) filtering.
    """
    raw = (curated_message or "").strip()
    if not raw:
        return ""

    # Preserve Primetime Pre-Tipoff Audit alerts cleanly in HTML mode
    if raw.startswith("🛡️") or "Primetime Pre-Tipoff Audit" in raw:
        out_lines = []
        for ln in raw.splitlines():
            esc_ln = html.escape(ln)
            esc_ln = re.sub(r"\*([^*\n]+)\*", r"<b>\1</b>", esc_ln)
            out_lines.append(esc_ln)
        return "\n".join(out_lines)

    # Extract header title
    title_text = ""
    for ln in raw.splitlines():
        s = ln.strip()
        if s.startswith("🎯"):
            title_text = s.lstrip("🎯").replace("*", "").strip()
            break
    if not title_text:
        title_text = f"{today_str or ''} Confidence Meter Time-Slot Slate".strip()

    # Verified ledger numbers
    meta = ledger_meta or {}
    settled_br = float(meta.get("settled") or 0.0)
    pending_tot = float(meta.get("pending_total") or 0.0)
    avail_br = float(meta.get("available") or 0.0)
    pending_lines = list(meta.get("pending_lines") or [])
    if settled_br <= 0:
        bm = re.search(r"Bankroll:\s*\$(\d+(?:\.\d{1,2})?)", raw)
        pm = re.search(r"Pending:\s*\$(\d+(?:\.\d{1,2})?)", raw)
        am = re.search(r"Available:\s*\$(\d+(?:\.\d{1,2})?)", raw)
        if bm:
            settled_br = float(bm.group(1))
        if pm:
            pending_tot = float(pm.group(1))
        if am:
            avail_br = float(am.group(1))

    peak_br = float(meta.get("peak") or max(100.0, settled_br))
    is_dd = bool(meta.get("is_drawdown")) or (settled_br < 75.0) or (peak_br > 0 and ((peak_br - settled_br) / peak_br) > 0.20)
    max_conc_pct = 0.35 if is_dd else 0.50
    min_st, _ = _get_min_stake_and_step(settled_br)
    unit_val = max(0.01, settled_br * 0.05)

    def _time_to_min(txt):
        m = re.search(r"(\d{1,2}):(\d{2})\s*(AM|PM)", str(txt or ""), flags=re.I)
        if not m:
            return 24 * 60
        hr, mn, ap = int(m.group(1)), int(m.group(2)), m.group(3).upper()
        if ap == "PM" and hr != 12:
            hr += 12
        if ap == "AM" and hr == 12:
            hr = 0
        return hr * 60 + mn

    def _dur_min(sp, sel_txt=""):
        u = str(sp or "").upper()
        mins = 165
        if u in ("EPL", "UCL", "UEL", "LALIGA", "SERIEA", "BUNDESLIGA", "LIGUE1", "SOCCER"):
            mins = 120
        elif u in ("NCAAM", "CBB", "NCAAB"):
            mins = 135
        elif u in ("NBA", "NHL"):
            mins = 160
        elif u in ("NFL", "CFB", "NCAAF"):
            mins = 205
        elif u == "MLB":
            mins = 180
        if re.search(r"\b(?:1h|1st\s*half|first\s*half)\b", str(sel_txt or ""), flags=re.I):
            mins = max(60, int(mins * 0.55))
        return mins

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

    # Parse numbered plays (ignoring expandable drawer sub-bullets)
    parsed_plays = []
    for ln in raw.splitlines():
        s = ln.strip()
        if re.match(r"^[-•]\s*(Game & Line|Confidence Math|Confidence|Edge):", s, flags=re.I):
            continue
        m = re.match(r"^\d+\.\s*(.+)$", s)
        if not m:
            continue
        body = m.group(1).replace("*", "").strip()
        is_pass = ("⛔" in body) or bool(re.search(r"\bPASS\b", body))
        if is_pass:
            continue

        wait_lineup = bool(re.search(r"\[WAIT FOR LINEUP\]", body, flags=re.I))
        is_marquee = bool(re.search(r"\[MARQUEE\]", body, flags=re.I))
        body_no_flag = re.sub(r"\s*\[WAIT FOR LINEUP\]", "", body, flags=re.I)
        body_no_flag = re.sub(r"\s*\[MARQUEE\]", "", body_no_flag, flags=re.I).strip()

        # Split on em-dash / en-dash separators
        segs = [p.strip() for p in re.split(r"\s+[—–]\s+", body_no_flag) if p.strip()]
        header_seg = segs[0] if len(segs) >= 1 else body_no_flag
        # Unwrap leading [7:00 PM EST] bracket if present
        header_seg = re.sub(r"^\[(\d{1,2}:\d{2}\s*[AP]M(?:\s*EST)?)\]", r"\1", header_seg, flags=re.I).strip()
        pick_seg = segs[1] if len(segs) >= 2 else ""

        # Extract confidence % & icon from trailing segment (or anywhere after pick)
        conf_pct = None
        conf_icon = ""
        for sg in reversed(segs[1:]):
            sg_unbr = sg.strip("[] ")
            cm = re.search(r"\b(\d{2,3})%\s*(🔥|💎|✅)?", sg_unbr)
            if cm and not re.search(r"(BR|BANKROLL|RESULTING)", sg_unbr, flags=re.I):
                conf_pct = int(cm.group(1))
                conf_icon = cm.group(2) or ("🔥" if conf_pct >= 88 else ("💎" if conf_pct >= 78 else "✅"))
                break

        # Calibrated floor gate (upstream filters enforce 74% proven-pillar Spread/Total, 78% ML, 80%/86% Prop)
        if conf_pct is not None and conf_pct < 74:
            continue

        # Extract league, odds, and start time for exact Smart Wager Engine sizing
        sp_m = re.search(r"\((NCAAM|CBB|NCAAB|NBA|NHL|NFL|CFB|NCAAF|EPL|UCL|UEL|LALIGA|SERIEA|BUNDESLIGA|LIGUE1|MLB|SOCCER)\)", header_seg, flags=re.I)
        sport = sp_m.group(1).upper() if sp_m else ""
        if sport in ("CBB", "NCAAB"):
            sport = "NCAAM"
            header_seg = re.sub(r"\((CBB|NCAAB)\)", "(NCAAM)", header_seg, flags=re.I)

        od_m = re.search(r"\(([+-]\d{3,4})\)", pick_seg) or re.search(r"([+-]\d{3,4})", pick_seg)
        odds_i = int(od_m.group(1)) if od_m else -110
        t_min = _time_to_min(header_seg)

        parsed_plays.append({
            "is_pass": False,
            "is_marquee": is_marquee,
            "header_seg": header_seg,
            "pick_seg": pick_seg,
            "conf_pct": conf_pct,
            "conf_icon": conf_icon,
            "sport": sport,
            "odds_i": odds_i,
            "t_min": t_min,
            "e_min": t_min + _dur_min(sport, pick_seg),
            "wait_lineup": wait_lineup,
            "is_alt_line": bool(re.search(r"\[ALT LINE\]", body, flags=re.I)),
            "orig_segs": segs,
            "body_clean": body_no_flag,
        })

    # Recompute exact Kelly + overlap-safe dollar & unit stakes when bankroll > 0
    if settled_br > 0:
        allocated = []
        for pln in pending_lines:
            pm_st = re.search(r"\(\$(\d+(?:\.\d{1,2})?)\)", pln)
            pm_tm = re.search(r"(\d{1,2}:\d{2}\s*[AP]M)", pln, flags=re.I)
            st_v = float(pm_st.group(1)) if pm_st else 0.0
            if st_v > 0:
                ps_m = _time_to_min(pm_tm.group(1)) if pm_tm else 0
                allocated.append({"start": ps_m, "end": ps_m + 150, "stake": st_v})

        active_plays = [p for p in parsed_plays if not p["is_pass"] and p.get("pick_seg")]
        max_conc_amt = settled_br * max_conc_pct
        for p in active_plays:
            kp = _calc_half_kelly_target(
                p["pick_seg"], p["sport"], p["conf_pct"], p["odds_i"], settled_br, is_dd,
                is_alt_line=bool(p.get("is_alt_line")),
            )
            p["kelly_f"] = kp["adj_kelly"]
            p["max_single_amt"] = kp["max_single_amt"]
            p["raw_st"] = kp["raw_st"]

        for p in sorted(active_plays, key=lambda x: (-x["kelly_f"], x["t_min"])):
            pk = _peak_overlap(allocated, p["t_min"], p["e_min"])
            room = max(0.0, max_conc_amt - pk)
            st = _round_kelly_stake(min(p["raw_st"], p["max_single_amt"], room), settled_br)
            p["stake"] = st
            p["units"] = round(st / unit_val, 1) if st > 0 else 0.0
            p["capped_by_overlap"] = (st == 0.0 and p["raw_st"] >= min_st)
            if st > 0:
                allocated.append({"start": p["t_min"], "end": p["e_min"], "stake": st})

        # Drop any low-edge plays (< min_st, not overlap-capped)
        parsed_plays = [
            p for p in parsed_plays
            if not p.get("pick_seg") or p.get("stake", 0.0) >= min_st or p.get("capped_by_overlap")
        ]

    # Assemble exact clean HTML message matching screenshot
    out = [
        f"🎯 <b>{html.escape(title_text)}</b>",
        f"Bankroll: ${settled_br:.2f} | Pending: ${pending_tot:.2f} | Available: ${avail_br:.2f}",
        "",
        f"<b>Pending (${pending_tot:.2f}):</b>",
    ]
    if pending_lines:
        for pln in pending_lines:
            clean_p = pln.lstrip("-• ").replace("*", "").strip()
            out.append(f"• {html.escape(clean_p)}")
    else:
        out.append("• <b>None</b>")

    out.append("")
    out.append("<b>Today's Curated Plays:</b>")

    if not parsed_plays:
        out.append("")
        out.append(f"• Holding — no plays cleared the Tier 1/2 (78%+ confidence) &amp; ${min_st:.2f} Half-Kelly edge floor.")
    else:
        for idx, p in enumerate(parsed_plays, start=1):
            out.append("")
            if p.get("pick_seg"):
                if p.get("stake", 0.0) >= min_st:
                    wager_str = f"${p['stake']:.2f} ({p['units']:.1f}U)"
                elif settled_br > 0:
                    wager_str = f"Cap Full ({int(max_conc_pct * 100)}%)"
                else:
                    wager_str = p["orig_segs"][2].strip("[] ") if len(p["orig_segs"]) >= 3 else ""
                hdr_out = f"{p['header_seg']} ⭐ MARQUEE" if p.get("is_marquee") else p["header_seg"]
                pieces = [hdr_out, p["pick_seg"]]
                if wager_str:
                    pieces.append(wager_str)
                if p["conf_pct"] is not None:
                    pieces.append(f"{p['conf_pct']}% {p['conf_icon']}".strip())
                line_txt = " — ".join(pieces)
                if p["wait_lineup"]:
                    line_txt += " [WAIT FOR LINEUP]"
                out.append(f"{idx}. {html.escape(line_txt)}")
            else:
                out.append(f"{idx}. {html.escape(p['body_clean'])}")

    return "\n".join(out)


def send_telegram_alert(message, raw_message=None):
    if not TELEGRAM_BOT_TOKEN or not TELEGRAM_CHAT_ID:
        print("Telegram credentials missing. Alert text:\n", message)
        return
    url = f"https://api.telegram.org/bot{TELEGRAM_BOT_TOKEN}/sendMessage"
    html_text = (message or "")[:4000]
    plain_text = html.unescape(re.sub(r"<[^>]+>", "", html_text)).replace("*", "")
    keyboard = _build_curated_inline_keyboard(raw_message or html_text)
    attempts = [
        {
            "chat_id": TELEGRAM_CHAT_ID,
            "text": html_text,
            "parse_mode": "HTML",
            "disable_web_page_preview": True,
            "reply_markup": keyboard,
        },
        {
            "chat_id": TELEGRAM_CHAT_ID,
            "text": plain_text,
            "disable_web_page_preview": True,
            "reply_markup": keyboard,
        },
        {
            "chat_id": TELEGRAM_CHAT_ID,
            "text": plain_text,
            "disable_web_page_preview": True,
        },
    ]
    for idx, payload in enumerate(attempts, start=1):
        try:
            resp = requests.post(url, json=payload, timeout=15)
            if resp.status_code == 200:
                print(f"Telegram bet slip delivered successfully (attempt {idx}).")
                return
            print(f"Telegram attempt {idx} failed ({resp.status_code}): {resp.text[:300]}")
        except Exception as exc:
            print(f"Telegram attempt {idx} exception: {exc}")
    print("Warning: All Telegram delivery attempts failed; continuing so dashboard still publishes.")


def record_pretipoff_clv(gc, intel_text):
    """
    Compares each active Pending bet's locked-in odds against fresh pre-tipoff lines in intel_text
    and appends '| [CLV: +X.X% | Close: ...]' into Column O (Notes) once per ticket.
    """
    try:
        sh = open_tracker_workbook(gc)
        ws = sh.worksheets()[0]
        all_vals = ws.get_all_values()
        header_idx = next((i for i, r in enumerate(all_vals) if "Bet ID" in r and "Result" in r), 15)

        targets = []
        for idx in range(header_idx + 1, len(all_vals)):
            r = all_vals[idx]
            if len(r) > 10 and r[0].strip().startswith("BET-") and r[10].strip().lower() == "pending":
                existing_note = r[14] if len(r) > 14 else ""
                if "[CLV:" in existing_note:
                    continue
                targets.append({
                    "row_index": idx + 1,
                    "bet_id": r[0].strip(),
                    "selections": r[5].strip() if len(r) > 5 else "",
                    "locked_odds": r[6].strip() if len(r) > 6 else "",
                    "existing_note": existing_note,
                })

        if not targets:
            return

        client = genai.Client(
            api_key=GEMINI_API_KEY,
            http_options=types.HttpOptions(api_version="v1beta", timeout=25_000),
        )
        clv_prompt = f"""
For each pending bet below, find the current pre-tipoff market odds in the Fresh Slate Intel.
Compute CLV% = ((implied_prob(current_odds) / implied_prob(locked_odds)) - 1) * 100 (approximate implied probability edge gained or lost from line movement).
If a bet's current line cannot be found in the intel, omit it.

PENDING BETS:
{json.dumps(targets, indent=2)}

FRESH SLATE INTEL:
{intel_text[:65000]}

Respond ONLY with valid JSON:
{{
  "clv_records": [
    {{
      "row_index": 63,
      "bet_id": "BET-046",
      "close_odds": "-132",
      "clv_pct": 11.2
    }}
  ]
}}
"""
        for model_id in _get_gemini_flash_models(client, max_models=3):
            try:
                resp = client.models.generate_content(
                    model=model_id,
                    contents=clv_prompt,
                    config=types.GenerateContentConfig(response_mime_type="application/json", temperature=0.0),
                )
                if resp and resp.text:
                    records = json.loads(resp.text).get("clv_records", [])
                    row_map = {t["row_index"]: t for t in targets}
                    for rec in records:
                        r_i = rec.get("row_index")
                        clv_pct = rec.get("clv_pct")
                        close_odds = rec.get("close_odds", "")
                        if r_i in row_map and clv_pct is not None and close_odds:
                            base_note = row_map[r_i]["existing_note"]
                            clv_tag = f"[CLV: {float(clv_pct):+.1f}% | Close: {close_odds}]"
                            new_note = f"{base_note} | {clv_tag}".strip(" |")
                            ws.update_acell(f"O{r_i}", new_note)
                            print(f"Recorded CLV for {row_map[r_i]['bet_id']}: {clv_tag}")
                    return
            except Exception:
                continue
    except Exception as exc:
        print(f"CLV logging warning: {exc}")


def main():
    est_now = datetime.datetime.now(datetime.timezone(datetime.timedelta(hours=-5)))
    today_str = est_now.strftime("%Y-%m-%d")
    ignore_cap = str(os.environ.get("IGNORE_EXPOSURE_CAP", "")).strip().lower() in ("1", "true", "yes")
    gc, docs_service = get_google_clients()
    summary_block, recent_bets, rules_text, audit_text, ledger_meta = read_tracker_context(gc)
    intel_text = read_google_doc_text(docs_service, INTEL_DOC_ID, today_str=today_str) if INTEL_DOC_ID else "No Intel Doc ID set."
    if ledger_meta.get("pending_lines") and not ignore_cap:
        record_pretipoff_clv(gc, intel_text)
    curation_meta = dict(ledger_meta)
    if ignore_cap:
        print("IGNORE_EXPOSURE_CAP enabled: curating full Tier 1/2 + Marquee slate ignoring active pending exposure cap.", flush=True)
        curation_meta["remaining_cap"] = curation_meta.get("max_cap", curation_meta.get("settled", 0.0))
        curation_meta["available"] = curation_meta.get("settled", 0.0)
        curation_meta["pending_lines"] = []
        summary_block = (
            summary_block
            + "\n\n[MANUAL OVERRIDE: IGNORE EXISTING PENDING BETS & EXPOSURE CAP FOR THIS RUN — CURATE ALL QUALIFYING TIER 1 (88%+) & TIER 2 (78%+) & MARQUEE PLAYS FOR TODAY'S REMAINING SLATE.]"
        )
    curated_message = run_argon_curation(
        today_str, summary_block, recent_bets, rules_text, audit_text, intel_text, ledger_meta=curation_meta
    )
    append_to_curator_feed(gc, today_str, curated_message)
    log_shadow_watchlist(gc, today_str, intel_text, est_now=est_now, curated_message=curated_message)
    tg_html = format_telegram_slate(curated_message, ledger_meta=curation_meta if ignore_cap else ledger_meta, today_str=today_str)
    send_telegram_alert(tg_html, raw_message=tg_html)


if __name__ == "__main__":
    try:
        main()
    except Exception as exc:
        err_line = f"{type(exc).__name__}: {exc}".replace("\n", " ")[:900]
        print(f"::error::curator.py failed: {err_line}", flush=True)
        raise
