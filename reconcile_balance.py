import datetime
import json
import os
import gspread
from google.oauth2.service_account import Credentials


def _get_tracker_ws():
    gcp_sa = os.environ.get("GCP_SA_KEY") or os.environ.get("GCP_SERVICE_ACCOUNT_JSON") or ""
    sheet_id = (
        os.environ.get("SHEET_ID")
        or os.environ.get("MASTER_SHEET_ID")
        or os.environ.get("SPREADSHEET_ID")
        or os.environ.get("TRACKER_SHEET_ID")
        or os.environ.get("GOOGLE_SHEET_ID")
        or "1TClaBQb82kDz1ddgileMesO3IZ3ePrAp-8G-ScxYkP8"
    )
    scopes = ["https://www.googleapis.com/auth/spreadsheets"]
    if gcp_sa:
        creds = Credentials.from_service_account_info(json.loads(gcp_sa), scopes=scopes)
    else:
        creds = Credentials.from_service_account_file("credentials.json", scopes=scopes)
    gc = gspread.authorize(creds)
    sh = gc.open_by_key(sheet_id)
    return sh.worksheets()[0]


def _parse_num(val):
    if val is None:
        return 0.0
    s = str(val).replace("$", "").replace(",", "").replace("+", "").strip()
    if s.startswith("(") and s.endswith(")"):
        s = "-" + s[1:-1].strip()
    try:
        return float(s)
    except Exception:
        return 0.0


def _bet_num(bid):
    try:
        return int(str(bid).strip().split("-")[1])
    except Exception:
        return 0


def build_adjustment_row(bet_id, cur_row, date_str, delta, note=""):
    delta_r = round(float(delta), 2)
    sgn = "+" if delta_r >= 0 else "-"
    note_str = note or f"Hard Rock Cash Reconciliation ({sgn}${abs(delta_r):.2f})"
    return [
        bet_id,
        date_str,
        "Adjustment",
        "Adjustment",
        "Balance Sync",
        "Hard Rock Cash Reconciliation",
        0,
        "0.00U",
        0,
        delta_r,
        "Adjustment",
        delta_r,
        delta_r,
        f"=ROUND(100 + SUM(M{cur_row}:M), 2)",
        note_str,
        "",
    ]


def reconcile_sheet_balance(delta=None, target_cash=None, note=""):
    ws = _get_tracker_ws()
    all_vals = ws.get_all_values()
    header_idx = next((i for i, r in enumerate(all_vals) if "Bet ID" in r and "Result" in r), 15)

    est_tz = datetime.timezone(datetime.timedelta(hours=-5))
    today_str = datetime.datetime.now(est_tz).strftime("%Y-%m-%d")

    # If target_cash reconciliation is re-run on the same day and the top row is already
    # a same-day Adjustment row, replace it in-place rather than stacking duplicate adjustments.
    replace_top_adj = False
    top_adj_bet_id = None
    top_idx = header_idx + 1
    if delta is None and target_cash is not None and top_idx < len(all_vals):
        top_r = all_vals[top_idx]
        if (
            top_r
            and str(top_r[0]).strip().startswith("BET-")
            and len(top_r) > 10
            and str(top_r[1]).strip() == today_str
            and str(top_r[10]).strip().lower() == "adjustment"
        ):
            replace_top_adj = True
            top_adj_bet_id = str(top_r[0]).strip()

    max_bet_num = 0
    total_net_pl = 0.0
    pending_total = 0.0
    for idx, r in enumerate(all_vals[header_idx + 1 :], start=header_idx + 1):
        if not r or not str(r[0]).strip().startswith("BET-"):
            continue
        bn = _bet_num(r[0])
        if bn > max_bet_num:
            max_bet_num = bn
        if replace_top_adj and idx == top_idx:
            continue
        res_l = str(r[10]).strip().lower() if len(r) > 10 else ""
        stake = _parse_num(r[8]) if len(r) > 8 else 0.0
        net_pl = _parse_num(r[12]) if len(r) > 12 else 0.0
        if res_l == "pending":
            pending_total += stake
        elif res_l in ("won", "lost", "adjustment", "bonus", "promo"):
            total_net_pl += net_pl

    cur_br = round(100.0 + total_net_pl, 2)
    cur_cash = round(cur_br - pending_total, 2)

    if delta is None and target_cash is not None:
        delta = round(float(target_cash) - cur_cash, 2)

    insert_row = header_idx + 2
    if delta is None or abs(float(delta)) < 0.01:
        if replace_top_adj:
            ws.delete_rows(insert_row)
            print(f"Removed unneeded same-day adjustment {top_adj_bet_id} (cur_br=${cur_br:.2f}, cash=${cur_cash:.2f}).")
        else:
            print(f"No cash reconciliation needed (cur_br=${cur_br:.2f}, pending=${pending_total:.2f}, cash=${cur_cash:.2f}).")
        return None

    delta_r = round(float(delta), 2)
    if replace_top_adj and top_adj_bet_id:
        bet_id = top_adj_bet_id
        row_payload = build_adjustment_row(bet_id, insert_row, today_str, delta_r, note=note)
        ws.update(range_name=f"A{insert_row}:P{insert_row}", values=[row_payload], value_input_option="USER_ENTERED")
        action_word = "Updated"
    else:
        bet_id = f"BET-{max_bet_num + 1:03d}"
        row_payload = build_adjustment_row(bet_id, insert_row, today_str, delta_r, note=note)
        ws.insert_row(row_payload, index=insert_row, value_input_option="USER_ENTERED")
        action_word = "Inserted"

    new_br = round(cur_br + delta_r, 2)
    new_cash = round(cur_cash + delta_r, 2)
    print(
        f"{action_word} {bet_id} Adjustment ({delta_r:+.2f}) at row {insert_row}. "
        f"Bankroll: ${cur_br:.2f} -> ${new_br:.2f} | Available Cash: ${cur_cash:.2f} -> ${new_cash:.2f}"
    )
    return {"bet_id": bet_id, "delta": delta_r, "new_br": new_br, "new_cash": new_cash}


def void_bets_in_sheet(bet_ids):
    """Delete specified BET-XXX row(s) cleanly (bottom-to-top) for full-refund cashouts/voids."""
    targets = {str(b).strip().upper() for b in (bet_ids or []) if str(b).strip()}
    if not targets:
        return []
    ws = _get_tracker_ws()
    all_vals = ws.get_all_values()
    header_idx = next((i for i, r in enumerate(all_vals) if "Bet ID" in r and "Result" in r), 15)

    matches = []
    for idx, r in enumerate(all_vals[header_idx + 1 :], start=header_idx + 2):
        if not r:
            continue
        bid = str(r[0]).strip().upper()
        if bid in targets:
            sel = str(r[5]).strip() if len(r) > 5 else ""
            stake = _parse_num(r[8]) if len(r) > 8 else 0.0
            matches.append((idx, bid, sel, stake))

    removed = []
    for r_idx, bid, sel, stake in sorted(matches, key=lambda x: x[0], reverse=True):
        ws.delete_rows(r_idx)
        print(f"Removed {bid} (row {r_idx}, stake=${stake:.2f}, {sel}) — full refund / void.")
        removed.append(bid)
    if not removed:
        print(f"No matching rows found for VOID_BET_ID={sorted(targets)}.")
    return removed


def main():
    raw_void = str(os.environ.get("VOID_BET_ID", "") or "").strip()
    if raw_void:
        void_ids = [x.strip() for x in raw_void.split(",") if x.strip()]
        void_bets_in_sheet(void_ids)

    raw_delta = str(os.environ.get("RECONCILE_DELTA", "") or "").strip()
    raw_target = str(os.environ.get("RECONCILE_TARGET_CASH", "") or "").strip()
    note = str(os.environ.get("RECONCILE_NOTE", "") or "").strip()

    delta = _parse_num(raw_delta) if raw_delta else None
    target_cash = _parse_num(raw_target) if raw_target else None
    if delta is None and target_cash is None:
        if not raw_void:
            print("VOID_BET_ID, RECONCILE_DELTA, and RECONCILE_TARGET_CASH all empty; skipping.")
        return
    reconcile_sheet_balance(delta=delta, target_cash=target_cash, note=note)


if __name__ == "__main__":
    main()
