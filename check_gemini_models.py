"""
Periodic Gemini Model Discovery & Health-Check Script.

Runs on a twice-weekly GitHub Actions schedule (Mon & Thu 7:45 AM EST) and on-demand via
`stage=check_models` to:
1. Discover all active Gemini Flash models from `client.models.list()` (automatically picking up
   new Gemini 3.x / 4.x releases).
2. Live-probe the top ranked candidates with a minimal 1-token smoke test to verify real
   callable availability (filtering out 404 deprecated models and 503 broken endpoints).
3. Persist the verified ranked list into `gemini_models.json` so `curator.py`, `settler.py`,
   and `bet_logger.py` always use the newest verified-working models.
4. Send a concise Telegram alert whenever the primary model changes, a brand-new Gemini version
   is adopted, or zero models pass the live probe.
"""

import datetime
import json
import os
import requests
from dotenv import load_dotenv
from google import genai
from google.genai import types

import gemini_models

load_dotenv()

GEMINI_API_KEY = os.environ.get("GEMINI_API_KEY") or os.environ.get("GOOGLE_API_KEY") or ""
TELEGRAM_BOT_TOKEN = os.environ.get("TELEGRAM_BOT_TOKEN") or ""
TELEGRAM_CHAT_ID = os.environ.get("TELEGRAM_CHAT_ID") or ""


def _send_telegram(msg):
    if not TELEGRAM_BOT_TOKEN or not TELEGRAM_CHAT_ID:
        print("Telegram dry-run (no credentials):\n" + msg)
        return False
    try:
        r = requests.post(
            f"https://api.telegram.org/bot{TELEGRAM_BOT_TOKEN}/sendMessage",
            data={"chat_id": TELEGRAM_CHAT_ID, "text": msg},
            timeout=12,
        )
        return r.status_code == 200
    except Exception as exc:
        print(f"Telegram alert failed: {exc}")
        return False


def _probe_model(client, model_id):
    """Runs a minimal 1-token generateContent probe. Returns (ok: bool, status_str: str)."""
    try:
        resp = client.models.generate_content(
            model=model_id,
            contents="Reply with OK",
            config=types.GenerateContentConfig(max_output_tokens=64, temperature=0.0),
        )
        if resp and (resp.text or "").strip():
            return True, "OK"
        return False, "EMPTY_RESPONSE"
    except Exception as exc:
        err = str(exc)
        if "404" in err or "NOT_FOUND" in err:
            return False, f"404 NOT_FOUND: {err[:120]}"
        if "503" in err or "UNAVAILABLE" in err:
            return False, f"503 UNAVAILABLE: {err[:120]}"
        if "429" in err or "RESOURCE_EXHAUSTED" in err:
            return False, f"429 QUOTA: {err[:120]}"
        return False, f"ERR: {type(exc).__name__}: {err[:120]}"


def run_model_health_check(manifest_path=gemini_models.MANIFEST_PATH, max_probes=8, notify_on_change=True):
    if not GEMINI_API_KEY:
        print("check_gemini_models: GEMINI_API_KEY missing; skipping health check.", flush=True)
        return None

    est_now = datetime.datetime.now(datetime.timezone(datetime.timedelta(hours=-5)))
    ts_str = est_now.strftime("%Y-%m-%d %I:%M %p EST")

    prev_manifest = gemini_models.load_manifest(manifest_path)
    prev_verified = prev_manifest.get("verified_flash_models") or []
    prev_primary = prev_verified[0] if prev_verified else None

    client = genai.Client(api_key=GEMINI_API_KEY)
    discovered_raw = gemini_models.discover_live_flash_models(client)
    ranked_discovered = gemini_models.rank_flash_models(discovered_raw)

    if not ranked_discovered:
        ranked_discovered = list(gemini_models.FALLBACK_MODELS)

    print(f"Discovered {len(ranked_discovered)} eligible Gemini Flash model(s): {ranked_discovered[:10]}", flush=True)

    probe_results = {}
    verified_ok = []
    for mid in ranked_discovered[:max_probes]:
        ok, status = _probe_model(client, mid)
        probe_results[mid] = status
        print(f"  Probe {mid:28s} -> {'PASS' if ok else 'FAIL'} ({status})", flush=True)
        if ok:
            verified_ok.append(mid)

    # Re-rank verified models cleanly newest-first
    verified_ranked = gemini_models.rank_flash_models(verified_ok)
    new_primary = verified_ranked[0] if verified_ranked else None

    new_manifest = {
        "updated_at": ts_str,
        "primary_model": new_primary or "",
        "verified_flash_models": verified_ranked,
        "all_discovered_flash_models": ranked_discovered[:15],
        "probe_results": probe_results,
    }

    with open(manifest_path, "w", encoding="utf-8") as f:
        json.dump(new_manifest, f, indent=2)
        f.write("\n")

    print(f"Updated {manifest_path}: primary={new_primary} | verified={verified_ranked}", flush=True)

    # Notify Telegram only if something meaningful changed OR if zero models passed
    if notify_on_change:
        if not verified_ranked:
            _send_telegram(
                f"⚠️ Gemini Model Health Check ({ts_str})\n\n"
                f"0/{min(len(ranked_discovered), max_probes)} Gemini Flash models responded to live probe.\n"
                f"Deterministic fallback curator remains active. Top errors:\n"
                + "\n".join(f"• {k}: {v[:80]}" for k, v in list(probe_results.items())[:4])
            )
        elif prev_primary != new_primary or set(verified_ranked[:3]) != set(prev_verified[:3]):
            old_lbl = prev_primary or "(initial check)"
            _send_telegram(
                f"🤖 Gemini Model Auto-Update ({ts_str})\n\n"
                f"Primary Flash Model: {old_lbl} -> {new_primary}\n"
                f"Verified Active Pool: {', '.join(verified_ranked[:5])}\n"
                f"Auto-synced across Curator, Settler & Bet Logger."
            )

    return new_manifest


if __name__ == "__main__":
    run_model_health_check()
