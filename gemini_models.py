"""
Centralized, version-aware Gemini Flash model resolver shared across curator.py,
settler.py, bet_logger.py, and check_gemini_models.py.

Resolution order:
1. Live `client.models.list()` discovery (automatically detects brand-new Gemini 3.x/4.x Flash releases
   and excludes deprecated / non-text models), ranked newest-first with verified-working manifest boost.
2. Verified manifest `gemini_models.json` (auto-refreshed twice weekly by `check_gemini_models.py`).
3. Safe built-in fallback list if neither live discovery nor manifest is available.
"""

import json
import os
import re

MANIFEST_PATH = os.path.join(os.path.dirname(os.path.abspath(__file__)), "gemini_models.json")

SKIP_KEYWORDS = (
    "embedding",
    "image",
    "audio",
    "tts",
    "pro",
    "thinking",
    "deep-research",
    "robotics",
    "computer-use",
    "veo",
    "imagen",
    "learnlm",
    "live",
    "native-audio",
    "gemma",
    "1.0",
    "1.5",
)

FALLBACK_MODELS = [
    "gemini-3.6-flash",
    "gemini-3.5-flash",
    "gemini-3.1-flash-lite",
    "gemini-3-flash-preview",
    "gemini-flash-latest",
    "gemini-2.0-flash",
]


def load_manifest(path=MANIFEST_PATH):
    """Loads verified Gemini model metadata from `gemini_models.json` if present."""
    try:
        if os.path.exists(path):
            with open(path, "r", encoding="utf-8") as f:
                data = json.load(f)
            if isinstance(data, dict):
                return data
    except Exception:
        pass
    return {}


def is_eligible_flash_model(model_name):
    """Returns True if `model_name` is a general-purpose text/multimodal Gemini Flash model."""
    low = str(model_name or "").replace("models/", "").strip().lower()
    if not low or "gemini" not in low or "flash" not in low:
        return False
    if any(k in low for k in SKIP_KEYWORDS):
        return False
    return True


def _model_rank_key(model_name, verified_set=None, verified_rank=None, prefer_lite=False):
    """
    Produces a deterministic descending sort key for Gemini Flash models:
    - Verified working models (from recent live probe) first
    - Highest semantic version (e.g. 4.0 > 3.8 > 3.5 > 3.1 > 3.0 > 2.5 > 2.0)
    - Stability tier: GA stable (3) > -latest alias (2) > -preview (1) > -exp (0)
    - Lite vs Standard preference (standard preferred by default; lite preferred when prefer_lite=True)
    """
    low = str(model_name or "").replace("models/", "").strip().lower()
    is_ver = 1 if (verified_set and low in verified_set) else 0

    # Parse version number: e.g., gemini-3.6-flash -> (3, 6), gemini-3-flash-preview -> (3, 0), gemini-flash-latest -> (3, 0)
    m_ver = re.search(r"gemini-(\d+)(?:\.(\d+))?", low)
    if m_ver:
        maj = int(m_ver.group(1))
        mnr = int(m_ver.group(2)) if m_ver.group(2) is not None else 0
    elif "latest" in low:
        maj, mnr = 3, 0
    else:
        maj, mnr = 0, 0

    # Deprioritize legacy 2.5 / 2.0 behind 3.x+
    if "-exp" in low or "experimental" in low:
        stability = 0
    elif "-preview" in low:
        stability = 1
    elif "-latest" in low:
        stability = 2
    else:
        stability = 3

    is_lite = 1 if "lite" in low else 0
    lite_score = is_lite if prefer_lite else (1 - is_lite)

    # Preserve verified probe order as a gentle tiebreaker
    ver_tie = -(verified_rank[low]) if (verified_rank and low in verified_rank) else -999

    return (is_ver, maj, mnr, stability, lite_score, ver_tie, low)


def rank_flash_models(model_names, verified_models=None, prefer_lite=False):
    """Filters and ranks a collection of Gemini model IDs newest-first."""
    uniq = []
    seen = set()
    for raw in (model_names or []):
        clean = str(raw or "").replace("models/", "").strip()
        low = clean.lower()
        if not clean or low in seen or not is_eligible_flash_model(clean):
            continue
        seen.add(low)
        uniq.append(clean)

    ver_list = [str(m).replace("models/", "").strip().lower() for m in (verified_models or []) if m]
    ver_set = set(ver_list)
    ver_rank = {m: idx for idx, m in enumerate(ver_list)}

    return sorted(
        uniq,
        key=lambda m: _model_rank_key(m, verified_set=ver_set, verified_rank=ver_rank, prefer_lite=prefer_lite),
        reverse=True,
    )


def discover_live_flash_models(client):
    """Calls `client.models.list()` and returns all eligible Gemini Flash model IDs."""
    if client is None:
        return []
    live = []
    try:
        for m in client.models.list():
            actions = getattr(m, "supported_actions", None) or []
            if actions and "generateContent" not in actions:
                continue
            name = str(getattr(m, "name", "") or "").replace("models/", "").strip()
            if is_eligible_flash_model(name):
                live.append(name)
    except Exception:
        return []
    return live


def get_flash_models(client=None, max_models=6, prefer_lite=False, manifest_path=MANIFEST_PATH):
    """
    Returns an ordered list of up to `max_models` best Gemini Flash model IDs.
    Combines live `client.models.list()` discovery (if available) with verified health-check
    results in `gemini_models.json` so all pipeline stages automatically adopt new Gemini releases
    and skip deprecated models without manual code edits.
    """
    manifest = load_manifest(manifest_path)
    verified = manifest.get("verified_flash_models") or []
    dead = {
        str(k).replace("models/", "").strip().lower()
        for k, v in (manifest.get("probe_results") or {}).items()
        if str(v or "").startswith("404") or "NOT_FOUND" in str(v or "") or "no longer available" in str(v or "").lower()
    }

    live = discover_live_flash_models(client)
    pool = []
    if live:
        # Exclude models explicitly known to return 404 NOT_FOUND on this API key
        pool = [m for m in live if m.lower() not in dead]
        # Keep verified models in pool in case a valid alias wasn't listed verbatim
        for vm in verified:
            if vm.lower() not in {x.lower() for x in pool} and vm.lower() not in dead:
                pool.append(vm)
    elif verified:
        pool = [m for m in verified if m.lower() not in dead]
    else:
        pool = [m for m in FALLBACK_MODELS if m.lower() not in dead]

    ranked = rank_flash_models(pool, verified_models=verified, prefer_lite=prefer_lite)
    if not ranked:
        ranked = list(FALLBACK_MODELS)
    return ranked[:max(1, int(max_models or 6))]
