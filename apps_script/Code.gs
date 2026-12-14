/**
 * Betting Curator — Instant Live Sheet API & Real-Time Telegram Webhook
 *
 * Deploy as a Google Apps Script Web App bound to your tracker spreadsheet:
 *   Extensions -> Apps Script -> paste this file -> Deploy -> New deployment -> Web app
 *   - Execute as: Me
 *   - Who has access: Anyone
 *
 * Configure Script Properties (Project Settings -> Script Properties):
 *   DASHBOARD_PIN      (required) Secret PIN you choose for your mobile dashboard & iPhone Shortcut
 *   TELEGRAM_BOT_TOKEN (optional) Existing Telegram bot token (for receipts + instant webhook)
 *   TELEGRAM_CHAT_ID   (optional) Your personal numeric Telegram chat ID
 *   GEMINI_API_KEY     (optional) Gemini API key (for instant screenshot & natural-language parsing)
 *   TG_WEBHOOK_SECRET  (optional) Random string appended to webhook URL (?tg_secret=...)
 *   WEB_APP_URL        (optional) Deployed /exec URL (used by setupTelegramWebhook())
 *   GITHUB_PAT         (optional) GitHub Personal Access Token (workflow scope) to auto-trigger daily_curator.yml after settlement
 *   GITHUB_REPO        (optional) Defaults to "iannuzzi8100/betting-curator"
 */

const TRACKER_SHEET_NAME = "Challenge Tracker ($100-$1k)";
const FEED_SHEET_NAME = "Curator Feed";
const TIMEZONE = "America/New_York";
const GEMINI_MODELS = [
  "gemini-3.6-flash",
  "gemini-3.5-flash",
  "gemini-3.5-flash-lite",
  "gemini-3.1-flash-lite",
  "gemini-3-flash-preview",
  "gemini-flash-latest",
  "gemini-2.0-flash",
];

function getLiveGeminiModels_(apiKey) {
  try {
    const cache = (typeof CacheService !== "undefined" && CacheService.getScriptCache) ? CacheService.getScriptCache() : null;
    if (cache) {
      const cached = cache.get("gemini_live_flash_models_v1");
      if (cached) {
        const arr = JSON.parse(cached);
        if (Array.isArray(arr) && arr.length > 0) return arr;
      }
    }
    if (apiKey && typeof UrlFetchApp !== "undefined") {
      const url = "https://generativelanguage.googleapis.com/v1beta/models?key=" + encodeURIComponent(apiKey);
      const resp = UrlFetchApp.fetch(url, { method: "get", muteHttpExceptions: true });
      if (resp.getResponseCode() === 200) {
        const data = JSON.parse(resp.getContentText() || "{}");
        const skipRe = /embedding|image|audio|tts|pro|thinking|deep-research|robotics|computer-use|veo|imagen|learnlm|live|native-audio|gemma|1\.0|1\.5/i;
        const models = (data.models || [])
          .filter(m => {
            const methods = m.supportedGenerationMethods || [];
            const nm = String(m.name || "").replace(/^models\//, "");
            return methods.indexOf("generateContent") !== -1 && /gemini/i.test(nm) && /flash/i.test(nm) && !skipRe.test(nm);
          })
          .map(m => String(m.name || "").replace(/^models\//, ""));

        const rankKey = (nm) => {
          const low = nm.toLowerCase();
          const vm = low.match(/gemini-(\d+)(?:\.(\d+))?/);
          const maj = vm ? parseInt(vm[1], 10) : (/latest/.test(low) ? 3 : 0);
          const mnr = (vm && vm[2] != null) ? parseInt(vm[2], 10) : 0;
          const stab = /-exp|experimental/.test(low) ? 0 : (/-preview/.test(low) ? 1 : (/-latest/.test(low) ? 2 : 3));
          const notLite = /lite/.test(low) ? 0 : 1;
          return maj * 10000 + mnr * 100 + stab * 10 + notLite;
        };
        models.sort((a, b) => rankKey(b) - rankKey(a));
        const top = models.slice(0, 6);
        if (top.length > 0) {
          if (cache) cache.put("gemini_live_flash_models_v1", JSON.stringify(top), 21600);
          return top;
        }
      }
    }
  } catch (_e) {
    // Fall back gracefully to GEMINI_MODELS
  }
  return GEMINI_MODELS;
}

// Non-challenge personal tickets to always ignore if they appear in screenshots
const IGNORED_TICKET_IDS = [
  "2313737142865625362", // Florida Gators 2026/2027 NCAAM National Championship (+600, $100) — separate from $100-$1k challenge
];

function isIgnoredNonChallengeTicket_(tId, sel, stake) {
  const idStr = String(tId || "").trim();
  if (idStr && IGNORED_TICKET_IDS.indexOf(idStr) !== -1) return true;
  const s = String(sel || "").toLowerCase();
  if (s.indexOf("florida gators") !== -1 && (s.indexOf("championship") !== -1 || s.indexOf("winner") !== -1 || s.indexOf("national") !== -1 || Math.abs(Number(stake || 0) - 100.0) < 0.01)) {
    return true;
  }
  return false;
}


// ============================================================================
// HTTP ENTRYPOINTS (CORS-safe: GET + POST with text/plain or application/json)
// ============================================================================

function doGet(e) {
  try {
    const params = (e && e.parameter) || {};
    if (!verifyDashboardPin_(params.pin)) {
      return jsonOut_({ ok: false, error: "Invalid or missing PIN." });
    }
    const action = (params.action || "dashboard").toLowerCase();
    if (action === "ping") {
      return jsonOut_({ ok: true, status: "connected", ts: new Date().toISOString() });
    }
    if (action === "settle" || action === "settle_refresh" || action === "settle_bets") {
      return jsonOut_(handleSettleBetsApi_(params));
    }
    const data = buildDashboardData_();
    return jsonOut_({ ok: true, dashboard: data });
  } catch (err) {
    return jsonOut_({ ok: false, error: String(err && err.message ? err.message : err) });
  }
}

function doPost(e) {
  try {
    const raw = (e && e.postData && e.postData.contents) ? e.postData.contents : "{}";
    const body = JSON.parse(raw);
    const params = (e && e.parameter) || {};

    // 1. Instant Telegram Webhook update
    if (body && typeof body.update_id !== "undefined") {
      const expectedSecret = getProp_("TG_WEBHOOK_SECRET");
      if (expectedSecret && params.tg_secret !== expectedSecret) {
        return jsonOut_({ ok: false, error: "Unauthorized webhook secret." });
      }
      handleTelegramWebhook_(body);
      return jsonOut_({ ok: true });
    }

    // 2. Dashboard Web App / iPhone Shortcut API call
    const pin = body.pin || params.pin || "";
    if (!verifyDashboardPin_(pin)) {
      return jsonOut_({ ok: false, error: "Invalid or missing PIN." });
    }

    const action = String(body.action || "").toLowerCase();
    if (action === "dashboard") {
      return jsonOut_({ ok: true, dashboard: buildDashboardData_() });
    }
    if (action === "settle" || action === "settle_refresh" || action === "settle_bets") {
      return jsonOut_(handleSettleBetsApi_(body));
    }
    if (action === "log_bet") {
      return jsonOut_(handleLogBetApi_(body));
    }
    if (action === "cashout_bet") {
      return jsonOut_(handleCashoutBetApi_(body));
    }
    if (action === "edit_bet") {
      return jsonOut_(handleEditBetApi_(body));
    }
    if (action === "log_screenshot") {
      return jsonOut_(handleScreenshotApi_(body));
    }
    return jsonOut_({ ok: false, error: "Unknown action: " + action });
  } catch (err) {
    return jsonOut_({ ok: false, error: String(err && err.message ? err.message : err) });
  }
}

// ============================================================================
// CORE DASHBOARD READ MODEL (Matches dashboard_app.py schema 1-for-1)
// ============================================================================

const SPORTS_DAY_ROLLOVER_HOURS_ = 4; // Keep late-night SNF/MNF/West Coast games on "Today" until 4:00 AM ET

function getSportsDayDate_(nowDate) {
  const base = nowDate ? new Date(nowDate.getTime()) : new Date();
  return new Date(base.getTime() - SPORTS_DAY_ROLLOVER_HOURS_ * 60 * 60 * 1000);
}

function normalizeIsoDate_(raw) {
  const s = String(raw || "").trim();
  if (!s) return "";
  let m = s.match(/^(\d{4})[-/](\d{1,2})[-/](\d{1,2})\b/);
  if (m) {
    return m[1] + "-" + String(parseInt(m[2], 10)).padStart(2, "0") + "-" + String(parseInt(m[3], 10)).padStart(2, "0");
  }
  m = s.match(/^(\d{1,2})[-/](\d{1,2})[-/](\d{2,4})\b/);
  if (m) {
    let yr = parseInt(m[3], 10);
    if (yr < 100) yr += 2000;
    return String(yr).padStart(4, "0") + "-" + String(parseInt(m[1], 10)).padStart(2, "0") + "-" + String(parseInt(m[2], 10)).padStart(2, "0");
  }
  m = s.match(/^(\d{4})(\d{2})(\d{2})$/);
  if (m) return m[1] + "-" + m[2] + "-" + m[3];
  return s;
}

function buildDashboardData_() {
  const ss = SpreadsheetApp.getActiveSpreadsheet();
  const trackerWs = ss.getSheetByName(TRACKER_SHEET_NAME) || ss.getSheets()[0];
  const feedWs = ss.getSheetByName(FEED_SHEET_NAME);

  const now = new Date();
  const sportsNow = getSportsDayDate_(now);
  const yesterday = new Date(sportsNow.getTime() - 24 * 60 * 60 * 1000);
  const weekStart = new Date(sportsNow.getTime() - 6 * 24 * 60 * 60 * 1000);
  const todayStr = Utilities.formatDate(sportsNow, TIMEZONE, "yyyy-MM-dd");
  const yesterdayStr = Utilities.formatDate(yesterday, TIMEZONE, "yyyy-MM-dd");
  const weekStartStr = Utilities.formatDate(weekStart, TIMEZONE, "yyyy-MM-dd");
  const updatedAtStr = Utilities.formatDate(now, TIMEZONE, "yyyy-MM-dd hh:mm a") + " ET";

  const allRows = trackerWs.getDataRange().getDisplayValues();
  const headerIdx = findHeaderIdx_(allRows);

  let settledBankroll = (allRows.length > 4 && allRows[4].length > 0) ? parseNum_(allRows[4][0], 100.0) : 100.0;
  let overallWins = 0;
  let overallLosses = 0;
  let overallPushes = 0;
  let totalStakedSettled = 0.0;
  let totalNetPl = 0.0;

  let todayWins = 0;
  let todayLosses = 0;
  let todayPushes = 0;
  let todayPl = 0.0;
  const todayTickets = [];

  let yestWins = 0;
  let yestLosses = 0;
  let yestPushes = 0;
  let yestPl = 0.0;
  const yestTickets = [];

  let weekWins = 0;
  let weekLosses = 0;
  let weekPushes = 0;
  let weekPl = 0.0;
  const weekTickets = [];

  const settledTickets = [];
  const pendingTickets = [];
  let pendingTotal = 0.0;
  const equityCurve = [{ label: "START", bankroll: 100.0 }];
  const clvValues = [];

  const betEntries = [];
  for (let idx = headerIdx + 1; idx < allRows.length; idx++) {
    const r = allRows[idx];
    if (!r || !String(r[0] || "").trim().startsWith("BET-")) continue;
    const betId = String(r[0]).trim();
    betEntries.push({
      row_index: idx + 1,
      bet_num: parseBetNum_(betId),
      bet_id: betId,
      bDate: normalizeIsoDate_(r[1]),
      sport: normalizeSport_(r[2]),
      bType: String(r[3] || "").trim(),
      sel: String(r[5] || "").trim(),
      odds: String(r[6] || "").trim(),
      stake: parseNum_(r[8], 0.0),
      payout: parseNum_(r[9], 0.0),
      res: String(r[10] || "").trim(),
      netPl: parseNum_(r[12], 0.0),
      runBrRaw: (r.length > 13 && String(r[13] || "").trim() !== "") ? parseNum_(r[13], 0.0) : 0.0,
      notes: String(r[14] || "").trim(),
    });
  }

  // Chronological order (BET-001 -> latest) for Equity Curve & Settled Bankroll regardless of sheet sort order
  const chronoEntries = betEntries.slice().sort((a, b) => a.bet_num - b.bet_num);
  for (let i = 0; i < chronoEntries.length; i++) {
    const e = chronoEntries[i];
    const clvMatch = e.notes.match(/\[CLV:\s*([+-]?\d+(?:\.\d+)?)%/);
    const clvVal = clvMatch ? parseFloat(clvMatch[1]) : null;
    if (clvVal !== null && !isNaN(clvVal)) {
      clvValues.push(clvVal);
    }

    const resL = e.res.toLowerCase();
    if (resL === "won") {
      overallWins++;
      totalStakedSettled += e.stake;
      totalNetPl += e.netPl;
      if (e.runBrRaw > 0) settledBankroll = e.runBrRaw;
      else settledBankroll = round2_(100.0 + totalNetPl);
      equityCurve.push({ label: e.bet_id, bankroll: round2_(settledBankroll) });
    } else if (resL === "lost") {
      overallLosses++;
      totalStakedSettled += e.stake;
      totalNetPl += e.netPl;
      if (e.runBrRaw > 0) settledBankroll = e.runBrRaw;
      else settledBankroll = round2_(100.0 + totalNetPl);
      equityCurve.push({ label: e.bet_id, bankroll: round2_(settledBankroll) });
    } else if (resL === "push") {
      overallPushes++;
      equityCurve.push({ label: e.bet_id, bankroll: round2_(settledBankroll) });
    } else if (resL === "adjustment" || resL === "bonus" || resL === "promo") {
      totalNetPl += e.netPl;
      if (e.runBrRaw > 0) settledBankroll = e.runBrRaw;
      else settledBankroll = round2_(100.0 + totalNetPl);
    }
  }

  // Newest-first order for Pending, Today, Yesterday, This Week, and full Settled history lists
  const newestEntries = betEntries.slice().sort((a, b) => b.bet_num - a.bet_num);
  for (let i = 0; i < newestEntries.length; i++) {
    const e = newestEntries[i];
    const clvMatch = e.notes.match(/\[CLV:\s*([+-]?\d+(?:\.\d+)?)%/);
    const clvVal = clvMatch ? parseFloat(clvMatch[1]) : null;
    const resL = e.res.toLowerCase();

    if (resL === "pending") {
      pendingTotal += e.stake;
      pendingTickets.push({
        row_index: e.row_index,
        bet_id: e.bet_id,
        date: e.bDate,
        sport: e.sport,
        bet_type: e.bType,
        selections: e.sel,
        odds: e.odds,
        stake: round2_(e.stake),
        payout: round2_(e.payout),
        clv: clvVal,
      });
    } else if (resL === "won" || resL === "lost" || resL === "push") {
      const tObj = {
        bet_id: e.bet_id,
        date: e.bDate,
        sport: e.sport,
        bet_type: e.bType,
        selections: e.sel,
        odds: e.odds,
        stake: round2_(e.stake),
        result: e.res,
        net_pl: round2_(e.netPl),
      };
      settledTickets.push(tObj);

      if (e.bDate >= weekStartStr && e.bDate <= todayStr) {
        if (resL === "won") weekWins++;
        else if (resL === "lost") weekLosses++;
        else if (resL === "push") weekPushes++;
        weekPl += e.netPl;
        weekTickets.push(tObj);
      }

      if (e.bDate === todayStr) {
        if (resL === "won") todayWins++;
        else if (resL === "lost") todayLosses++;
        else if (resL === "push") todayPushes++;
        todayPl += e.netPl;
        todayTickets.push(tObj);
      }

      if (e.bDate === yesterdayStr) {
        if (resL === "won") yestWins++;
        else if (resL === "lost") yestLosses++;
        else if (resL === "push") yestPushes++;
        yestPl += e.netPl;
        yestTickets.push(tObj);
      }
    }
  }

  const overallTotal = overallWins + overallLosses;
  const overallWinPct = overallTotal > 0 ? round1_((overallWins / overallTotal) * 100.0) : 0.0;
  const overallRoi = totalStakedSettled > 0 ? round1_((totalNetPl / totalStakedSettled) * 100.0) : 0.0;

  const weekTotal = weekWins + weekLosses;
  const weekWinPct = weekTotal > 0 ? round1_((weekWins / weekTotal) * 100.0) : 0.0;

  const todayTotal = todayWins + todayLosses;
  const todayWinPct = todayTotal > 0 ? round1_((todayWins / todayTotal) * 100.0) : 0.0;

  const yestTotal = yestWins + yestLosses;
  const yestWinPct = yestTotal > 0 ? round1_((yestWins / yestTotal) * 100.0) : 0.0;

  const curated = getLatestCuratedPlays_(feedWs, todayStr);
  adjustCuratedPlaysForBankroll_(
    curated,
    round2_(settledBankroll),
    round2_(pendingTotal),
    pendingTickets,
    todayTickets
  );

  const shadowStats = readShadowStats_(ss);

  return {
    live_mode: true,
    updated_at: updatedAtStr,
    today: todayStr,
    yesterday: yesterdayStr,
    week_start: weekStartStr,
    bankroll: round2_(settledBankroll),
    pending_total: round2_(pendingTotal),
    available_cash: round2_(Math.max(0.0, settledBankroll - pendingTotal)),
    overall: {
      wins: overallWins,
      losses: overallLosses,
      pushes: overallPushes,
      win_pct: overallWinPct,
      net_pl: round2_(totalNetPl),
      roi: overallRoi,
      avg_clv: clvValues.length > 0 ? round2_(clvValues.reduce((a, b) => a + b, 0) / clvValues.length) : null,
      clv_count: clvValues.length,
    },
    week_stats: {
      start_date: weekStartStr,
      end_date: todayStr,
      wins: weekWins,
      losses: weekLosses,
      pushes: weekPushes,
      win_pct: weekWinPct,
      net_pl: round2_(weekPl),
      tickets: weekTickets,
    },
    today_stats: {
      date: todayStr,
      wins: todayWins,
      losses: todayLosses,
      pushes: todayPushes,
      win_pct: todayWinPct,
      net_pl: round2_(todayPl),
      tickets: todayTickets,
    },
    yesterday_stats: {
      date: yesterdayStr,
      wins: yestWins,
      losses: yestLosses,
      pushes: yestPushes,
      win_pct: yestWinPct,
      net_pl: round2_(yestPl),
      tickets: yestTickets,
    },
    settled_tickets: settledTickets,
    pending_tickets: pendingTickets,
    curated_date: curated.date,
    curated_plays: curated.plays,
    curated_raw: curated.raw,
    equity_curve: equityCurve,
    shadow_stats: shadowStats,
  };
}

function readShadowStats_(ss) {
  const emptyBucket = () => ({ total: 0, wins: 0, losses: 0, pushes: 0, win_pct: 0.0, flat_units: 0.0, flat_roi: 0.0 });
  const out = {
    total: 0, wins: 0, losses: 0, pushes: 0, win_pct: 0.0, flat_units: 0.0, flat_roi: 0.0,
    placed: emptyBucket(),
    skipped: emptyBucket(),
    by_market: { Moneyline: emptyBucket(), Spread: emptyBucket(), "Player Prop": emptyBucket(), Other: emptyBucket() },
    by_tier: [
      Object.assign({ label: "Tier 1 (88-99%)" }, emptyBucket()),
      Object.assign({ label: "Tier 2 (78-87%)" }, emptyBucket()),
      Object.assign({ label: "Tier 3 (68-77%)" }, emptyBucket()),
    ],
    recent: [],
    pillar_scorecard: { total_graded: 0, min_total_graded: 25, min_pillar_n: 8, is_active: false, note: "", pillars: [] },
  };
  let ws;
  try { ws = ss.getSheetByName("Shadow Grading Log"); } catch (_e) { return out; }
  if (!ws) return out;
  const rows = ws.getDataRange().getDisplayValues();
  if (!rows || rows.length < 2) return out;

  const acc = (bk, resL, fpl) => {
    bk.total++;
    if (resL === "won") bk.wins++;
    else if (resL === "lost") bk.losses++;
    else if (resL === "push") bk.pushes++;
    bk.flat_units = round2_(bk.flat_units + fpl);
  };
  const fin = (bk) => {
    const dec = bk.wins + bk.losses;
    bk.win_pct = dec > 0 ? round1_((bk.wins / dec) * 100.0) : 0.0;
    bk.flat_roi = dec > 0 ? round1_((bk.flat_units / dec) * 100.0) : 0.0;
  };

  const pillarDefs = [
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
  const pStats = {};
  pillarDefs.forEach(([k]) => { pStats[k] = { wins: 0, losses: 0, pushes: 0, flat_units: 0.0, clv_sum: 0.0, clv_n: 0 }; });
  let totalGradedWL = 0;
  const parsed = [];

  for (let i = 1; i < rows.length; i++) {
    const r = rows[i];
    if (!r || r.length < 9) continue;
    const res = String(r[8] || "").trim();
    const resL = res.toLowerCase();
    if (resL !== "won" && resL !== "lost" && resL !== "push") continue;
    if (resL === "won" || resL === "lost") totalGradedWL++;

    const dt = String(r[0] || "").trim();
    const sp = normalizeSport_(r[1] || "");
    const mkt = String(r[2] || "Other").trim() || "Other";
    const sel = String(r[3] || "").trim();
    const odds = String(r[4] || "").trim();
    const confRaw = String(r[5] || "").trim();
    const confPct = confRaw ? Math.min(99, Math.round(parseNum_(confRaw, 0))) : null;
    const pillarsTxt = String(r[6] || "").trim();
    const execution = String(r[7] || "Skipped").trim();
    const flatPl = parseNum_(r[9], 0.0);
    const clvRaw = r.length >= 13 ? String(r[12] || "").replace(/[+%]/g, "").trim() : "";
    const clvParsed = clvRaw !== "" ? Number(clvRaw) : NaN;
    const clvVal = (!isNaN(clvParsed) && clvParsed >= -50 && clvParsed <= 50) ? clvParsed : null;

    acc(out, resL, flatPl);
    if (execution.toLowerCase() === "placed") acc(out.placed, resL, flatPl);
    else acc(out.skipped, resL, flatPl);

    const mKey = (mkt === "Moneyline" || mkt === "Spread" || mkt === "Player Prop") ? mkt : "Other";
    acc(out.by_market[mKey], resL, flatPl);

    if (confPct !== null) {
      if (confPct >= 88) acc(out.by_tier[0], resL, flatPl);
      else if (confPct >= 78) acc(out.by_tier[1], resL, flatPl);
      else if (confPct >= 68) acc(out.by_tier[2], resL, flatPl);
    }

    pillarDefs.forEach(([k, _lbl, rx]) => {
      if (rx.test(pillarsTxt)) {
        if (resL === "won") pStats[k].wins++;
        else if (resL === "lost") pStats[k].losses++;
        else pStats[k].pushes++;
        pStats[k].flat_units = round2_(pStats[k].flat_units + flatPl);
        if (clvVal !== null) {
          pStats[k].clv_sum += clvVal;
          pStats[k].clv_n++;
        }
      }
    });

    parsed.push({
      date: dt, sport: sp, market: mkt, selection: sel, odds: odds, confidence_pct: confPct,
      pillars: pillarsTxt, execution: execution.toLowerCase() === "placed" ? "Placed" : "Skipped",
      result: res, flat_pl: round2_(flatPl), score_note: String(r[10] || "").trim(), graded_at: String(r[11] || "").trim(),
      clv_pct: clvVal,
    });
  }

  fin(out);
  fin(out.placed);
  fin(out.skipped);
  Object.keys(out.by_market).forEach(k => fin(out.by_market[k]));
  out.by_tier.forEach(tb => fin(tb));
  parsed.reverse();
  parsed.sort((a, b) => (b.date || "").localeCompare(a.date || ""));
  out.recent = parsed.slice(0, 30);

  const minTotal = 25, minN = 8, priorN = 10.0, priorWr = 0.55;
  const isActive = totalGradedWL >= minTotal;
  const pillarsOut = pillarDefs.map(([k, lbl]) => {
    const st = pStats[k];
    const dec = st.wins + st.losses;
    let wt = 1.0;
    const calOn = isActive && dec >= minN;
    const avgClv = st.clv_n > 0 ? round1_(st.clv_sum / st.clv_n) : null;
    if (calOn) {
      const shrunk = (st.wins + priorN * priorWr) / (dec + priorN);
      const clvAdj = st.clv_n >= 4 ? Math.max(-0.15, Math.min(0.15, (st.clv_sum / st.clv_n) * 0.025)) : 0.0;
      wt = round2_(Math.max(0.55, Math.min(1.35, 1.0 + (shrunk - priorWr) * 2.5 + clvAdj)));
    }
    return {
      key: k, label: lbl, wins: st.wins, losses: st.losses, pushes: st.pushes,
      total: dec + st.pushes,
      win_pct: dec > 0 ? round1_((st.wins / dec) * 100.0) : 0.0,
      flat_units: st.flat_units,
      flat_roi: dec > 0 ? round1_((st.flat_units / dec) * 100.0) : 0.0,
      avg_clv: avgClv,
      clv_n: st.clv_n,
      weight: wt,
      active_calibrated: calOn,
    };
  }).sort((a, b) => (b.total > 0) - (a.total > 0) || b.flat_units - a.flat_units || b.win_pct - a.win_pct);

  out.pillar_scorecard = {
    total_graded: totalGradedWL,
    min_total_graded: minTotal,
    min_pillar_n: minN,
    is_active: isActive,
    note: isActive ? `Self-Calibrated (${totalGradedWL} shadow plays)` : `Calibration warming up (${totalGradedWL}/${minTotal})`,
    pillars: pillarsOut,
  };
  return out;
}

function getLatestCuratedPlays_(feedWs, fallbackDate) {
  if (!feedWs) return { date: fallbackDate, plays: [], raw: "", rowIndex: null };
  const vals = feedWs.getDataRange().getDisplayValues();
  let latestText = "";
  let latestDate = fallbackDate;
  let latestRow = null;
  let fbText = "";
  let fbDate = fallbackDate;
  let fbRow = null;
  for (let i = vals.length - 1; i >= 0; i--) {
    const r = vals[i];
    if (r.length >= 12 && String(r[11] || "").trim()) {
      const txt = String(r[11]).trim();
      const dt = String(r[0] || "").trim() || fallbackDate;
      if (!fbText) {
        fbText = txt;
        fbDate = dt;
        fbRow = i + 1;
      }
      if (/^\s*1\.\s+/m.test(txt)) {
        latestDate = dt;
        latestText = txt;
        latestRow = i + 1;
        break;
      }
    }
  }
  if (!latestText) {
    latestText = fbText;
    latestDate = fbDate;
    latestRow = fbRow;
  }
  const plays = parseCuratedPlaysText_(latestText);
  return { date: latestDate, plays: plays, raw: latestText, rowIndex: latestRow };
}

function normalizeMatchText_(text) {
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

function extractSelectionCore_(text) {
  let s = String(text || "").replace(/\s*\[MARQUEE\]\s*/gi, " ").trim();
  s = s.replace(/^\d+\.\s*/, "").replace(/\*/g, "").trim();
  s = s.replace(/^\[[^\]]+\]\s*/, "").trim();
  const smStream = s.match(/^(?:(?:\d{1,2}:\d{2}\s*[AP]M(?:\s*[A-Z]{2,4})?)\s*)?[•·]\s*[^—]+?\([A-Za-z0-9/ ]{2,10}\)\s*[—–]\s*(.+)$/i);
  if (smStream) s = smStream[1].trim();
  const core = s.split(/(\s+[+-]\d|\s+ml\b|\s+over\b|\s+under\b|\s+to\s+win\b|\s+1h\b|\s+first\s+half\b|\(|—)/i)[0];
  return normalizeMatchText_(core);
}

function expandPlayMatchCandidates_(play) {
  const title = String((play && play.title) || "");
  const sel = String((play && play.selection) || "");
  const core = extractSelectionCore_(sel || title);
  const cands = [];
  if (core && core.length >= 2) cands.push(core);

  if (core && core.indexOf(" ") === -1 && core.length >= 2 && core.length <= 4) {
    let mHdr = /[—–]/.test(title) ? title.split(/[—–]/)[0] : "";
    mHdr = mHdr
      .replace(/^\[[^\]]+\]\s*/, "")
      .replace(/^\d{1,2}:\d{2}\s*[AP]M(?:\s*EST)?\s*[•·]?\s*/i, "")
      .replace(/\s*\([A-Za-z0-9/ ]{2,10}\)\s*$/, "")
      .trim();
    const teams = mHdr.split(/\s+@\s+|\s+vs\.?\s+/i).map(x => x.trim()).filter(Boolean);
    if (teams.length === 2) {
      const abbrScore = function(abbr, teamName) {
        const tn = normalizeMatchText_(teamName);
        const words = tn.split(" ").filter(Boolean);
        if (!words.length) return 0;
        const initialsAll = words.map(w => w[0]).join("");
        const initialsFirst2 = words.slice(0, 2).map(w => w[0]).join("");
        if (abbr === initialsAll || abbr === initialsFirst2) return 100;
        if (words[0].indexOf(abbr) === 0) return 85;
        if (words.length >= 2 && (words[0][0] + words[1].slice(0, abbr.length - 1)) === abbr) return 75;
        const joined = words.join("");
        if (joined.indexOf(abbr[0]) === 0) {
          let pos = 0;
          for (let ci = 0; ci < abbr.length; ci++) {
            const idx = joined.indexOf(abbr[ci], pos);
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
        const tn = normalizeMatchText_(matchedTeam);
        const words = tn.split(" ").filter(Boolean);
        cands.push(tn);
        if (words.length >= 2 && words[words.length - 1].length >= 4) cands.push(words[words.length - 1]);
        if (words.length >= 2 && words[0].length >= 4) cands.push(words[0]);
      }
    }
  }
  const uniq = [];
  for (let i = 0; i < cands.length; i++) {
    if (cands[i].length >= 2 && uniq.indexOf(cands[i]) === -1) uniq.push(cands[i]);
  }
  return uniq;
}

function matchCuratedPlayToTicket_(play, ticketList) {
  if (!play || !Array.isArray(ticketList) || ticketList.length === 0) return null;
  const pSport = normalizeSport_(play.sport || "").toUpperCase();
  const cands = expandPlayMatchCandidates_(play);
  if (cands.length === 0) return null;
  const regexes = cands.map(c => new RegExp("\\b" + c.replace(/[.*+?^${}()|[\]\\]/g, "\\$&") + "\\b"));
  for (let i = 0; i < ticketList.length; i++) {
    const t = ticketList[i];
    const tSport = normalizeSport_((t && t.sport) || "").toUpperCase();
    if (
      pSport && tSport &&
      pSport !== "MULTI-SPORT" && pSport !== "OTHER" &&
      tSport !== "MULTI-SPORT" && tSport !== "OTHER" &&
      pSport !== tSport
    ) {
      continue;
    }
    const normSel = normalizeMatchText_(t && t.selections);
    if (!normSel) continue;
    for (let j = 0; j < regexes.length; j++) {
      if (regexes[j].test(normSel)) return t;
    }
  }
  return null;
}

function adjustCuratedPlaysForBankroll_(curated, settledBankroll, pendingTotal, pendingTickets, todayTickets) {
  if (!curated || !curated.plays || curated.plays.length === 0) return [];
  const plays = curated.plays;
  const raw = String(curated.raw || "");
  const availCash = round2_(Math.max(0.0, settledBankroll - pendingTotal));
  const isDrawdown = settledBankroll < 75.0;
  const baseSinglePct = isDrawdown ? 0.12 : 0.18;
  const unitVal = Math.max(0.01, settledBankroll * 0.05);

  const adjustments = [];
  for (let i = 0; i < plays.length; i++) {
    const p = plays[i];
    const title = String(p.title || "");
    const isPass = title.indexOf("⛔") !== -1 || /\bPASS\b/.test(title);
    if (isPass) {
      p.status = "pass";
      continue;
    }

    const matchPend = matchCuratedPlayToTicket_(p, pendingTickets);
    const matchSettled = !matchPend ? matchCuratedPlayToTicket_(p, todayTickets) : null;

    if (matchPend) {
      p.status = "pending";
      p.pending_bet_id = matchPend.bet_id;
      p.stake = round2_(matchPend.stake);
      p.units = Math.round((p.stake / unitVal) * 10) / 10;
      continue;
    }
    if (matchSettled) {
      p.status = "settled";
      p.settled_bet_id = matchSettled.bet_id;
      p.settled_result = matchSettled.result;
      p.settled_pl = round2_(matchSettled.net_pl);
      continue;
    }

    p.status = "remaining";
    if (settledBankroll <= 0) continue;

    const oldStake = round2_(p.stake || 0);
    const oddsVal = Number(p.odds != null ? p.odds : -110);
    const bMult = oddsVal > 0 ? (oddsVal / 100.0) : (100.0 / Math.max(1, Math.abs(oddsVal)));
    const cp = Number(p.confidence_pct != null ? p.confidence_pct : 74);
    const pWin = 0.59 + (Math.max(0, Math.min(99, cp) - 70) / 29.0) * 0.09;
    const fullK = bMult > 0 ? Math.max(0, (pWin * bMult - (1 - pWin)) / bMult) : 0;
    const spU = normalizeSport_(p.sport || "").toUpperCase();
    const selTxt = String(p.selection || title);
    const isMl = /\b(ml|moneyline|to\s+win)\b/i.test(selTxt) && !/\b(over|under)\s+\d/i.test(selTxt);
    const isNhl = (spU === "NHL");
    const isNewLg = (spU === "UCL" || spU === "LALIGA");
    const kMult = (isNhl || isNewLg) ? 0.30 : (isMl ? 0.55 : 0.35);
    const singlePct = isNhl ? Math.min(baseSinglePct, 0.08) : (isNewLg ? Math.min(baseSinglePct, 0.10) : baseSinglePct);
    let rawSt = Math.min(settledBankroll * singlePct, settledBankroll * fullK * kMult);
    if (settledBankroll < 1000.0 && bMult > 0) {
      rawSt = Math.min(rawSt, (1000.0 - settledBankroll) / bMult);
    }
    const newStake = rawSt >= 2.0 ? (Math.round(rawSt * 2.0) / 2.0) : 0.0;
    const wagerPct = settledBankroll > 0 ? round1_((newStake / settledBankroll) * 100.0) : 0.0;

    p.stake = newStake;
    p.units = newStake > 0 ? Math.round((newStake / unitVal) * 10) / 10 : 0;
    p.wager_pct = wagerPct;
    if (oldStake > 0 && Math.abs(newStake - oldStake) >= 0.01) {
      p.original_stake = oldStake;
      p.stake_adjusted = true;
    } else {
      p.stake_adjusted = false;
    }

    if (newStake > 0) {
      // Use function replacer so "$18.19" never triggers JS "$1" capture-group substitution!
      p.title = title.replace(/\$(\d+(?:\.\d{1,2})?)(?!.*?\$\d)/, function() { return "$" + newStake.toFixed(2); });
      adjustments.push({
        selection: p.selection || title.split("—")[0].trim(),
        wager_pct: wagerPct,
        old_stake: oldStake,
        new_stake: newStake,
        changed: Math.abs(newStake - oldStake) >= 0.01,
      });
    }
  }

  if (raw) {
    let updatedRaw = raw.replace(
      /Bankroll:\s*\$\d+(?:\.\d{1,2})?\s*\|\s*Pending:\s*\$\d+(?:\.\d{1,2})?\s*\|\s*Available:\s*\$\d+(?:\.\d{1,2})?/i,
      function() {
        return "Bankroll: $" + settledBankroll.toFixed(2) + " | Pending: $" + pendingTotal.toFixed(2) + " | Available: $" + availCash.toFixed(2);
      }
    );
    const rawLines = updatedRaw.split(/\r?\n/);
    let playIdx = 0;
    for (let l = 0; l < rawLines.length; l++) {
      if (/^\s*\d+\.\s+/.test(rawLines[l]) && playIdx < plays.length) {
        const pl = plays[playIdx++];
        if (pl.status === "remaining" && pl.stake > 0) {
          rawLines[l] = rawLines[l].replace(/\$(\d+(?:\.\d{1,2})?)(?!.*?\$\d)/, function() { return "$" + pl.stake.toFixed(2); });
        }
      }
    }
    curated.raw = rawLines.join("\n");
  }
  curated.adjustments = adjustments;
  return adjustments;
}

function recalculateCuratorFeedInSheet_(ss, dash) {
  try {
    const feedWs = ss.getSheetByName(FEED_SHEET_NAME);
    if (!feedWs || !dash) return [];
    const curated = getLatestCuratedPlays_(feedWs, dash.today);
    if (!curated.rowIndex || !curated.raw) return [];
    const beforeRaw = curated.raw;
    const adjustments = adjustCuratedPlaysForBankroll_(
      curated,
      dash.bankroll,
      dash.pending_total,
      dash.pending_tickets,
      dash.today_stats ? dash.today_stats.tickets : []
    );
    if (curated.raw && curated.raw !== beforeRaw) {
      feedWs.getRange("L" + curated.rowIndex).setValue(curated.raw.slice(0, 25000));
      SpreadsheetApp.flush();
    }
    return adjustments;
  } catch (e) {
    return [];
  }
}

function parseCuratedPlaysText_(text) {
  if (!text) return [];
  const lines = text.split(/\r?\n/);
  const plays = [];
  let curPlay = null;

  for (let i = 0; i < lines.length; i++) {
    const s = lines[i].trim();
    const m = s.match(/^\d+\.\s*(.+)$/);
    if (m) {
      if (curPlay) plays.push(curPlay);
      let cleanTitle = m[1].replace(/\*/g, "").trim();
      const isPassRow = cleanTitle.includes("⛔") || /NO GOOD PLAY/i.test(cleanTitle) || /\bPASS\b/i.test(cleanTitle);
      const hm = cleanTitle.match(/[—-]\s*\[?(\d{2,3})%\s*([^\]]*)\]?$/);
      let initCp = null;
      if (hm && !isPassRow) {
        const trailingCtx = (hm[2] || "").toUpperCase();
        if (!trailingCtx.includes("BR") && !trailingCtx.includes("BANKROLL") && !trailingCtx.includes("RESULTING")) {
          initCp = parseInt(hm[1], 10);
        }
      }
      cleanTitle = cleanTitle.replace(/\s*[—-]\s*\[?\d{2,3}%\s*[^\]]*\]?$/, "").trim();
      cleanTitle = cleanTitle.replace(
        /^\[Window\s*\d+:[^\]]*?([A-Z]{2,5})\s*\((\d{1,2}:\d{2}\s*[AP]M\s*EST)\)\]\s*/,
        "[$2 • $1] "
      );
      cleanTitle = cleanTitle.replace(/\s*[—-]\s*Capped at Exposure Limit/i, "").trim();

      const parsed = parseCuratedTitleFields_(cleanTitle);
      curPlay = {
        title: cleanTitle,
        is_pass: isPassRow,
        edge: "",
        game_line: "",
        confidence_math: "",
        confidence_pct: isPassRow ? null : initCp,
        confidence_tier: isPassRow ? "⛔ PASS WINDOW" : "",
        sport: parsed.sport,
        selection: parsed.selection,
        odds: parsed.odds,
        stake: parsed.stake,
        game_time: parsed.game_time,
      };
    } else if (curPlay && (s.startsWith("- ") || s.startsWith("• "))) {
      const rawBullet = s.replace(/^[-•]\s*/, "").replace(/[*`]/g, "").trim();
      if (/^confidence math:/i.test(rawBullet)) {
        const cmBody = rawBullet.replace(/^confidence math:\s*/i, "").trim();
        curPlay.confidence_math = cmBody;
        const pm = cmBody.match(/=\s*(\d{2,3})\s*%/) || cmBody.match(/(\d{2,3})\s*%/);
        if (pm && !curPlay.is_pass) {
          curPlay.confidence_pct = Math.min(99, parseInt(pm[1], 10));
        }
      } else if (/^game\s*(?:&|and)\s*line:/i.test(rawBullet)) {
        curPlay.game_line = rawBullet.replace(/^game\s*(?:&|and)\s*line:\s*/i, "").trim();
      } else if (/^confidence:/i.test(rawBullet)) {
        const confBody = rawBullet.replace(/^confidence:\s*/i, "").replace(/^[\s\[\]]+|[\s\[\]]+$/g, "");
        const pm = confBody.match(/(\d{2,3})\s*%/);
        if (pm && !curPlay.is_pass) curPlay.confidence_pct = Math.min(99, parseInt(pm[1], 10));
        const parts = confBody.split("|").map(p => p.trim()).filter(Boolean);
        curPlay.confidence_tier = parts.length >= 3 ? parts[parts.length - 1] : confBody;
      } else {
        const edgeTxt = rawBullet.replace(/^edge:\s*/i, "").trim();
        curPlay.edge = (curPlay.edge + " " + edgeTxt).trim();
        if (!curPlay.confidence_math) curPlay.confidence_math = curPlay.edge;
      }
    }
  }
  if (curPlay) plays.push(curPlay);

  plays.forEach(p => {
    if (p.is_pass) {
      p.confidence_pct = null;
      p.confidence_tier = "⛔ PASS WINDOW";
      return;
    }
    if (p.confidence_pct !== null && p.confidence_pct !== undefined && !p.confidence_tier) {
      const sc = Number(p.confidence_pct);
      if (sc >= 88) p.confidence_tier = "🔥 TIER 1: MAX HAMMER";
      else if (sc >= 78) p.confidence_tier = "💎 TIER 2: STRONG CONVICTION";
      else if (sc >= 68) p.confidence_tier = "✅ TIER 3: SOLID EDGE";
      else p.confidence_tier = "⛔ TIER 4: PASS";
    }
  });

  return plays;
}

function parseCuratedTitleFields_(title) {
  let sport = "CFB";
  let gameTime = "";
  let rest = String(title || "").replace(/\s*\[MARQUEE\]\s*/gi, " ").trim();

  const bracket = rest.match(/^\[([^\]]+)\]\s*(.*)$/);
  if (bracket) {
    const inside = bracket[1];
    rest = bracket[2].trim();
    const parts = inside.split(/[—–•-]/).map(s => s.trim()).filter(Boolean);
    if (parts.length >= 2) {
      gameTime = parts[0];
      sport = parts[parts.length - 1].toUpperCase();
    } else if (parts.length === 1) {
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

  let odds = -110;
  const oddsMatch = betSeg.match(/\(([+-]\d{3,4})\)/) || betSeg.match(/\s([+-]\d{3,4})(?:\s|$|—|–)/);
  if (oddsMatch) {
    odds = parseInt(oddsMatch[1], 10);
  }

  let stake = 0.0;
  const stakeMatch = betSeg.match(/\$(\d+(?:\.\d{1,2})?)/) || rest.match(/\$(\d+(?:\.\d{1,2})?)/);
  if (stakeMatch) {
    stake = parseFloat(stakeMatch[1]);
  }

  let pick = betSeg;
  if (oddsMatch) {
    pick = betSeg.slice(0, oddsMatch.index).trim();
  } else if (betSeg.indexOf("—") !== -1) {
    pick = betSeg.slice(0, betSeg.indexOf("—")).trim();
  }
  if (matchupHdr && /^(?:over|under)\s+\d+(?:\.\d+)?\b/i.test(pick)) {
    pick = `${matchupHdr} — ${pick}`;
  }
  if (gameTime && pick && !pick.includes(gameTime)) {
    pick = pick + " (" + gameTime + ")";
  }

  return { sport: normalizeSport_(sport), selection: pick, odds: odds, stake: stake, game_time: gameTime };
}

// ============================================================================
// SHEET WRITE ACTIONS (With ScriptLock for Atomic BET-XXX Assignment)
// ============================================================================

function handleLogBetApi_(body) {
  const lock = LockService.getScriptLock();
  lock.waitLock(15000);
  try {
    const ss = SpreadsheetApp.getActiveSpreadsheet();
    const trackerWs = ss.getSheetByName(TRACKER_SHEET_NAME) || ss.getSheets()[0];
    const todayStr = Utilities.formatDate(getSportsDayDate_(), TIMEZONE, "yyyy-MM-dd");

    const ticket = {
      date: normalizeIsoDate_(body.date || todayStr) || todayStr,
      sport: normalizeSport_(body.sport || "CFB"),
      bet_type: String(body.bet_type || "Straight").trim(),
      selections: String(body.selections || "").trim(),
      odds: cleanInt_(body.odds, -110),
      stake: cleanFloat_(body.stake, 0.0),
      ticket_id: String(body.ticket_id || "").trim(),
      extra_note: String(body.notes || "Logged via Live Dashboard").trim(),
    };

    if (!ticket.selections || ticket.stake <= 0) {
      return { ok: false, error: "Selection and positive stake are required." };
    }

    const res = applyActionsToSheet_(trackerWs, {
      removals_or_cashouts: [],
      updates: [],
      tickets: [ticket],
    }, { skipSameDayDupCheck: Boolean(body.allow_duplicate) });

    SpreadsheetApp.flush();

    if (res.logged_ids.length === 0) {
      return {
        ok: false,
        error: "Identical pending bet is already logged today (duplicate skipped).",
        dashboard: buildDashboardData_(),
      };
    }

    if (res.notes.length > 0 && body.notify_telegram !== false) {
      sendTelegramReceipt_(trackerWs, res.notes, "📱 *Bet Logged via Live Dashboard:*");
    }

    return {
      ok: true,
      notes: res.notes,
      bet_id: res.logged_ids[0],
      dashboard: buildDashboardData_(),
    };
  } finally {
    lock.releaseLock();
  }
}

function handleCashoutBetApi_(body) {
  const lock = LockService.getScriptLock();
  lock.waitLock(15000);
  try {
    const ss = SpreadsheetApp.getActiveSpreadsheet();
    const trackerWs = ss.getSheetByName(TRACKER_SHEET_NAME) || ss.getSheets()[0];

    const isFull = body.is_full_refund !== false;
    const cashoutRet = isFull ? null : cleanFloat_(body.cashout_return, 0.0);
    const res = applyActionsToSheet_(trackerWs, {
      removals_or_cashouts: [{
        row_index: body.row_index ? parseInt(body.row_index, 10) : null,
        bet_id: String(body.bet_id || "").trim(),
        is_full_refund: isFull,
        cashout_return: cashoutRet,
        reason: String(body.reason || (isFull ? "Full refund cashout / void" : "Partial cashout")).trim(),
      }],
      updates: [],
      tickets: [],
    });

    SpreadsheetApp.flush();
    let dash = buildDashboardData_();
    recalculateCuratorFeedInSheet_(ss, dash);
    dash = buildDashboardData_();

    if (res.notes.length > 0 && body.notify_telegram !== false) {
      sendTelegramReceipt_(trackerWs, res.notes, "🔄 *Bet Updated via Live Dashboard:*");
    }

    return { ok: true, notes: res.notes, dashboard: dash };
  } finally {
    lock.releaseLock();
  }
}

function handleEditBetApi_(body) {
  const lock = LockService.getScriptLock();
  lock.waitLock(15000);
  try {
    const ss = SpreadsheetApp.getActiveSpreadsheet();
    const trackerWs = ss.getSheetByName(TRACKER_SHEET_NAME) || ss.getSheets()[0];

    const res = applyActionsToSheet_(trackerWs, {
      removals_or_cashouts: [],
      updates: [{
        row_index: body.row_index ? parseInt(body.row_index, 10) : null,
        bet_id: String(body.bet_id || "").trim(),
        sport: body.sport || null,
        bet_type: body.bet_type || null,
        selections: body.selections || null,
        odds: (body.odds !== undefined && body.odds !== null && body.odds !== "") ? body.odds : null,
        stake: (body.stake !== undefined && body.stake !== null && body.stake !== "") ? body.stake : null,
        result: body.result || null,
      }],
      tickets: [],
    });

    SpreadsheetApp.flush();
    let dash = buildDashboardData_();
    recalculateCuratorFeedInSheet_(ss, dash);
    dash = buildDashboardData_();

    if (res.notes.length > 0 && body.notify_telegram !== false) {
      sendTelegramReceipt_(trackerWs, res.notes, "✏️ *Bet Edited via Live Dashboard:*");
    }

    return { ok: true, notes: res.notes, dashboard: dash };
  } finally {
    lock.releaseLock();
  }
}

function handleScreenshotApi_(body) {
  const imageBase64 = String(body.image_base64 || "").replace(/^data:[^;]+;base64,/, "").trim();
  const mimeType = String(body.mime_type || "image/jpeg").trim();
  const caption = String(body.caption || "").trim();
  if (!imageBase64 && !caption) {
    return { ok: false, error: "Provide an image_base64 screenshot or caption text." };
  }

  const lock = LockService.getScriptLock();
  lock.waitLock(25000);
  try {
    const ss = SpreadsheetApp.getActiveSpreadsheet();
    const trackerWs = ss.getSheetByName(TRACKER_SHEET_NAME) || ss.getSheets()[0];
    const state = getSheetState_(trackerWs);
    const parsed = parseWithGemini_(caption, imageBase64, mimeType, state.pending, state.recent);
    if (!parsed) {
      return { ok: false, error: "Gemini could not parse that screenshot. Check GEMINI_API_KEY or retry." };
    }
    const res = applyActionsToSheet_(trackerWs, parsed);
    SpreadsheetApp.flush();

    if (res.notes.length === 0) {
      return { ok: false, error: "No new bet tickets or edits detected (it may already be logged).", dashboard: buildDashboardData_() };
    }

    if (body.notify_telegram !== false) {
      sendTelegramReceipt_(trackerWs, res.notes, "📸 *Screenshot Synced Instantly:*");
    }
    return { ok: true, notes: res.notes, dashboard: buildDashboardData_() };
  } finally {
    lock.releaseLock();
  }
}

function buildRowPayload_(betId, curRow, dateStr, sport, betType, sel, odds, stake, tId, extraNote) {
  const prevRow = curRow - 1;
  const unitsStr = (stake / 4.0).toFixed(2) + "U";
  const tierLabel = betType === "Straight" ? "Core Tier 1" : "Flyer Tier 3";
  const oddsStr = odds >= 0 ? "+" + odds : String(odds);
  let noteStr = "Hard Rock Bet Ticket: " + sel + " (" + oddsStr + ") | Stake: $" + stake.toFixed(2);
  if (tId) noteStr += " (Hard Rock ID: " + tId + ")";
  if (extraNote) noteStr += " [" + extraNote + "]";

  return [
    betId,
    dateStr,
    sport,
    betType,
    tierLabel,
    sel,
    odds,
    unitsStr,
    stake,
    '=IF(OR(ISBLANK(I' + curRow + '), ISBLANK(G' + curRow + '), I' + curRow + '="", G' + curRow + '=""), "", IF(G' + curRow + '>0, ROUND(I' + curRow + '*(1+G' + curRow + '/100), 2), ROUND(I' + curRow + '*(1+100/ABS(G' + curRow + ')), 2)))',
    "Pending",
    '=IF(K' + curRow + '="Won", J' + curRow + ', IF(K' + curRow + '="Lost", 0, IF(K' + curRow + '="Push", I' + curRow + ', "")))',
    '=IF(OR(K' + curRow + '="", K' + curRow + '="Pending"), "", IF(K' + curRow + '="Lost", -I' + curRow + ', IF(ISNUMBER(L' + curRow + '), L' + curRow + '-I' + curRow + ', "")))',
    '=IF(OR(ISBLANK(I' + curRow + '), I' + curRow + '=""), "", ROUND(100 + SUM(M' + curRow + ':M), 2))',
    noteStr,
    "",
  ];
}

function applyActionsToSheet_(trackerWs, actions, opts) {
  opts = opts || {};
  const state = getSheetState_(trackerWs);
  const allVals = state.allVals;
  const headerIdx = state.headerIdx;
  const existingText = allVals.slice(headerIdx + 1).map(r => r.join(" | ")).join("\n");

  const removals = (actions && actions.removals_or_cashouts) || [];
  const updates = (actions && actions.updates) || [];
  const newTickets = (actions && actions.tickets) || [];

  const actionNotes = [];
  const loggedIds = [];
  const loggedTickets = [];
  const freedSlots = [];

  // 1. Removals / cashouts (resolve by bet_id first so shifted rows never miss)
  for (let i = 0; i < removals.length; i++) {
    const rem = removals[i];
    const bId = String(rem.bet_id || "").trim();
    let rIdx = bId ? findRowByBetId_(allVals, headerIdx, bId) : null;
    if (!rIdx && rem.row_index) {
      rIdx = parseInt(rem.row_index, 10);
    }
    const isFull = rem.is_full_refund !== false;
    const cRet = rem.cashout_return;
    const reason = String(rem.reason || "Cashed out").trim();

    if (!rIdx || rIdx <= headerIdx + 1) continue;

    if (isFull) {
      freedSlots.push({ rIdx: rIdx, bId: bId || String(allVals[rIdx - 1][0] || "").trim(), reason: reason });
    } else {
      const retNum = cleanFloat_(cRet, 0.0);
      const stakeCell = parseNum_(allVals[rIdx - 1][8], 0.0);
      const netPl = round2_(retNum - stakeCell);
      const statusLabel = netPl > 0 ? "Won" : "Lost";
      trackerWs.getRange("K" + rIdx).setValue(statusLabel);
      trackerWs.getRange("L" + rIdx).setValue(retNum);
      trackerWs.getRange("M" + rIdx).setValue(netPl);
      const oldNote = String(allVals[rIdx - 1][14] || "").trim();
      trackerWs.getRange("O" + rIdx).setValue((oldNote ? oldNote + " | " : "") + "[Cashout: $" + retNum.toFixed(2) + "]");
      actionNotes.push("🔄 *Partial Cashout on " + (bId || ("Row " + rIdx)) + "*: Returned $" + retNum.toFixed(2) + " (Net " + (netPl >= 0 ? "+" : "") + "$" + netPl.toFixed(2) + ")");
    }
  }

  // 2. In-place edits (resolve by bet_id first so shifted rows never miss)
  for (let i = 0; i < updates.length; i++) {
    const upd = updates[i];
    const bId = String(upd.bet_id || "").trim();
    let rIdx = bId ? findRowByBetId_(allVals, headerIdx, bId) : null;
    if (!rIdx && upd.row_index) {
      rIdx = parseInt(upd.row_index, 10);
    }
    if (!rIdx || rIdx <= headerIdx + 1) continue;

    const changed = [];
    if (upd.sport) {
      const normSp = normalizeSport_(upd.sport);
      trackerWs.getRange("C" + rIdx).setValue(normSp);
      changed.push("Sport=" + normSp);
    }
    if (upd.bet_type) {
      trackerWs.getRange("D" + rIdx).setValue(String(upd.bet_type).trim());
      changed.push("Type=" + upd.bet_type);
    }
    if (upd.selections) {
      trackerWs.getRange("F" + rIdx).setValue(String(upd.selections).trim());
      changed.push("Selection=" + upd.selections);
    }
    if (upd.odds !== null && upd.odds !== undefined) {
      const oVal = cleanInt_(upd.odds, -110);
      trackerWs.getRange("G" + rIdx).setValue(oVal);
      changed.push("Odds=" + (oVal >= 0 ? "+" + oVal : String(oVal)));
    }
    if (upd.stake !== null && upd.stake !== undefined) {
      const st = cleanFloat_(upd.stake, 0.0);
      trackerWs.getRange("H" + rIdx).setValue((st / 4.0).toFixed(2) + "U");
      trackerWs.getRange("I" + rIdx).setValue(st);
      changed.push("Stake=$" + st.toFixed(2));
    }
    if (upd.result) {
      trackerWs.getRange("K" + rIdx).setValue(String(upd.result).trim());
      changed.push("Result=" + upd.result);
    }
    if (changed.length > 0) {
      actionNotes.push("✏️ *Updated " + (bId || ("Row " + rIdx)) + "*: " + changed.join(", "));
    }
  }

  // 3. Deduplicate new tickets
  const todayStr = Utilities.formatDate(getSportsDayDate_(), TIMEZONE, "yyyy-MM-dd");
  const validNew = [];
  for (let i = 0; i < newTickets.length; i++) {
    const t = newTickets[i];
    const tId = String(t.ticket_id || "").trim();
    const sel = String(t.selections || "").trim();
    const stake = cleanFloat_(t.stake, 0.0);
    if (!sel || stake <= 0) continue;
    if (isIgnoredNonChallengeTicket_(tId, sel, stake)) continue;
    if (tId && existingText.indexOf(tId) !== -1) continue;

    if (!opts.skipSameDayDupCheck) {
      const normSel = sel.toLowerCase().replace(/\s+/g, " ");
      const tDateNorm = normalizeIsoDate_(t.date) || todayStr;
      const isDupPending = state.pending.some(p =>
        normalizeIsoDate_(p.date) === tDateNorm &&
        p.selections.toLowerCase().replace(/\s+/g, " ") === normSel &&
        Math.abs(parseNum_(p.stake, 0) - stake) < 0.02
      );
      if (isDupPending) continue;
    }
    validNew.push(t);
  }

  // 4. Fill freed slots first
  while (freedSlots.length > 0 && validNew.length > 0) {
    const slot = freedSlots.shift();
    const t = validNew.shift();
    const stake = cleanFloat_(t.stake, 0.0);
    const odds = cleanInt_(t.odds, -110);
    const sport = normalizeSport_(t.sport || "CFB");
    const betType = String(t.bet_type || "Straight").trim();
    const dateStr = normalizeIsoDate_(t.date) || todayStr;
    const sel = String(t.selections || "").trim();
    const tId = String(t.ticket_id || "").trim();

    const payload = buildRowPayload_(slot.bId, slot.rIdx, dateStr, sport, betType, sel, odds, stake, tId, "Replaced cashed-out ticket: " + slot.reason);
    trackerWs.getRange("A" + slot.rIdx + ":P" + slot.rIdx).setValues([payload]);
    loggedIds.push(slot.bId);
    loggedTickets.push({ bet_id: slot.bId, date: dateStr, sport: sport, selections: sel });
    actionNotes.push("🔄 *Replaced " + slot.bId + "* -> *" + sel + " (" + (odds >= 0 ? "+" + odds : odds) + ")* — *$" + stake.toFixed(2) + "*");
  }

  // 5. Delete remaining freed slots bottom-to-top (SUM(M{r}:M) stays exact with zero blank rows)
  freedSlots.sort((a, b) => b.rIdx - a.rIdx);
  for (let i = 0; i < freedSlots.length; i++) {
    const slot = freedSlots[i];
    trackerWs.deleteRow(slot.rIdx);
    actionNotes.push("🗑️ *Removed " + slot.bId + "* (Row " + slot.rIdx + " — " + slot.reason + ")");
  }

  // 6. Insert remaining new tickets at the TOP of the tracker (newest-first, right under header)
  if (validNew.length > 0) {
    const fresh = getSheetState_(trackerWs);
    let maxBetNum = 0;
    for (let idx = fresh.headerIdx + 1; idx < fresh.allVals.length; idx++) {
      const r = fresh.allVals[idx];
      if (r && String(r[0] || "").trim().startsWith("BET-")) {
        const num = parseBetNum_(String(r[0]).trim());
        if (num > maxBetNum) maxBetNum = num;
      }
    }

    const insertRow = fresh.headerIdx + 2;
    for (let i = 0; i < validNew.length; i++) {
      const t = validNew[i];
      maxBetNum++;
      const betId = "BET-" + String(maxBetNum).padStart(3, "0");
      const stake = cleanFloat_(t.stake, 0.0);
      const odds = cleanInt_(t.odds, -110);
      const sport = normalizeSport_(t.sport || "CFB");
      const betType = String(t.bet_type || "Straight").trim();
      const dateStr = normalizeIsoDate_(t.date) || todayStr;
      const sel = String(t.selections || "").trim();
      const tId = String(t.ticket_id || "").trim();
      const extraNote = String(t.extra_note || "").trim();

      trackerWs.insertRowBefore(insertRow);
      if (trackerWs.getLastRow() >= insertRow + 1) {
        trackerWs
          .getRange(insertRow + 1, 1, 1, 16)
          .copyTo(trackerWs.getRange(insertRow, 1, 1, 16), SpreadsheetApp.CopyPasteType.PASTE_FORMAT, false);
      }
      const payload = buildRowPayload_(betId, insertRow, dateStr, sport, betType, sel, odds, stake, tId, extraNote);
      trackerWs.getRange("A" + insertRow + ":P" + insertRow).setValues([payload]);
      loggedIds.push(betId);
      loggedTickets.push({ bet_id: betId, date: dateStr, sport: sport, selections: sel });
      actionNotes.push("✅ *Logged " + betId + "* ($" + stake.toFixed(2) + ") — " + sel + " (" + (odds >= 0 ? "+" + odds : odds) + ")");
    }
  }

  // 7. Auto-schedule finish-time settlement triggers for newly logged bets
  if (loggedTickets.length > 0) {
    try {
      scheduleFinishTriggers_(loggedTickets);
    } catch (e) {
      // Non-fatal: 15-min watchdog still catches it
    }
  }

  return { notes: actionNotes, logged_ids: loggedIds };
}

// ============================================================================
// REAL-TIME TELEGRAM WEBHOOK HANDLER (Inline Buttons + Screenshots + Text)
// ============================================================================

function handleTelegramWebhook_(update) {
  const botToken = getProp_("TELEGRAM_BOT_TOKEN");
  const allowedChatId = String(getProp_("TELEGRAM_CHAT_ID") || "").trim();
  if (!botToken) return;

  // Atomic deduplication of Telegram webhook retries (Apps Script redirects/latency can cause concurrent retries)
  const updId = Number(update.update_id || 0);
  if (updId > 0) {
    const dedupeLock = LockService.getScriptLock();
    dedupeLock.waitLock(8000);
    try {
      const cache = CacheService.getScriptCache();
      const cacheKey = "tg_upd_" + updId;
      if (cache.get(cacheKey)) return;
      const props = PropertiesService.getScriptProperties();
      const lastId = Number(props.getProperty("LAST_TG_UPDATE_ID") || 0);
      if (updId <= lastId) return;
      cache.put(cacheKey, "1", 21600);
      props.setProperty("LAST_TG_UPDATE_ID", String(updId));
    } finally {
      dedupeLock.releaseLock();
    }
  }

  // A. Inline keyboard button taps (1-tap "Log #1", "Status", etc.)
  if (update.callback_query) {
    const cq = update.callback_query;
    const chatId = String((cq.message && cq.message.chat && cq.message.chat.id) || "");
    if (allowedChatId && chatId !== allowedChatId) return;

    const data = String(cq.data || "");
    if (data === "status") {
      answerCallback_(botToken, cq.id, "Fetching live bankroll...");
      sendLiveStatusTelegram_(botToken, chatId);
      return;
    }

    if (data.startsWith("log_curated:")) {
      const idx = parseInt(data.split(":")[1], 10);
      const lock = LockService.getScriptLock();
      lock.waitLock(15000);
      try {
        const ss = SpreadsheetApp.getActiveSpreadsheet();
        const trackerWs = ss.getSheetByName(TRACKER_SHEET_NAME) || ss.getSheets()[0];
        const feedWs = ss.getSheetByName(FEED_SHEET_NAME);
        const todayStr = Utilities.formatDate(getSportsDayDate_(), TIMEZONE, "yyyy-MM-dd");
        const curated = getLatestCuratedPlays_(feedWs, todayStr);
        const play = curated.plays[idx];
        if (!play) {
          answerCallback_(botToken, cq.id, "Play #" + (idx + 1) + " not found in latest slate.");
          return;
        }
        const stake = play.stake > 0 ? play.stake : 5.0;
        const res = applyActionsToSheet_(trackerWs, {
          removals_or_cashouts: [],
          updates: [],
          tickets: [{
            date: todayStr,
            sport: play.sport || "CFB",
            bet_type: "Straight",
            selections: play.selection || play.title,
            odds: play.odds || -110,
            stake: stake,
            extra_note: "1-Tap Telegram Curated Play #" + (idx + 1),
          }],
        });
        SpreadsheetApp.flush();

        if (res.notes.length > 0) {
          answerCallback_(botToken, cq.id, "✅ Logged " + (res.logged_ids[0] || "bet") + "!");
          sendTelegramReceipt_(trackerWs, res.notes, "⚡ *1-Tap Curated Bet Logged:*");
        } else {
          answerCallback_(botToken, cq.id, "Already logged today!");
        }
      } finally {
        lock.releaseLock();
      }
      return;
    }
    answerCallback_(botToken, cq.id, "Unknown action.");
    return;
  }

  // B. Standard messages (photos, uncompressed image documents, text)
  const msg = update.message || update.edited_message;
  if (!msg) return;
  const chatId = String((msg.chat && msg.chat.id) || "");
  if (allowedChatId && chatId !== allowedChatId) return;

  const text = String(msg.text || msg.caption || "").trim();
  let fileId = null;
  let mimeType = "image/jpeg";

  if (msg.photo && msg.photo.length > 0) {
    fileId = msg.photo[msg.photo.length - 1].file_id;
  } else if (msg.document && msg.document.mime_type && String(msg.document.mime_type).startsWith("image/")) {
    fileId = msg.document.file_id;
    mimeType = msg.document.mime_type;
  }

  if (!fileId && /^(?:\/start|hi|hello)$/i.test(text)) {
    sendTelegramMessage_(botToken, chatId, "👋 Instant Betting Tracker is live! Send a screenshot, type a bet/cashout, tap a curated play button, or type /status.");
    return;
  }

  if (!fileId && /^(?:\/?status|\/?bankroll)$/i.test(text)) {
    sendLiveStatusTelegram_(botToken, chatId);
    return;
  }

  if (!fileId && !text) return;

  let imgBase64 = null;
  if (fileId) {
    imgBase64 = downloadTelegramFileBase64_(botToken, fileId);
    if (!imgBase64) {
      sendTelegramMessage_(botToken, chatId, "⚠️ Couldn't download that image from Telegram. Please resend or log it in the Live Dashboard.");
      return;
    }
  }

  const lock = LockService.getScriptLock();
  lock.waitLock(25000);
  try {
    const ss = SpreadsheetApp.getActiveSpreadsheet();
    const trackerWs = ss.getSheetByName(TRACKER_SHEET_NAME) || ss.getSheets()[0];
    const state = getSheetState_(trackerWs);
    const parsed = parseWithGemini_(text, imgBase64, mimeType, state.pending, state.recent);
    if (!parsed) {
      sendTelegramMessage_(botToken, chatId, "⚠️ Couldn't parse that message right now (Gemini API error). Try again or use 1-tap log in the dashboard.");
      return;
    }
    const res = applyActionsToSheet_(trackerWs, parsed);
    SpreadsheetApp.flush();

    if (res.notes.length > 0) {
      sendTelegramReceipt_(trackerWs, res.notes, "⚡ *Instant Sheet Sync (Telegram):*");
    } else if (fileId) {
      sendTelegramMessage_(botToken, chatId, "ℹ️ No new ticket found in that screenshot (it may already be logged). Send /status to verify.");
    }
  } finally {
    lock.releaseLock();
  }
}

// ============================================================================
// GEMINI VISION / NLP PARSER
// ============================================================================

function parseWithGemini_(textMsg, imageBase64, mimeType, pendingRows, recentRows) {
  const apiKey = getProp_("GEMINI_API_KEY");
  if (!apiKey) return null;

  const todayStr = Utilities.formatDate(getSportsDayDate_(), TIMEZONE, "yyyy-MM-dd");
  const prompt = [
    "You are a deterministic sportsbook ledger controller for a Hard Rock Bet tracker.",
    "Interpret the user's input (text, caption, and/or screenshot) and determine all spreadsheet actions needed:",
    "1. New tickets placed (from screenshots or text like \"put $10 on Ducks ML +110\").",
    "2. Full-refund cashouts or removals of existing pending bets.",
    "3. Partial cashouts or edits to existing bets.",
    "",
    "Today's Date: " + todayStr,
    "CURRENT ACTIVE PENDING BETS ON SPREADSHEET:",
    JSON.stringify(pendingRows || [], null, 2),
    "RECENT BETS ON SPREADSHEET:",
    JSON.stringify(recentRows || [], null, 2),
    "",
    "RULES:",
    "1. For \"sport\": use one of [\"NBA\", \"NHL\", \"NCAAM\", \"CFB\", \"NFL\", \"EPL\", \"UCL\", \"LALIGA\", \"ATP\", \"WTA\", \"MLB\", \"Multi-Sport\"].",
    "2. For \"bet_type\": use one of [\"Straight\", \"SGP\", \"Parlay\"].",
    "3. For \"selections\": format cleanly as \"<Pick> (<Matchup> • <Game Time EST>)\" if game time is visible, otherwise \"<Pick> (<Matchup>)\".",
    "4. Full-refund cashout / void -> entry in \"removals_or_cashouts\" with \"is_full_refund\": true.",
    "5. Partial cashout -> \"is_full_refund\": false and \"cashout_return\": <dollar amount>.",
    "6. Edit existing row -> entry in \"updates\".",
    "7. ALWAYS IGNORE non-challenge personal futures bets — specifically Hard Rock ID 2313737142865625362 (Florida Gators NCAAM National Championship 2026/2027 +600 for $100). Never include it in \"tickets\".",
    "",
    "Respond ONLY with valid JSON: {\"removals_or_cashouts\": [...], \"updates\": [...], \"tickets\": [{\"date\": \"" + todayStr + "\", \"sport\": \"CFB\", \"bet_type\": \"Straight\", \"selections\": \"...\", \"odds\": -110, \"stake\": 10.00, \"ticket_id\": \"\"}]}",
  ].join("\n");

  const parts = [{ text: prompt }];
  if (textMsg) {
    parts.push({ text: "User text/caption: " + textMsg });
  }
  if (imageBase64) {
    parts.push({ inline_data: { mime_type: mimeType || "image/jpeg", data: imageBase64 } });
  }

  const liveModels = getLiveGeminiModels_(apiKey);
  for (let i = 0; i < liveModels.length; i++) {
    const model = liveModels[i];
    try {
      const url = "https://generativelanguage.googleapis.com/v1beta/models/" + model + ":generateContent?key=" + encodeURIComponent(apiKey);
      const resp = UrlFetchApp.fetch(url, {
        method: "post",
        contentType: "application/json",
        muteHttpExceptions: true,
        payload: JSON.stringify({
          contents: [{ parts: parts }],
          generationConfig: { responseMimeType: "application/json", temperature: 0.0 },
        }),
      });
      if (resp.getResponseCode() !== 200) continue;
      const json = JSON.parse(resp.getContentText());
      const outText = json && json.candidates && json.candidates[0] && json.candidates[0].content && json.candidates[0].content.parts && json.candidates[0].content.parts[0] && json.candidates[0].content.parts[0].text;
      if (outText) {
        return JSON.parse(outText);
      }
    } catch (e) {
      // Try next fallback model
    }
  }
  return null;
}

// ============================================================================
// TELEGRAM HELPERS & 1-CLICK WEBHOOK REGISTRATION
// ============================================================================

function setupTelegramWebhook() {
  const botToken = getProp_("TELEGRAM_BOT_TOKEN");
  const webAppUrl = getProp_("WEB_APP_URL");
  if (!botToken || !webAppUrl) {
    throw new Error("Set TELEGRAM_BOT_TOKEN and WEB_APP_URL in Script Properties first.");
  }
  let secret = getProp_("TG_WEBHOOK_SECRET");
  if (!secret) {
    secret = Utilities.getUuid().replace(/-/g, "").slice(0, 20);
    PropertiesService.getScriptProperties().setProperty("TG_WEBHOOK_SECRET", secret);
  }
  const hookUrl = webAppUrl + (webAppUrl.indexOf("?") === -1 ? "?" : "&") + "tg_secret=" + encodeURIComponent(secret);
  PropertiesService.getScriptProperties().deleteProperty("LAST_TG_UPDATE_ID");
  const resp = UrlFetchApp.fetch("https://api.telegram.org/bot" + botToken + "/setWebhook", {
    method: "post",
    contentType: "application/json",
    payload: JSON.stringify({
      url: hookUrl,
      allowed_updates: ["message", "edited_message", "callback_query"],
      drop_pending_updates: true,
    }),
  });
  Logger.log("setWebhook response: " + resp.getContentText());
}

function removeTelegramWebhook() {
  const botToken = getProp_("TELEGRAM_BOT_TOKEN");
  if (!botToken) throw new Error("Set TELEGRAM_BOT_TOKEN in Script Properties first.");
  PropertiesService.getScriptProperties().deleteProperty("LAST_TG_UPDATE_ID");
  const resp = UrlFetchApp.fetch("https://api.telegram.org/bot" + botToken + "/deleteWebhook?drop_pending_updates=true");
  Logger.log("deleteWebhook response: " + resp.getContentText());
}

function testDashboardData() {
  const data = buildDashboardData_();
  Logger.log(JSON.stringify({
    updated_at: data.updated_at,
    bankroll: data.bankroll,
    today_wl: data.today_stats.wins + "W-" + data.today_stats.losses + "L",
    pending_count: data.pending_tickets.length,
    curated_count: data.curated_plays.length,
  }, null, 2));
}

/**
 * 1-Click Safe Migration: Reorders all BET-XXX rows to NEWEST-FIRST (highest BET-XXX at top, BET-001 at bottom),
 * updates J/L/M/N formulas for newest-first order (preserving any manual partial-cashout numbers),
 * anchors Rows 1-15 summary formulas to the header row so inserting new rows at top never shifts ranges,
 * and verifies Settled Bankroll matches before & after.
 */
function reverseSheetToNewestFirst() {
  const lock = LockService.getScriptLock();
  lock.waitLock(25000);
  try {
    const ss = SpreadsheetApp.getActiveSpreadsheet();
    const ws = ss.getSheetByName(TRACKER_SHEET_NAME) || ss.getSheets()[0];
    const beforeData = buildDashboardData_();
    const beforeBankroll = beforeData.bankroll;

    const range = ws.getDataRange();
    const displayVals = range.getDisplayValues();
    const rawVals = range.getValues();
    const formulas = range.getFormulas();
    const headerIdx = findHeaderIdx_(displayVals);
    const headerRow = headerIdx + 1;
    const firstDataRow = headerIdx + 2;

    const betRows = [];
    for (let i = headerIdx + 1; i < displayVals.length; i++) {
      const betId = String(displayVals[i][0] || "").trim();
      if (!betId.startsWith("BET-")) continue;
      betRows.push({
        betNum: parseBetNum_(betId),
        raw: rawVals[i].slice(0, 16),
        formula: formulas[i].slice(0, 16),
      });
    }

    if (betRows.length === 0) {
      Logger.log("No BET-XXX rows found.");
      return;
    }

    // Sort DESCENDING (newest BET-XXX at row firstDataRow, BET-001 at bottom)
    betRows.sort((a, b) => b.betNum - a.betNum);

    const outRows = [];
    for (let idx = 0; idx < betRows.length; idx++) {
      const r = firstDataRow + idx;
      const item = betRows[idx];
      const rowOut = [];
      for (let c = 0; c < 16; c++) {
        rowOut.push(item.raw[c] !== undefined ? item.raw[c] : "");
      }
      // Col C (idx 2): Standardize CBB / NCAAB -> NCAAM
      rowOut[2] = normalizeSport_(rowOut[2]);
      // Col J (idx 9): Potential Payout formula
      rowOut[9] = '=IF(OR(ISBLANK(I' + r + '), ISBLANK(G' + r + '), I' + r + '="", G' + r + '=""), "", IF(G' + r + '>0, ROUND(I' + r + '*(1+G' + r + '/100), 2), ROUND(I' + r + '*(1+100/ABS(G' + r + ')), 2)))';
      // Col L (idx 11): Preserve hardcoded partial cashout return if non-formula number; otherwise standard formula
      const hadFormulaL = Boolean(item.formula[11]);
      if (hadFormulaL || item.raw[11] === "" || item.raw[11] === null) {
        rowOut[11] = '=IF(K' + r + '="Won", J' + r + ', IF(K' + r + '="Lost", 0, IF(K' + r + '="Push", I' + r + ', "")))';
      }
      // Col M (idx 12): Preserve hardcoded partial cashout net P/L if non-formula number; otherwise standard formula
      const hadFormulaM = Boolean(item.formula[12]);
      if (hadFormulaM || item.raw[12] === "" || item.raw[12] === null) {
        rowOut[12] = '=IF(OR(K' + r + '="", K' + r + '="Pending"), "", IF(K' + r + '="Lost", -I' + r + ', IF(ISNUMBER(L' + r + '), L' + r + '-I' + r + ', "")))';
      }
      // Col N (idx 13): Order-proof newest-first Running Bankroll formula (sums from this row down to BET-001)
      rowOut[13] = '=IF(OR(ISBLANK(I' + r + '), I' + r + '=""), "", ROUND(100 + SUM(M' + r + ':M), 2))';
      outRows.push(rowOut);
    }

    // Relax any strict Data Validation rules on data rows (and standardize Col C Sport dropdown to NCAAM)
    const maxDataRows = Math.max(outRows.length, ws.getMaxRows() - firstDataRow + 1);
    ws.getRange(firstDataRow, 1, maxDataRows, 16).clearDataValidations();
    const sportRule = SpreadsheetApp.newDataValidation()
      .requireValueInList(["CFB", "NFL", "NBA", "NCAAM", "MLB", "NHL", "Soccer", "EPL", "UCL", "LALIGA", "ATP", "WTA", "Multi-Sport", "Other"], true)
      .setAllowInvalid(true)
      .build();
    ws.getRange(firstDataRow, 3, maxDataRows, 1).setDataValidation(sportRule);
    const resultRule = SpreadsheetApp.newDataValidation()
      .requireValueInList(["Pending", "Won", "Lost", "Push"], true)
      .setAllowInvalid(true)
      .build();
    ws.getRange(firstDataRow, 11, maxDataRows, 1).setDataValidation(resultRule);

    // Write sorted newest-first rows starting right under the header
    ws.getRange(firstDataRow, 1, outRows.length, 16).setValues(outRows);

    // Clear any leftover trailing rows below the compacted table
    const lastExistingRow = ws.getLastRow();
    const newLastRow = firstDataRow + outRows.length - 1;
    if (lastExistingRow > newLastRow) {
      ws.getRange(newLastRow + 1, 1, lastExistingRow - newLastRow, 16).clearContent();
    }

    // Anchor summary formulas in Rows 1..(headerRow-1) from firstDataRow -> headerRow so inserting new rows at top never shifts them out
    const topRange = ws.getRange(1, 1, headerIdx, Math.min(16, ws.getLastColumn()));
    const topFormulas = topRange.getFormulas();
    const rangeRe = new RegExp("(\\$?[A-P])\\$?" + firstDataRow + ":(\\$?[A-P])(?![0-9])", "g");
    const fixedRangeRe = new RegExp("(\\$?[A-P])\\$?" + firstDataRow + ":(\\$?[A-P])\\$?(\\d+)", "g");
    for (let r = 0; r < topFormulas.length; r++) {
      for (let c = 0; c < topFormulas[r].length; c++) {
        const f = topFormulas[r][c];
        if (!f) continue;
        // Fix A5 (Settled Bankroll) if it looked up the bottom of Col N
        if (r === 4 && c === 0 && (/LOOKUP|INDEX|OFFSET/i.test(f) || /\bN\d/i.test(f))) {
          ws.getRange(5, 1).setFormula("=ROUND(100 + SUM(M" + headerRow + ":M), 2)");
          Logger.log("Updated A5 formula -> =ROUND(100 + SUM(M" + headerRow + ":M), 2)");
          continue;
        }
        // Anchor SUM/SUMIF/SUMIFS/COUNTIF/COUNTIFS ranges to headerRow (ignores text headers safely)
        if (/(?:SUM|COUNTIF)/i.test(f) && !/COUNTA\(/i.test(f)) {
          let updated = f.replace(rangeRe, "$1" + headerRow + ":$2");
          updated = updated.replace(fixedRangeRe, "$1" + headerRow + ":$2$3");
          if (updated !== f) {
            ws.getRange(r + 1, c + 1).setFormula(updated);
            Logger.log("Anchored summary cell R" + (r + 1) + "C" + (c + 1) + ": " + f + " -> " + updated);
          }
        }
      }
    }

    SpreadsheetApp.flush();
    const afterData = buildDashboardData_();
    Logger.log(
      "Migration complete! Reversed " + outRows.length + " bets (Top: " + outRows[0][0] + ", Bottom: " + outRows[outRows.length - 1][0] + "). " +
      "Settled Bankroll Before: $" + beforeBankroll.toFixed(2) + " | After: $" + afterData.bankroll.toFixed(2)
    );
  } finally {
    lock.releaseLock();
  }
}

function downloadTelegramFileBase64_(botToken, fileId) {
  try {
    const r1 = UrlFetchApp.fetch("https://api.telegram.org/bot" + botToken + "/getFile?file_id=" + encodeURIComponent(fileId), { muteHttpExceptions: true });
    if (r1.getResponseCode() !== 200) return null;
    const j1 = JSON.parse(r1.getContentText());
    const filePath = j1 && j1.result && j1.result.file_path;
    if (!filePath) return null;
    const r2 = UrlFetchApp.fetch("https://api.telegram.org/file/bot" + botToken + "/" + filePath, { muteHttpExceptions: true });
    if (r2.getResponseCode() !== 200) return null;
    return Utilities.base64Encode(r2.getContent());
  } catch (e) {
    return null;
  }
}

function sendLiveStatusTelegram_(botToken, chatId) {
  const d = buildDashboardData_();
  const lines = d.pending_tickets.map(p => "• *" + p.bet_id + "* ($" + p.stake.toFixed(2) + ") — " + p.selections + " (" + p.odds + ")");
  const msg = [
    "📊 *Live Challenge Tracker Status*",
    "Settled Bankroll: *$" + d.bankroll.toFixed(2) + "* | Pending: *$" + d.pending_total.toFixed(2) + "* | Avail: *$" + d.available_cash.toFixed(2) + "*",
    "",
    "*Active Pending (" + d.pending_tickets.length + "):*",
    lines.length ? lines.join("\n") : "• None",
  ].join("\n");
  sendTelegramMessage_(botToken, chatId, msg);
}

function sendTelegramReceipt_(trackerWs, notes, header) {
  const botToken = getProp_("TELEGRAM_BOT_TOKEN");
  const chatId = getProp_("TELEGRAM_CHAT_ID");
  if (!botToken || !chatId) return;
  const d = buildDashboardData_();
  const msg = [
    header || "📋 *Spreadsheet Updated:*",
    notes.join("\n"),
    "",
    "💰 *Bankroll:* $" + d.bankroll.toFixed(2) + " | *Pending:* $" + d.pending_total.toFixed(2) + " | *Avail:* $" + d.available_cash.toFixed(2) + " | *Active:* " + d.pending_tickets.length,
  ].join("\n");
  sendTelegramMessage_(botToken, chatId, msg);
}

function sendTelegramMessage_(botToken, chatId, text) {
  try {
    UrlFetchApp.fetch("https://api.telegram.org/bot" + botToken + "/sendMessage", {
      method: "post",
      contentType: "application/json",
      muteHttpExceptions: true,
      payload: JSON.stringify({
        chat_id: chatId,
        text: text,
        parse_mode: "Markdown",
        disable_web_page_preview: true,
      }),
    });
  } catch (e) {}
}

function answerCallback_(botToken, callbackId, text) {
  try {
    UrlFetchApp.fetch("https://api.telegram.org/bot" + botToken + "/answerCallbackQuery", {
      method: "post",
      contentType: "application/json",
      muteHttpExceptions: true,
      payload: JSON.stringify({ callback_query_id: callbackId, text: text }),
    });
  } catch (e) {}
}

// ============================================================================
// SMART GAME-FINISH AUTO-SETTLER (Dynamic Finish Triggers + 15m Watchdog)
// ============================================================================

const ESPN_LEAGUE_ENDPOINTS_ = {
  CFB: { path: "football/college-football", groups: "80" },
  NCAAF: { path: "football/college-football", groups: "80" },
  NFL: { path: "football/nfl", groups: null },
  NBA: { path: "basketball/nba", groups: null },
  NCAAM: { path: "basketball/mens-college-basketball", groups: "50" },
  NCAAB: { path: "basketball/mens-college-basketball", groups: "50" },
  CBB: { path: "basketball/mens-college-basketball", groups: "50" },
  NHL: { path: "hockey/nhl", groups: null },
  MLB: { path: "baseball/mlb", groups: null },
  EPL: { path: "soccer/eng.1", groups: null },
  SOCCER: { path: "soccer/eng.1", groups: null },
  UCL: { path: "soccer/uefa.champions", groups: null },
  LALIGA: { path: "soccer/esp.1", groups: null },
  "LA LIGA": { path: "soccer/esp.1", groups: null },
};

const ALLOWED_SETTLER_TAGS_ = [
  "WIN: Correlated Home Favorite + Alt Total Cushion",
  "WIN: Fatigue / Back-to-Back Fade",
  "WIN: Trench / Pace Mismatch",
  "WIN: Disciplined Straight / Floor Play",
  "FAIL: Totals Blowout / Late Garbage Time",
  "FAIL: Road Favorite Upset (Parlay Bust)",
  "FAIL: Hook / Half-Point Variance",
  "FAIL: Juice Parlay / Multi-Leg Bust",
];

/**
 * 1-Click Setup: Installs the lightweight 15-minute watchdog trigger (exits in ~50ms when 0 bets are pending)
 * and schedules exact one-shot finish-time triggers for all currently pending bets.
 */
function setupAutoSettlerTriggers() {
  ensureWatchdogTrigger_();
  const ss = SpreadsheetApp.getActiveSpreadsheet();
  const ws = ss.getSheetByName(TRACKER_SHEET_NAME) || ss.getSheets()[0];
  const state = getSheetState_(ws);
  scheduleFinishTriggers_(state.pending);
  Logger.log("Auto-settler triggers active! Pending bets scheduled: " + state.pending.length);
}

function removeAutoSettlerTriggers() {
  const triggers = ScriptApp.getProjectTriggers();
  let removed = 0;
  for (let i = 0; i < triggers.length; i++) {
    if (triggers[i].getHandlerFunction() === "checkAndAutoSettle") {
      ScriptApp.deleteTrigger(triggers[i]);
      removed++;
    }
  }
  PropertiesService.getScriptProperties().deleteProperty("SCHEDULED_FINISH_TIMES");
  Logger.log("Removed " + removed + " checkAndAutoSettle trigger(s).");
}

function ensureWatchdogTrigger_() {
  const triggers = ScriptApp.getProjectTriggers();
  const hasRepeating = triggers.some(t =>
    t.getHandlerFunction() === "checkAndAutoSettle" &&
    t.getTriggerSource() === ScriptApp.TriggerSource.CLOCK &&
    !isOneShotTrigger_(t)
  );
  if (!hasRepeating) {
    ScriptApp.newTrigger("checkAndAutoSettle").timeBased().everyMinutes(15).create();
  }
}

function isOneShotTrigger_(trigger) {
  // Repeating triggers have no saved timestamp in our SCHEDULED_FINISH_TIMES map
  const map = getScheduledFinishMap_();
  return Boolean(map[trigger.getUniqueId()]);
}

function getScheduledFinishMap_() {
  try {
    return JSON.parse(getProp_("SCHEDULED_FINISH_TIMES") || "{}");
  } catch (e) {
    return {};
  }
}

function saveScheduledFinishMap_(map) {
  PropertiesService.getScriptProperties().setProperty("SCHEDULED_FINISH_TIMES", JSON.stringify(map));
}

function cleanupExpiredOneShotTriggers_() {
  const nowMs = Date.now();
  const map = getScheduledFinishMap_();
  const triggers = ScriptApp.getProjectTriggers();
  const liveIds = {};
  for (let i = 0; i < triggers.length; i++) {
    const t = triggers[i];
    const id = t.getUniqueId();
    liveIds[id] = true;
    if (map[id] && map[id] < nowMs - 5 * 60 * 1000) {
      try { ScriptApp.deleteTrigger(t); } catch (e) {}
      delete map[id];
    }
  }
  Object.keys(map).forEach(id => {
    if (!liveIds[id]) delete map[id];
  });
  saveScheduledFinishMap_(map);
}

function estimateFinishDate_(bet) {
  const sel = String(bet.selections || "");
  let m = sel.match(/(\d{1,2}):(\d{2})\s*(AM|PM)/i);
  let ampm = m ? m[3].toUpperCase() : "";
  if (!m) {
    m = sel.match(/Window\s*\d+\s*:\s*(\d{1,2}):(\d{2})/i);
    if (!m) return null;
  }

  let hour = parseInt(m[1], 10);
  const minute = parseInt(m[2], 10);
  const sp = normalizeSport_(bet.sport || "").toUpperCase();
  if (!ampm) {
    if ((sp === "EPL" || sp === "UCL" || sp === "LALIGA" || sp === "SOCCER") && hour >= 7 && hour <= 11) {
      ampm = "AM";
    } else {
      ampm = "PM";
    }
  }
  if (ampm === "PM" && hour !== 12) hour += 12;
  if (ampm === "AM" && hour === 12) hour = 0;

  const dateStr = String(bet.date || Utilities.formatDate(new Date(), TIMEZONE, "yyyy-MM-dd")).trim();
  const dm = dateStr.match(/^(\d{4})-(\d{2})-(\d{2})$/);
  if (!dm) return null;

  // Build America/New_York offset cleanly (handles EST -05:00 and EDT -04:00)
  const probe = new Date(parseInt(dm[1], 10), parseInt(dm[2], 10) - 1, parseInt(dm[3], 10), 12, 0, 0);
  const tzOffset = Utilities.formatDate(probe, TIMEZONE, "XXX"); // e.g. "-05:00" or "-04:00"
  const hh = String(hour).padStart(2, "0");
  const mm = String(minute).padStart(2, "0");
  const startDate = new Date(dateStr + "T" + hh + ":" + mm + ":00" + tzOffset);
  if (isNaN(startDate.getTime())) return null;

  let durationMin = 195; // default 3h 15m
  if (sp === "EPL" || sp === "UCL" || sp === "LALIGA" || sp === "SOCCER") durationMin = 135; // 2h 15m
  else if (sp === "NBA" || sp === "NHL" || sp === "NCAAM" || sp === "CBB" || sp === "ATP" || sp === "WTA") durationMin = 165; // 2h 45m
  else if (sp === "CFB" || sp === "NCAAF" || sp === "NFL" || sp === "MLB") durationMin = 225; // 3h 45m

  return new Date(startDate.getTime() + durationMin * 60 * 1000);
}

function scheduleFinishTriggers_(bets) {
  if (!bets || bets.length === 0) return;
  cleanupExpiredOneShotTriggers_();
  ensureWatchdogTrigger_();

  const nowMs = Date.now();
  const map = getScheduledFinishMap_();
  const existingTimes = Object.values(map);

  for (let i = 0; i < bets.length; i++) {
    const finishDate = estimateFinishDate_(bets[i]);
    if (!finishDate) continue;
    const finishMs = finishDate.getTime();
    if (finishMs <= nowMs + 2 * 60 * 1000) continue; // Already past or imminent (watchdog handles)
    // Skip if another one-shot trigger is already within +/- 10 minutes
    const alreadyNear = existingTimes.some(ts => Math.abs(ts - finishMs) < 10 * 60 * 1000);
    if (alreadyNear) continue;
    // Stay comfortably under Apps Script's 20-trigger cap
    if (ScriptApp.getProjectTriggers().length >= 16) break;

    const trig = ScriptApp.newTrigger("checkAndAutoSettle").timeBased().at(finishDate).create();
    map[trig.getUniqueId()] = finishMs;
    existingTimes.push(finishMs);
  }
  saveScheduledFinishMap_(map);
}

/**
 * Dashboard API action: triggered when user taps "Settle Refresh" in the web app.
 * Grades any completed ESPN games for pending bets, recalculates remaining bets' wager amounts
 * for the day when the bankroll changes, and optionally dispatches daily_curator.yml on GitHub.
 */
function handleSettleBetsApi_(body) {
  body = body || {};
  return runAutoSettlementCore_({
    forceRecalc: true,
    notifyTelegram: body.notify_telegram !== false,
    stage: body.stage || "settler",
  });
}

/**
 * Trigger handler: checks ESPN only for pending bets' sports/dates.
 * Grades immediately with Gemini when a pending game goes FINAL, updates the sheet,
 * recalculates remaining bets for the day if bankroll changed, sends a Telegram receipt,
 * and optionally dispatches daily_curator.yml if GITHUB_PAT is set.
 */
function checkAndAutoSettle() {
  runAutoSettlementCore_({
    forceRecalc: false,
    notifyTelegram: true,
    stage: "settler",
  });
}

function runAutoSettlementCore_(opts) {
  opts = opts || {};
  const lock = LockService.getScriptLock();
  if (!lock.tryLock(opts.forceRecalc ? 20000 : 15000)) {
    if (opts.forceRecalc) {
      return { ok: false, error: "Another settlement or sync operation is currently in progress. Try again in a moment." };
    }
    return null;
  }
  try {
    cleanupExpiredOneShotTriggers_();
    const ss = SpreadsheetApp.getActiveSpreadsheet();
    const ws = ss.getSheetByName(TRACKER_SHEET_NAME) || ss.getSheets()[0];
    const beforeDash = buildDashboardData_();
    const prevBankroll = beforeDash.bankroll;
    const state = getSheetState_(ws);

    let updatedCount = 0;
    let wins = 0;
    let losses = 0;
    let pushes = 0;
    const settledLines = [];

    if (state.pending.length > 0) {
      const completedGames = fetchCompletedEspnGames_(state.pending);
      if (completedGames.length > 0) {
        const settlements = gradePendingBetsWithGemini_(state.pending, completedGames);
        if (settlements && settlements.length > 0) {
          const freshState = getSheetState_(ws);
          for (let i = 0; i < settlements.length; i++) {
            const s = settlements[i];
            const betId = String(s.bet_id || "").trim();
            const newRes = String(s.result || "Pending").trim();
            if (newRes !== "Won" && newRes !== "Lost" && newRes !== "Push") continue;

            const rIdx = betId ? findRowByBetId_(freshState.allVals, freshState.headerIdx, betId) : parseInt(s.row_index, 10);
            if (!rIdx || rIdx <= freshState.headerIdx + 1) continue;

            // Double-check still Pending so we never re-grade
            const curStatus = String(freshState.allVals[rIdx - 1][10] || "").trim().toLowerCase();
            if (curStatus !== "pending") continue;

            ws.getRange("K" + rIdx).setValue(newRes);
            const note = String(s.verification_note || "").trim();
            if (note) {
              const oldNote = String(freshState.allVals[rIdx - 1][14] || "").trim();
              ws.getRange("O" + rIdx).setValue((oldNote ? oldNote + " | " : "") + "[Settled: " + note + "]");
            }
            const tag = String(s.edge_tag || "").trim();
            if (tag && ALLOWED_SETTLER_TAGS_.indexOf(tag) !== -1) {
              ws.getRange("P" + rIdx).setValue(tag);
            }

            if (newRes === "Won") wins++;
            else if (newRes === "Lost") losses++;
            else pushes++;

            const icon = newRes === "Won" ? "🟢" : (newRes === "Lost" ? "🔴" : "⚪");
            settledLines.push(icon + " *" + betId + "* (" + newRes + ") — " + note);
            updatedCount++;
          }
        }
      }
    }

    if (updatedCount > 0) {
      SpreadsheetApp.flush();
    }

    let afterDash = buildDashboardData_();
    const bankrollChanged = Math.abs(afterDash.bankroll - prevBankroll) >= 0.01;
    let adjustedPlays = [];

    if (updatedCount > 0 || bankrollChanged || opts.forceRecalc) {
      adjustedPlays = recalculateCuratorFeedInSheet_(ss, afterDash);
      afterDash = buildDashboardData_();
    }

    let ghTriggered = false;
    if (updatedCount > 0) {
      const receiptLines = settledLines.slice();
      if (adjustedPlays && adjustedPlays.length > 0) {
        receiptLines.push("");
        receiptLines.push("🔄 *Adjusted Wagers for Remaining Bets Today ($" + afterDash.bankroll.toFixed(2) + " BR):*");
        for (let a = 0; a < adjustedPlays.length; a++) {
          const ap = adjustedPlays[a];
          const wasTxt = (ap.changed && ap.old_stake > 0) ? (" • was $" + ap.old_stake.toFixed(2)) : "";
          receiptLines.push("• *" + ap.selection + "* — *$" + ap.new_stake.toFixed(2) + "* (" + ap.wager_pct + "% BR" + wasTxt + ")");
        }
      }
      if (opts.notifyTelegram !== false) {
        const header = "✅ *Auto-Settlement Complete* (" + wins + "W - " + losses + "L" + (pushes ? " - " + pushes + "P" : "") + ")";
        sendTelegramReceipt_(ws, receiptLines, header);
      }
      ghTriggered = triggerGithubRefresh_(opts.stage || "settler");
    } else if (opts.forceRecalc) {
      ghTriggered = triggerGithubRefresh_(opts.stage || "settler");
    }

    return {
      ok: true,
      settled_count: updatedCount,
      settled_lines: settledLines,
      prev_bankroll: prevBankroll,
      new_bankroll: afterDash.bankroll,
      bankroll_changed: bankrollChanged,
      adjusted_plays: adjustedPlays,
      github_triggered: ghTriggered,
      dashboard: afterDash,
    };
  } finally {
    lock.releaseLock();
  }
}

function fetchCompletedEspnGames_(pendingBets) {
  const neededSports = {};
  const datesSet = {};
  const now = new Date();
  datesSet[Utilities.formatDate(now, TIMEZONE, "yyyyMMdd")] = true;
  datesSet[Utilities.formatDate(new Date(now.getTime() - 24 * 3600 * 1000), TIMEZONE, "yyyyMMdd")] = true;

  const pendingText = pendingBets.map(b => (b.sport + " " + b.selections).toLowerCase()).join(" ");
  const hasPropKw = /(rebound|assist|point|shot|sog|goal|pra|over |under )/i.test(pendingText);

  for (let i = 0; i < pendingBets.length; i++) {
    const sp = String(pendingBets[i].sport || "").toUpperCase();
    if (ESPN_LEAGUE_ENDPOINTS_[sp]) {
      neededSports[sp] = ESPN_LEAGUE_ENDPOINTS_[sp];
    } else if (sp === "MULTI-SPORT" || !sp) {
      ["CFB", "NFL", "NBA", "NHL", "NCAAM", "EPL", "UCL", "LALIGA"].forEach(k => { neededSports[k] = ESPN_LEAGUE_ENDPOINTS_[k]; });
    }
    const cleanD = String(pendingBets[i].date || "").replace(/-/g, "");
    if (/^\d{8}$/.test(cleanD)) {
      datesSet[cleanD] = true;
    }
  }

  const completedMatches = [];
  const seenEventIds = {};
  const sportsKeys = Object.keys(neededSports);
  const dateKeys = Object.keys(datesSet);

  for (let s = 0; s < sportsKeys.length; s++) {
    const league = sportsKeys[s];
    const info = neededSports[league];
    for (let d = 0; d < dateKeys.length; d++) {
      let url = "https://site.api.espn.com/apis/site/v2/sports/" + info.path + "/scoreboard?dates=" + dateKeys[d];
      if (info.groups) url += "&groups=" + info.groups + "&limit=500";
      try {
        const resp = UrlFetchApp.fetch(url, { muteHttpExceptions: true });
        if (resp.getResponseCode() !== 200) continue;
        const events = (JSON.parse(resp.getContentText()).events) || [];
        for (let e = 0; e < events.length; e++) {
          const ev = events[e];
          const evId = String(ev.id || "");
          if (evId && seenEventIds[league + ":" + evId]) continue;
          const stType = (ev.status && ev.status.type) || {};
          if (!stType.completed) continue;

          const comp = (ev.competitions && ev.competitions[0]) || null;
          const competitors = (comp && comp.competitors) || [];
          if (competitors.length < 2) continue;
          const home = competitors.find(c => c.homeAway === "home");
          const away = competitors.find(c => c.homeAway === "away");
          if (!home || !away) continue;

          const hTeam = home.team || {};
          const aTeam = away.team || {};
          const tokens = [
            hTeam.shortDisplayName, hTeam.name, hTeam.displayName, hTeam.abbreviation,
            aTeam.shortDisplayName, aTeam.name, aTeam.displayName, aTeam.abbreviation,
          ].map(t => String(t || "").toLowerCase()).filter(t => t.length >= 3);

          const isRelevant = tokens.some(tok => pendingText.indexOf(tok) !== -1);
          if (!isRelevant) continue;

          if (evId) seenEventIds[league + ":" + evId] = true;
          const hScore = parseInt(parseFloat(home.score || "0"), 10) || 0;
          const aScore = parseInt(parseFloat(away.score || "0"), 10) || 0;
          const rec = {
            league: league,
            date: dateKeys[d],
            matchup: (aTeam.displayName || "") + " @ " + (hTeam.displayName || ""),
            away_team: aTeam.displayName || "",
            away_short: String(aTeam.shortDisplayName || "").toLowerCase(),
            away_score: aScore,
            home_team: hTeam.displayName || "",
            home_short: String(hTeam.shortDisplayName || "").toLowerCase(),
            home_score: hScore,
            total_points: hScore + aScore,
            completed: true,
            status: stType.description || stType.state || "Final",
          };
          if (hasPropKw && evId && (league === "NBA" || league === "NHL" || league === "NCAAM" || league === "CBB")) {
            const box = fetchEspnBoxscorePlayers_(info.path, evId, league);
            if (box && Object.keys(box).length > 0) rec.player_boxscore = box;
          }
          completedMatches.push(rec);
        }
      } catch (err) {
        // Continue checking other leagues/dates
      }
    }
  }
  return completedMatches;
}

function fetchEspnBoxscorePlayers_(path, eventId, league) {
  const out = {};
  try {
    const resp = UrlFetchApp.fetch("https://site.api.espn.com/apis/site/v2/sports/" + path + "/summary?event=" + encodeURIComponent(eventId), { muteHttpExceptions: true });
    if (resp.getResponseCode() !== 200) return out;
    const players = ((JSON.parse(resp.getContentText()).boxscore || {}).players) || [];
    for (let t = 0; t < players.length; t++) {
      const groups = players[t].statistics || [];
      for (let g = 0; g < groups.length; g++) {
        const labels = (groups[g].labels || []).map(l => String(l).toUpperCase());
        const athletes = groups[g].athletes || [];
        for (let a = 0; a < athletes.length; a++) {
          const name = (athletes[a].athlete && athletes[a].athlete.displayName) || "";
          const vals = athletes[a].stats || [];
          if (!name || vals.length !== labels.length) continue;
          const map = {};
          for (let k = 0; k < labels.length; k++) map[labels[k]] = vals[k];
          if (league === "NHL" && (map.G !== undefined || map.S !== undefined)) {
            const gl = parseInt(map.G || 0, 10) || 0;
            const as = parseInt(map.A || 0, 10) || 0;
            const sog = parseInt(map.S || map.SOG || 0, 10) || 0;
            out[name] = { G: gl, A: as, PTS: gl + as, SOG: sog };
          } else if ((league === "NBA" || league === "NCAAM" || league === "CBB") && map.PTS !== undefined) {
            const pts = parseInt(map.PTS || 0, 10) || 0;
            const reb = parseInt(map.REB || 0, 10) || 0;
            const ast = parseInt(map.AST || 0, 10) || 0;
            out[name] = { PTS: pts, REB: reb, AST: ast, PRA: pts + reb + ast };
          }
        }
      }
    }
  } catch (e) {}
  return out;
}

function gradeStraightBetDeterministic_(bet, completedGames) {
  const bType = String(bet.bet_type || "").toLowerCase();
  if (bType.indexOf("parlay") !== -1 || bType.indexOf("sgp") !== -1) return null;
  const sel = String(bet.selections || "").trim();
  if (!sel || sel.indexOf(" + ") !== -1) return null;
  if (/\b(?:1h|1st\s*half|first\s*half|points|rebounds|assists|shots|sog|goals|pra|yards|touchdown)\b/i.test(sel)) return null;

  let selClean = sel.replace(/\([^)]*\)/g, "").trim();
  if (selClean.indexOf("—") !== -1) {
    selClean = selClean.split("—").pop().trim();
  } else if (selClean.indexOf("–") !== -1 && selClean.split("–")[0].indexOf("@") !== -1) {
    selClean = selClean.split("–").pop().trim();
  }
  const fullSelL = sel.toLowerCase();
  const selL = selClean.toLowerCase();
  const sp = normalizeSport_(bet.sport || "").toUpperCase();

  function aliasScore_(textL, fullName, shortName) {
    let sc = 0;
    if (fullName && textL.indexOf(fullName) !== -1) {
      sc = Math.max(sc, 100 + fullName.length);
    }
    if (shortName && shortName.length >= 3) {
      const escShort = shortName.replace(/[.*+?^${}()|[\]\\]/g, "\\$&");
      if (new RegExp("\\b" + escShort + "\\b").test(textL)) {
        sc = Math.max(sc, 50 + shortName.length);
      } else if (textL.indexOf(shortName) !== -1) {
        sc = Math.max(sc, 20 + shortName.length);
      }
    }
    return sc;
  }

  let matched = null;
  let side = null;
  let bestTotalScore = 0;
  for (let i = 0; i < completedGames.length; i++) {
    const g = completedGames[i];
    if (!g.completed) continue;
    const gLeague = normalizeSport_(g.league || "").toUpperCase();
    if (sp && sp !== "MULTI-SPORT" && gLeague && gLeague !== sp) continue;
    const hName = String(g.home_team || "").toLowerCase();
    const aName = String(g.away_team || "").toLowerCase();
    const hShort = String(g.home_short || "").toLowerCase();
    const aShort = String(g.away_short || "").toLowerCase();
    const hScorePick = aliasScore_(selL, hName, hShort);
    const aScorePick = aliasScore_(selL, aName, aShort);
    if (hScorePick === 0 && aScorePick === 0) continue;
    const oppBonus = hScorePick >= aScorePick ? aliasScore_(fullSelL, aName, aShort) : aliasScore_(fullSelL, hName, hShort);
    const totalScore = Math.max(hScorePick, aScorePick) + oppBonus;
    if (totalScore > bestTotalScore) {
      bestTotalScore = totalScore;
      matched = g;
      if (hScorePick > aScorePick) side = "home";
      else if (aScorePick > hScorePick) side = "away";
      else side = null;
    }
  }
  if (!matched) return null;

  const hSc = Number(matched.home_score || 0);
  const aSc = Number(matched.away_score || 0);
  const tot = hSc + aSc;
  const scoreStr = matched.away_team + " " + aSc + " - " + matched.home_team + " " + hSc;

  const mOu = selClean.match(/\b(over|under)\s+(\d+(?:\.\d+)?)\b/i);
  if (mOu) {
    const dir = mOu[1].toLowerCase();
    const line = parseFloat(mOu[2]);
    let res = "Lost";
    if (Math.abs(tot - line) < 1e-9) res = "Push";
    else if ((dir === "over" && tot > line) || (dir === "under" && tot < line)) res = "Won";
    return {
      row_index: bet.row_index,
      bet_id: bet.bet_id,
      result: res,
      edge_tag: res === "Won" ? "WIN: Disciplined Straight / Floor Play" : (res === "Lost" ? "FAIL: Totals Blowout / Late Garbage Time" : ""),
      verification_note: scoreStr + " (Total " + tot + " vs " + dir + " " + line + ").",
    };
  }

  if (!side) return null;
  const mySc = side === "home" ? hSc : aSc;
  const oppSc = side === "home" ? aSc : hSc;
  const myTeam = side === "home" ? matched.home_team : matched.away_team;

  if (/\b(?:ml|moneyline|to\s+win)\b/i.test(selClean)) {
    const isSoccer = (sp === "EPL" || sp === "UCL" || sp === "LALIGA" || sp === "LA LIGA" || sp === "SOCCER" || matched.league === "EPL" || matched.league === "UCL" || matched.league === "LALIGA");
    let res = "Lost";
    if (mySc > oppSc) res = "Won";
    else if (mySc === oppSc && !isSoccer) res = "Push";
    return {
      row_index: bet.row_index,
      bet_id: bet.bet_id,
      result: res,
      edge_tag: res === "Won" ? "WIN: Disciplined Straight / Floor Play" : (res === "Lost" ? "FAIL: Hook / Half-Point Variance" : ""),
      verification_note: scoreStr + " (" + myTeam + " ML).",
    };
  }

  const mSp = selClean.match(/(?:^|\s)([+-]\d+(?:\.\d+)?)(?:\s|$)/);
  if (mSp || /\bpk\b/i.test(selClean)) {
    const spread = mSp ? parseFloat(mSp[1]) : 0.0;
    const adj = mySc + spread;
    let res = "Lost";
    if (Math.abs(adj - oppSc) < 1e-9) res = "Push";
    else if (adj > oppSc) res = "Won";
    return {
      row_index: bet.row_index,
      bet_id: bet.bet_id,
      result: res,
      edge_tag: res === "Won" ? "WIN: Disciplined Straight / Floor Play" : (res === "Lost" ? "FAIL: Hook / Half-Point Variance" : ""),
      verification_note: scoreStr + " (" + myTeam + " " + (spread >= 0 ? "+" : "") + spread + ": " + adj + " vs " + oppSc + ").",
    };
  }
  return null;
}

function gradePendingBetsWithGemini_(pendingBets, completedGames) {
  const gradedById = {};
  const remainingForGemini = [];

  for (let i = 0; i < pendingBets.length; i++) {
    const b = pendingBets[i];
    const bid = String(b.bet_id || "").trim();
    const det = gradeStraightBetDeterministic_(b, completedGames);
    if (det && bid) {
      gradedById[bid] = det;
    } else {
      remainingForGemini.push(b);
    }
  }

  const apiKey = getProp_("GEMINI_API_KEY");
  if (remainingForGemini.length > 0 && apiKey) {
    const prompt = [
      "You are a deterministic sportsbook settlement auditor.",
      "Verify each pending bet against the official completed ESPN scoreboard results below.",
      "GRADING RULES:",
      "1. Parlay/SGP is Won ONLY if every leg is completed and won; Lost if ANY leg completed and lost; else Pending.",
      "2. Keep status Pending if a game is not present in the completed ESPN data.",
      "3. Totals (Over/Under): compare total_points vs line; exact tie on whole number = Push.",
      "4. Moneylines (ML / TO WIN): selected team score > opponent score. For Soccer/EPL/UCL 3-way ML, a draw is Lost.",
      "5. Point spreads (e.g. -7.5, +4.5, -7.0): (selected_team_score + spread) vs opponent_score; > = Won, < = Lost, == = Push.",
      "6. Player props: check player_boxscore stats strictly against the line.",
      "7. Pick best matching WIN:/FAIL: tag from ALLOWED_EDGE_TAGS (or \"\" for Pending/Push).",
      "",
      "ALLOWED_EDGE_TAGS: " + JSON.stringify(ALLOWED_SETTLER_TAGS_),
      "PENDING BETS: " + JSON.stringify(remainingForGemini),
      "COMPLETED ESPN GAMES: " + JSON.stringify(completedGames),
      "",
      "Respond ONLY with JSON: {\"settlements\": [{\"row_index\": 17, \"bet_id\": \"BET-052\", \"result\": \"Won|Lost|Push|Pending\", \"edge_tag\": \"...\", \"verification_note\": \"Short score proof\"}]}",
    ].join("\n");

    const liveModels = getLiveGeminiModels_(apiKey);
    for (let i = 0; i < liveModels.length; i++) {
      const model = liveModels[i];
      try {
        const url = "https://generativelanguage.googleapis.com/v1beta/models/" + model + ":generateContent?key=" + encodeURIComponent(apiKey);
        const resp = UrlFetchApp.fetch(url, {
          method: "post",
          contentType: "application/json",
          muteHttpExceptions: true,
          payload: JSON.stringify({
            contents: [{ parts: [{ text: prompt }] }],
            generationConfig: { responseMimeType: "application/json", temperature: 0.0 },
          }),
        });
        if (resp.getResponseCode() !== 200) continue;
        const json = JSON.parse(resp.getContentText());
        const outText = json && json.candidates && json.candidates[0] && json.candidates[0].content && json.candidates[0].content.parts && json.candidates[0].content.parts[0] && json.candidates[0].content.parts[0].text;
        if (outText) {
          const geminiList = JSON.parse(outText).settlements || [];
          for (let j = 0; j < geminiList.length; j++) {
            const s = geminiList[j];
            const bid = String(s.bet_id || "").trim();
            const res = String(s.result || "").trim();
            if (bid && !gradedById[bid] && (res === "Won" || res === "Lost" || res === "Push")) {
              gradedById[bid] = s;
            }
          }
          break;
        }
      } catch (e) {}
    }
  }

  return Object.keys(gradedById).map(k => gradedById[k]);
}

function triggerGithubRefresh_(stage) {
  const pat = getProp_("GITHUB_PAT");
  if (!pat) return false;
  const repo = getProp_("GITHUB_REPO") || "iannuzzi8100/betting-curator";
  try {
    const resp = UrlFetchApp.fetch("https://api.github.com/repos/" + repo + "/actions/workflows/daily_curator.yml/dispatches", {
      method: "post",
      contentType: "application/json",
      muteHttpExceptions: true,
      headers: {
        Authorization: "Bearer " + pat,
        Accept: "application/vnd.github+json",
      },
      payload: JSON.stringify({ ref: "main", inputs: { stage: stage || "settler" } }),
    });
    const code = resp.getResponseCode();
    return code >= 200 && code < 300;
  } catch (e) {
    return false;
  }
}

// ============================================================================
// UTILITY HELPERS
// ============================================================================

function normalizeSport_(sport) {
  const s = String(sport || "").trim();
  const u = s.toUpperCase();
  if (u === "CBB" || u === "NCAAB" || u === "NCAAM" || u === "MEN'S COLLEGE BASKETBALL" || u === "COLLEGE BASKETBALL") {
    return "NCAAM";
  }
  if (u === "LALIGA" || u === "LA LIGA" || u === "LA_LIGA" || u === "SPANISH LA LIGA" || u === "ESP.1") {
    return "LALIGA";
  }
  if (u === "UCL" || u === "CHAMPIONS LEAGUE" || u === "UEFA CHAMPIONS LEAGUE") {
    return "UCL";
  }
  return s;
}

function getSheetState_(trackerWs) {
  const allVals = trackerWs.getDataRange().getDisplayValues();
  const headerIdx = findHeaderIdx_(allVals);
  const pending = [];
  const recent = [];
  for (let idx = headerIdx + 1; idx < allVals.length; idx++) {
    const r = allVals[idx];
    if (!r || !String(r[0] || "").trim().startsWith("BET-")) continue;
    const item = {
      row_index: idx + 1,
      bet_id: String(r[0]).trim(),
      date: String(r[1] || "").trim(),
      sport: normalizeSport_(r[2]),
      bet_type: String(r[3] || "").trim(),
      selections: String(r[5] || "").trim(),
      odds: String(r[6] || "").trim(),
      stake: String(r[8] || "").trim(),
      result: String(r[10] || "").trim(),
    };
    recent.push(item);
    if (item.result.toLowerCase() === "pending") pending.push(item);
  }
  recent.sort((a, b) => parseBetNum_(a.bet_id) - parseBetNum_(b.bet_id));
  return { allVals: allVals, headerIdx: headerIdx, pending: pending, recent: recent.slice(-10) };
}

function parseBetNum_(betId) {
  const m = String(betId || "").match(/BET-(\d+)/i);
  return m ? parseInt(m[1], 10) : 0;
}

function findHeaderIdx_(allRows) {
  for (let i = 0; i < Math.min(allRows.length, 30); i++) {
    const r = allRows[i];
    if (r.indexOf("Bet ID") !== -1 && r.indexOf("Result") !== -1) return i;
  }
  return 15;
}

function findRowByBetId_(allVals, headerIdx, betId) {
  for (let i = headerIdx + 1; i < allVals.length; i++) {
    if (allVals[i] && String(allVals[i][0] || "").trim() === betId) return i + 1;
  }
  return null;
}

function getProp_(key) {
  return PropertiesService.getScriptProperties().getProperty(key) || "";
}

function verifyDashboardPin_(pin) {
  const expected = getProp_("DASHBOARD_PIN");
  if (!expected) return false;
  return String(pin || "").trim() === String(expected).trim();
}

function parseNum_(val, fallback) {
  if (val === null || val === undefined || val === "") return fallback || 0.0;
  let s = String(val).replace(/[$,%\s]/g, "");
  if (s.startsWith("(") && s.endsWith(")")) s = "-" + s.slice(1, -1);
  const n = parseFloat(s);
  return isNaN(n) ? (fallback || 0.0) : n;
}

function cleanFloat_(val, fallback) {
  return parseNum_(val, fallback);
}

function cleanInt_(val, fallback) {
  if (val === null || val === undefined || val === "") return fallback;
  const s = String(val).replace(/[+,\s]/g, "");
  const n = parseInt(parseFloat(s), 10);
  return isNaN(n) ? fallback : n;
}

function round1_(n) { return Math.round(n * 10) / 10; }
function round2_(n) { return Math.round(n * 100) / 100; }

function jsonOut_(obj) {
  return ContentService.createTextOutput(JSON.stringify(obj)).setMimeType(ContentService.MimeType.JSON);
}
