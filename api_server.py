"""
FastAPI – most łączący dashboard (core_analysis) ze stroną Lovable.
Uruchomienie lokalne:
  export POLYGON_API_KEY="twoj_klucz"
  uvicorn api_server:app --host 0.0.0.0 --port 8000 --reload
"""

from __future__ import annotations

import os
import time
import threading
from typing import Any, Dict, List, Optional

from fastapi import Depends, FastAPI, Header, HTTPException, Query, Request
from fastapi.responses import Response
from fastapi.middleware.cors import CORSMiddleware
from pydantic import BaseModel, Field

import auth_plans as auth

# --- import logiki analitycznej (bez GUI) ---
import core_analysis as core

API_BUILD = "public-sample-v1"
PRECOMPUTE_GEN = "hide-hit35-v1"
import hybrid_engine as hybrid
import report_engine as reports
import gov_contracts as gov
import congress_trades as congress
import ai_brief
import ai_full

# Klucz: najpierw ENV (produkcja), potem stała z core
if os.environ.get("TWELVE_DATA_API_KEY"):
    core.TWELVE_DATA_API_KEY = os.environ["TWELVE_DATA_API_KEY"].strip()
    core.POLYGON_API_KEY = core.TWELVE_DATA_API_KEY
elif os.environ.get("POLYGON_API_KEY"):
    core.POLYGON_API_KEY = os.environ["POLYGON_API_KEY"].strip()
    core.TWELVE_DATA_API_KEY = core.POLYGON_API_KEY

app = FastAPI(
    title="FinDash Analysis API",
    description="API pod frontend Lovable – prognozy 1M/3M, fundamenty, perspektywa 3Y.",
    version="1.0.0",
)

# Domeny Lovable + lokalny preview. Na produkcji dopisz swoją domenę.
DEFAULT_ORIGINS = [
    "http://localhost:5173",
    "http://localhost:3000",
    "http://127.0.0.1:5173",
    "https://lovable.dev",
    "https://lovable.app",
]
extra = os.environ.get("CORS_ORIGINS", "")
allow_origins = DEFAULT_ORIGINS + [o.strip() for o in extra.split(",") if o.strip()]
# W MVP często wygodniej: "*" (bez credentials). Na produkcję zawęź listę.
if os.environ.get("CORS_ALLOW_ALL", "1") == "1":
    allow_origins = ["*"]

app.add_middleware(
    CORSMiddleware,
    allow_origins=allow_origins,
    allow_credentials=False,
    allow_methods=["*"],
    allow_headers=["*"],
)


# ---------------------------------------------------------------------------
# Auth + plany (Demo / Standard / Pro)
# ---------------------------------------------------------------------------
def _client_ip(request: Request) -> str:
    """IP za proxy (Render) z X-Forwarded-For."""
    xff = request.headers.get("x-forwarded-for") or request.headers.get("X-Forwarded-For")
    if xff:
        return xff.split(",")[0].strip()
    xri = request.headers.get("x-real-ip") or request.headers.get("X-Real-IP")
    if xri:
        return xri.strip()
    try:
        if request.client and request.client.host:
            return str(request.client.host)
    except Exception:
        pass
    return "unknown"



# Krótki cache profilu po tokenie – bez tego każde /analyze = JWT + Supabase + IP
_PROFILE_MEM_CACHE: Dict[str, Any] = {}
_PROFILE_MEM_TTL = float(os.environ.get("PROFILE_CACHE_TTL", "120"))  # sekundy
_PROFILE_MEM_LOCK = threading.Lock()


def _profile_cache_get(token: str) -> Optional[Dict[str, Any]]:
    import hashlib
    key = hashlib.sha256(token.encode("utf-8")).hexdigest()[:40]
    with _PROFILE_MEM_LOCK:
        row = _PROFILE_MEM_CACHE.get(key)
        if not row:
            return None
        if time.time() - row["ts"] > _PROFILE_MEM_TTL:
            _PROFILE_MEM_CACHE.pop(key, None)
            return None
        return dict(row["prof"])


def _profile_cache_set(token: str, prof: Dict[str, Any]) -> None:
    import hashlib
    key = hashlib.sha256(token.encode("utf-8")).hexdigest()[:40]
    with _PROFILE_MEM_LOCK:
        _PROFILE_MEM_CACHE[key] = {"ts": time.time(), "prof": dict(prof)}
        if len(_PROFILE_MEM_CACHE) > 500:
            oldest = sorted(_PROFILE_MEM_CACHE.items(), key=lambda kv: kv[1]["ts"])[:100]
            for k, _ in oldest:
                _PROFILE_MEM_CACHE.pop(k, None)


async def get_profile(
    request: Request,
    authorization: Optional[str] = Header(None),
    x_dev_email: Optional[str] = Header(None, alias="X-Dev-Email"),
) -> Dict[str, Any]:
    """
    Wymaga Bearer <supabase_access_token> gdy AUTH_REQUIRED=1.
    Lokalnie: DEV_AUTH_BYPASS=1 + nagłówek X-Dev-Email.
    Przy autentycznym userze: rejestracja / kontrola zaufanego IP.
    """
    if not auth.AUTH_REQUIRED:
        # NIGDY pro na produkcji — bez logowania tylko demo
        return {
            "id": "anonymous",
            "email": None,
            "plan": "demo",
            "analyze_count": 0,
            "analyze_month": auth._month_key(),
        }

    # Dev bypass
    if auth.DEV_AUTH_BYPASS and x_dev_email:
        uid = "dev-" + str(abs(hash(x_dev_email.lower().strip())) % (10**12))
        prof = auth.ensure_profile(uid, email=x_dev_email.strip())
        try:
            return auth.apply_trusted_ip(prof, _client_ip(request))
        except PermissionError as e:
            raise HTTPException(status_code=403, detail=str(e))

    if not authorization or not authorization.lower().startswith("bearer "):
        raise HTTPException(
            status_code=401,
            detail="Login required (Authorization: Bearer <token>).",
        )
    token = authorization.split(" ", 1)[1].strip()
    cached_prof = _profile_cache_get(token)
    if cached_prof is not None:
        # Egzekucja dat także na cache (period_end może minąć w trakcie TTL)
        try:
            cached_prof = auth.enforce_subscription_access(dict(cached_prof))
        except Exception as e:
            print("enforce cached profile", e)
        return cached_prof
    try:
        user = auth.verify_supabase_jwt(token)
    except Exception as e:
        raise HTTPException(status_code=401, detail=f"Invalid token: {e}")
    try:
        prof = auth.ensure_profile(user["id"], email=user.get("email"))
        # Trusted IP tylko co cache miss (nie przy każdym analyze)
        try:
            prof = auth.apply_trusted_ip(prof, _client_ip(request))
        except PermissionError as e:
            raise HTTPException(status_code=403, detail=str(e))
        # Subskrypcja: period_end / canceled → demo zanim wpuszczimy do API
        try:
            prof = auth.enforce_subscription_access(dict(prof))
        except Exception as e:
            print("enforce profile", e)
        _profile_cache_set(token, prof)
        return prof
    except HTTPException:
        raise
    except Exception as e:
        raise HTTPException(status_code=500, detail=f"Profile: {e}")


def _gate(prof: Dict[str, Any], feature: str) -> None:
    try:
        auth.require_feature(prof, feature)
    except PermissionError as e:
        raise HTTPException(status_code=403, detail=str(e))


class AnalyzeResponse(BaseModel):
    ticker: str
    horizon: str
    days_forward: int
    current_price: Optional[float] = None
    price_as_of: Optional[str] = None  # data ostatniego zamknięcia (Polygon daily)
    predicted_price: Optional[float] = None
    predicted_change_pct: Optional[float] = None
    direction: str = "NEUTRAL"
    rsi: Optional[float] = None
    sector: str = "Unknown"
    fundamental_rating: Optional[str] = None
    combined_score: Optional[float] = None
    hit_rate: Optional[float] = None
    mae: Optional[float] = None
    n_significant: Optional[int] = None
    cached: Optional[bool] = None
    analyze_remaining: Optional[int] = None
    plan: Optional[str] = None
    disclaimer: str = (
        "To narzędzie analityczne, nie rekomendacja inwestycyjna. "
        "Forecasts are based on a historical model and do not account for random events."
    )


class RankingItem(BaseModel):
    ticker: str
    current_price: Optional[float] = None
    predicted_change_pct: Optional[float] = None
    direction: str = "NEUTRAL"
    sector: str = "Unknown"
    fundamental_rating: Optional[str] = None
    hit_rate: Optional[float] = None
    confidence: Optional[str] = None
    low_confidence: Optional[bool] = None


class RankingsResponse(BaseModel):
    horizon: str
    items: List[RankingItem]
    disclaimer: str = "Analytical tool, not investment advice."



def _confidence_from_hit(hit_rate: Optional[float]) -> Dict[str, Any]:
    """Map walk-forward Hit% → confidence for UI / ranking weight."""
    try:
        h = float(hit_rate) if hit_rate is not None else None
    except Exception:
        h = None
    if h is None:
        return {
            "confidence": "unknown",
            "low_confidence": False,
            "confidence_note": "Hit% unavailable for this window.",
            "rank_weight": 0.55,
        }
    if h < 40.0:
        return {
            "confidence": "low",
            "low_confidence": True,
            "confidence_note": "Low historical direction accuracy (Hit < 40%). Treat forecast as weak.",
            "rank_weight": 0.28,
        }
    if h < 55.0:
        return {
            "confidence": "moderate",
            "low_confidence": False,
            "confidence_note": "Moderate historical accuracy.",
            "rank_weight": 0.70,
        }
    return {
        "confidence": "high",
        "low_confidence": False,
        "confidence_note": "Solid historical direction accuracy.",
        "rank_weight": 1.0,
    }


def _ranking_sort_score(change_pct: Optional[float], hit_rate: Optional[float], order: str) -> float:
    """Quality-weighted score: weak Hit% cannot dominate Top by raw % alone."""
    try:
        chg = float(change_pct) if change_pct is not None else None
    except Exception:
        chg = None
    if chg is None:
        return -1e9 if order == "top" else 1e9
    conf = _confidence_from_hit(hit_rate)
    w = float(conf.get("rank_weight") or 0.55)
    # additional soft curve on hit
    try:
        h = float(hit_rate) if hit_rate is not None else 50.0
    except Exception:
        h = 50.0
    h = max(0.0, min(100.0, h))
    w *= 0.50 + 0.50 * (h / 100.0)
    return chg * w

def _horizon_days(horizon: str) -> int:
    """Trading-day horizons: 1M≈21, 3M≈63, 6M≈126."""
    h = (horizon or "1M").upper().strip()
    if h in ("6M", "6", "180", "126"):
        return 126
    if h in ("3M", "3", "90", "63"):
        return 63
    return 21


def _horizon_label(horizon: str) -> str:
    days = _horizon_days(horizon)
    if days >= 100:
        return "6M"
    if days > 30:
        return "3M"
    return "1M"


def _ai_horizon_label(horizon: str) -> str:
    """AI Brief tab only: 3M or 6M (default 3M)."""
    h = (horizon or "3M").upper().strip()
    if h in ("6M", "6", "180", "126") or h.startswith("6"):
        return "6M"
    return "3M"


def _safe_float(x: Any) -> Optional[float]:
    try:
        if x is None:
            return None
        v = float(x)
        if v != v:  # NaN
            return None
        return v
    except Exception:
        return None


# Cache (TTL sekundy). Bez tego Free tier Render często timeoutuje.
_ANALYZE_CACHE: Dict[str, Any] = {}

_ANALYZE_CACHE_TTL = int(os.environ.get("ANALYZE_CACHE_TTL", "3600"))  # 1h

# Signals: wynik skanu trzymany na serwerze – strona tylko czyta (komercyjnie)
# Hybrid stoi na świecach dziennych → 1h domyślnie; na produkcję można 6h/24h (SIGNALS_CACHE_TTL)

_FEATURE_CACHE: Dict[str, Any] = {}  # fund|PERSP|hybrid|report keys
_FEATURE_LOCK = threading.Lock()
_CACHE_ONLY = os.environ.get("CACHE_ONLY", "1") == "1"  # user paths NEVER call Twelve


def _feat_key(*parts: Any) -> str:
    return "|".join(str(p).upper() for p in parts)


def _feat_get(*parts: Any, max_age: Optional[float] = None) -> Optional[Dict[str, Any]]:
    key = _feat_key(*parts)
    with _FEATURE_LOCK:
        row = _FEATURE_CACHE.get(key)
    if not row or not isinstance(row.get("data"), dict):
        return None
    age = time.time() - float(row.get("ts") or 0)
    if max_age is not None and age > float(max_age):
        return None
    out = dict(row["data"])
    out["cached"] = True
    out["cache_age_sec"] = int(age)
    return out


def _feat_set(*parts: Any, data: Dict[str, Any]) -> Dict[str, Any]:
    key = _feat_key(*parts)
    payload = dict(data)
    payload["cached"] = True
    with _FEATURE_LOCK:
        _FEATURE_CACHE[key] = {"ts": time.time(), "data": payload}
        if len(_FEATURE_CACHE) > 800:
            oldest = sorted(_FEATURE_CACHE.items(), key=lambda kv: kv[1]["ts"])[:200]
            for k, _ in oldest:
                _FEATURE_CACHE.pop(k, None)
    return payload


def _cache_miss(what: str, ticker: str = "") -> HTTPException:
    tkr = f" for {ticker}" if ticker else ""
    return HTTPException(
        status_code=503,
        detail=(
            f"{what}{tkr} is not in server precompute cache yet. "
            "Data is filled only by the background worker — try again shortly."
        ),
    )

_SIGNALS_CACHE: Dict[str, Any] = {}
_SIGNALS_LOCK = threading.Lock()
_SIGNALS_CACHE_TTL = int(os.environ.get("SIGNALS_CACHE_TTL", "3600"))  # 1h

# Backtest forecast/strategy – ten sam model: licz raz, serwuj wielu userom
_BACKTEST_CACHE: Dict[str, Any] = {}
_BACKTEST_LOCK = threading.Lock()
_BACKTEST_CACHE_TTL = int(os.environ.get("BACKTEST_CACHE_TTL", "3600"))  # 1h



# ============================================================
# PRECOMPUTE + KEEP-ALIVE
# Nie zmienia silnika analizy – tylko woła _analyze_one w tle
# i trzyma wyniki gotowe dla Lovable.
# ============================================================
_PRECOMPUTE_ENABLED = os.environ.get("PRECOMPUTE_ENABLED", "1") == "1"
# Daily refresh by default (override with PRECOMPUTE_INTERVAL seconds)
_PRECOMPUTE_INTERVAL = int(os.environ.get("PRECOMPUTE_INTERVAL", "86400"))  # 24h
_PRECOMPUTE_PAUSE = float(os.environ.get("PRECOMPUTE_PAUSE", "0.5"))  # short gap only
# Serve even old forecasts (user sees last known price/prediction — never empty loading)
_PRECOMPUTE_SERVE_MAX_AGE = float(os.environ.get("PRECOMPUTE_SERVE_MAX_AGE", str(14 * 24 * 3600)))  # 14 dni
_PRECOMPUTE_STALE_REFRESH = float(os.environ.get("PRECOMPUTE_STALE_REFRESH", "86400"))  # daily
_PRECOMPUTE: Dict[str, Any] = {}  # LIVE cache served to users
_PRECOMPUTE_BUILD: Dict[str, Any] = {}  # staging — not served until full swap
_PRECOMPUTE_BUILDING = False  # when True, _pc_store writes to BUILD only
_PRECOMPUTE_LOCK = threading.Lock()
_PRECOMPUTE_DISK = os.path.join(os.path.dirname(__file__), "precompute_cache.json")
_PRECOMPUTE_DISK_LOADED = False
_BG_REFRESHING: set = set()
_BG_LOCK = threading.Lock()
_PRECOMPUTE_STATUS: Dict[str, Any] = {
    "running": False,
    "last_full_run_ts": None,
    "last_ticker": None,
    "last_error": None,
    "tickers_done": 0,
    "tickers_total": 0,
    "started_ts": None,
    "swap_mode": "daily-atomic",
    "last_swap_ts": None,
    "last_build_entries": 0,
}


def _pc_key(ticker: str, horizon_label: str) -> str:
    return f"{str(ticker).upper()}|{horizon_label}"


def _pc_disk_load() -> None:
    global _PRECOMPUTE_DISK_LOADED
    if _PRECOMPUTE_DISK_LOADED:
        return
    _PRECOMPUTE_DISK_LOADED = True
    try:
        if not os.path.isfile(_PRECOMPUTE_DISK):
            return
        import json as _json
        raw = _json.loads(open(_PRECOMPUTE_DISK, "r", encoding="utf-8").read())
        if not isinstance(raw, dict):
            return
        now = time.time()
        n = 0
        with _PRECOMPUTE_LOCK:
            for k, v in raw.items():
                if not isinstance(v, dict) or not isinstance(v.get("data"), dict):
                    continue
                ts = float(v.get("ts") or 0)
                if now - ts > _PRECOMPUTE_SERVE_MAX_AGE:
                    continue
                # ładuj WSZYSTKIE gen — po deployu ranking nie może być pusty (sama NVDA)
                _PRECOMPUTE[str(k)] = {
                    "ts": ts,
                    "gen": str(v.get("gen") or PRECOMPUTE_GEN),
                    "data": dict(v["data"]),
                }
                n += 1
        print(f"[precompute] disk loaded {n} entries")
    except Exception as e:
        print("[precompute] disk load:", e)


def _pc_disk_save() -> None:
    try:
        import json as _json
        with _PRECOMPUTE_LOCK:
            payload = {
                k: {
                    "ts": v.get("ts"),
                    "gen": v.get("gen") or PRECOMPUTE_GEN,
                    "data": v.get("data"),
                }
                for k, v in _PRECOMPUTE.items()
                if isinstance(v, dict) and isinstance(v.get("data"), dict)
            }
        with open(_PRECOMPUTE_DISK, "w", encoding="utf-8") as f:
            _json.dump(payload, f, ensure_ascii=False, default=str)
    except Exception as e:
        print("[precompute] disk save:", e)


def _pc_store(ticker: str, horizon_label: str, data: Dict[str, Any]) -> None:
    """Store forecast. During daily rebuild writes only to BUILD (users still see LIVE)."""
    global _PRECOMPUTE_BUILDING
    _pc_disk_load()
    entry = {
        "ts": time.time(),
        "gen": PRECOMPUTE_GEN,
        "data": dict(data),
    }
    key = _pc_key(ticker, horizon_label)
    with _PRECOMPUTE_LOCK:
        if _PRECOMPUTE_BUILDING:
            _PRECOMPUTE_BUILD[key] = entry
            # Always publish to LIVE immediately — deploy must not leave UI empty for hours
            _PRECOMPUTE[key] = entry
        else:
            _PRECOMPUTE[key] = entry
    try:
        _pc_disk_save()
    except Exception:
        pass


def _pc_swap_build_to_live(*, min_ratio: float = 0.85) -> bool:
    """
    Atomically publish BUILD → LIVE only when enough entries were rebuilt.
    Returns True if swap happened. On failure LIVE is unchanged (no empty UI).
    """
    global _PRECOMPUTE_BUILDING
    with _PRECOMPUTE_LOCK:
        build = dict(_PRECOMPUTE_BUILD)
        n_build = len(build)
        # Expected: all tickers × 1M+3M (and any other keys already in build)
        expected = max(len(_ticker_list_for_precompute()) * 2, 1)
        ok = n_build >= int(expected * min_ratio)
        if not ok:
            print(
                f"[precompute] NO SWAP — build incomplete {n_build}/{expected} "
                f"(users keep previous forecasts)"
            )
            _PRECOMPUTE_STATUS["last_error"] = (
                f"build incomplete {n_build}/{expected} — live cache kept"
            )
            _PRECOMPUTE_STATUS["last_build_entries"] = n_build
            return False
        # Atomic publish: overlay build onto live (keys not in build stay as old fallback)
        for k, v in build.items():
            _PRECOMPUTE[k] = v
        _PRECOMPUTE_STATUS["last_swap_ts"] = time.time()
        _PRECOMPUTE_STATUS["last_build_entries"] = n_build
        print(f"[precompute] SWAP live ← build entries={n_build} (atomic publish)")
    try:
        _pc_disk_save()
    except Exception as e:
        print("[precompute] disk save after swap:", e)
    return True


def _pc_get(
    ticker: str,
    horizon_label: str,
    max_age: Optional[float] = None,
    *,
    allow_stale: bool = True,
) -> Optional[Dict[str, Any]]:
    """Return cached analysis. allow_stale=True → serve last known even if old (no empty UI)."""
    _pc_disk_load()
    if max_age is None:
        max_age = _PRECOMPUTE_SERVE_MAX_AGE if allow_stale else max(
            float(_PRECOMPUTE_INTERVAL) * 3.0, 10800.0
        )
    with _PRECOMPUTE_LOCK:
        row = _PRECOMPUTE.get(_pc_key(ticker, horizon_label))
        if not row:
            return None
        row_gen = str(row.get("gen") or "")
        if row_gen != str(PRECOMPUTE_GEN) and not allow_stale:
            return None
        age = time.time() - float(row.get("ts") or 0)
        if age > max_age and not allow_stale:
            return None
        out = dict(row["data"])
        out["_cache_age_sec"] = round(age, 1)
        out["_cache_ts"] = row.get("ts")
        return out


def _pc_age(ticker: str, horizon_label: str) -> Optional[float]:
    _pc_disk_load()
    with _PRECOMPUTE_LOCK:
        row = _PRECOMPUTE.get(_pc_key(ticker, horizon_label))
        if not row:
            return None
        return time.time() - float(row.get("ts") or 0)


def _bg_refresh_ticker(ticker: str, horizon_label: str) -> None:
    # CACHE-ONLY mode: background refresh still allowed for worker-scheduled jobs only.
    # User request paths must not call this.

    """Refresh one ticker in background; keep serving old data until done."""
    key = _pc_key(ticker, horizon_label)
    with _BG_LOCK:
        if key in _BG_REFRESHING:
            return
        _BG_REFRESHING.add(key)

    def _run():
        try:
            # Don't hammer Twelve during cooldown
            if getattr(core, "_twelve_in_cooldown", lambda: False)():
                return
            data = _analyze_one(ticker, horizon_label, fast=False, quality=True)
            if data and data.get("current_price") is not None:
                _pc_store(ticker, horizon_label, data)
                print(f"[bg-refresh] {key} updated")
        except Exception as e:
            print(f"[bg-refresh] {key}: {e}")
        finally:
            with _BG_LOCK:
                _BG_REFRESHING.discard(key)

    threading.Thread(target=_run, name=f"bg-{key}", daemon=True).start()


def _ticker_list_for_precompute() -> List[str]:
    """
    Watchlista komercyjna (~25): duże US + globalne ADR / blue chips.
    LIVE jest uzupełniane na bieżąco (progressive), więc UI nie czeka na całą rundę.
    """
    return [
        # US mega / large
        "AAPL", "MSFT", "NVDA", "GOOGL", "AMZN", "META", "TSLA",
        "JPM", "V", "XOM", "JNJ", "WMT", "AMD", "AVGO", "UNH",
        "CAT", "BAC",
        # Global / ADR
        "ASML", "TSM", "SAP", "NVO", "TM", "SONY", "BABA", "HSBC",
    ]


def _precompute_all_once() -> None:
    """
    Dzienna runda:
      1) policz prognozy 1M/3M → BUILD
      2) natychmiast SWAP do LIVE (żeby UI nie było puste)
      3) dopiero potem ciężkie moduły (fund/3Y/hybrid/…) — nie mogą blokować swapu
    """
    global _PRECOMPUTE_BUILDING
    try:
        if getattr(core, "_twelve_in_cooldown", lambda: False)():
            print("[precompute] pause round — Twelve cooldown (serving last known cache)")
            _PRECOMPUTE_STATUS["last_error"] = "twelve cooldown — serving cached forecasts"
            _PRECOMPUTE_STATUS["running"] = False
            _pc_disk_load()
            return
    except Exception:
        pass

    tickers = _ticker_list_for_precompute()
    _PRECOMPUTE_STATUS["running"] = True
    _PRECOMPUTE_STATUS["tickers_total"] = len(tickers)
    _PRECOMPUTE_STATUS["tickers_done"] = 0
    _PRECOMPUTE_STATUS["last_error"] = None
    _PRECOMPUTE_STATUS["started_ts"] = time.time()

    with _PRECOMPUTE_LOCK:
        _PRECOMPUTE_BUILD.clear()
    _PRECOMPUTE_BUILDING = True
    print("[precompute] BUILD start (live cache still served)")

    jobs = []
    for hz in ("1M", "3M"):
        for x in tickers:
            jobs.append((x, hz))
    print(f"[precompute] jobs={len(jobs)} daily full rebuild → BUILD (1M then 3M)")
    done_tickers = set()
    stored = 0
    try:
        for t, hz in jobs:
            try:
                if getattr(core, "_twelve_in_cooldown", lambda: False)():
                    print("[precompute] cooldown — stop new Twelve calls")
                    _PRECOMPUTE_STATUS["last_error"] = "twelve cooldown — partial cache kept"
                    break
            except Exception:
                pass
            _PRECOMPUTE_STATUS["last_ticker"] = f"{t}/{hz}"
            try:
                data = _analyze_one(t, hz, fast=False, quality=True)
                if data and data.get("current_price") is not None:
                    _pc_store(t, hz, data)
                    stored += 1
                    print(
                        f"[precompute] ok {t}/{hz} hit={data.get('hit_rate')} "
                        f"chg={data.get('predicted_change_pct')}"
                    )
            except Exception as e:
                msg = f"{t}/{hz}: {e}"
                print("[precompute]", msg)
                _PRECOMPUTE_STATUS["last_error"] = msg
            done_tickers.add(t)
            _PRECOMPUTE_STATUS["tickers_done"] = len(done_tickers)
            time.sleep(_PRECOMPUTE_PAUSE)
    finally:
        # SWAP ZAWSZE zaraz po prognozach — zanim moduły (moduły potrafią wisieć godzinami)
        _PRECOMPUTE_BUILDING = False
        swapped = False
        try:
            with _PRECOMPUTE_LOCK:
                live_n = len(_PRECOMPUTE)
                build_n = len(_PRECOMPUTE_BUILD)
            # Jeśli LIVE puste, publikuj cokolwiek z BUILD (nawet < 85%)
            ratio = 0.0 if live_n == 0 else 0.85
            swapped = _pc_swap_build_to_live(min_ratio=ratio)
            if not swapped and build_n > 0 and live_n == 0:
                # twardy fallback
                swapped = _pc_swap_build_to_live(min_ratio=0.0)
        except Exception as e:
            print("[precompute] swap error:", e)
            _PRECOMPUTE_STATUS["last_error"] = f"swap: {e}"
        with _PRECOMPUTE_LOCK:
            _PRECOMPUTE_BUILD.clear()
            n = len(_PRECOMPUTE)
        _PRECOMPUTE_STATUS["last_full_run_ts"] = time.time()
        print(f"[precompute] forecasts done live_entries={n} stored={stored} swapped={swapped}")

    # Moduły PO swapie — błąd/zwisa nie blokuje forecast cache
    try:
        _precompute_modules_once(tickers)
    except Exception as e:
        print("[precompute] modules error:", e)
        _PRECOMPUTE_STATUS["last_error"] = f"modules: {e}"
    finally:
        _PRECOMPUTE_STATUS["running"] = False
        with _PRECOMPUTE_LOCK:
            n = len(_PRECOMPUTE)
        print(f"[precompute] done live_entries={n}")



def _serialize_fund(fa: dict, ticker: str) -> dict:
    out = {}
    for k, v in (fa or {}).items():
        if k == "company_fundamentals" and isinstance(v, dict):
            out[k] = {kk: _safe_float(vv) if not isinstance(vv, str) else vv for kk, vv in v.items()}
        elif k == "macro_data" and isinstance(v, dict):
            out[k] = {kk: (vv if isinstance(vv, str) else _safe_float(vv)) for kk, vv in v.items()}
        else:
            try:
                out[k] = v if isinstance(v, (str, int, float, bool, type(None))) else str(v)
            except Exception:
                out[k] = str(v)
    out["ticker"] = ticker
    return out


def _serialize_persp(info: dict) -> dict:
    clean = {}
    for k, v in (info or {}).items():
        if isinstance(v, dict):
            clean[k] = {
                kk: (_safe_float(vv) if not isinstance(vv, (str, bool, type(None))) else vv)
                for kk, vv in v.items()
            }
        else:
            clean[k] = _safe_float(v) if isinstance(v, (int, float)) else v
    return clean


def _precompute_modules_once(tickers: List[str]) -> None:
    """Fill fund / 3Y / hybrid / reports / signals / backtest / crypto — worker only."""
    print(f"[precompute-modules] start for {len(tickers)} tickers")
    for t in tickers:
        try:
            if getattr(core, "_twelve_in_cooldown", lambda: False)():
                print("[precompute-modules] twelve cooldown — stop modules")
                break
        except Exception:
            pass
        _PRECOMPUTE_STATUS["last_ticker"] = f"mod/{t}"
        # fundamentals
        try:
            fa = core.get_comprehensive_fundamental_analysis(t)
            if fa:
                _feat_set("FUND", t, data=_serialize_fund(fa, t))
        except Exception as e:
            print("[precompute-modules] fund", t, e)
        # 3Y
        try:
            score = None
            cached_f = _feat_get("FUND", t)
            if cached_f:
                score = cached_f.get("combined_score")
            info = core.get_3year_perspective(t, score)
            if info:
                _feat_set("PERSP3Y", t, data=_serialize_persp(info))
        except Exception as e:
            print("[precompute-modules] persp", t, e)
        # hybrid 3 modes
        for mode in ("AGGRESSIVE", "BALANCED", "CONSERVATIVE"):
            try:
                h = hybrid.analyze_hybrid(t, mode=mode)
                if isinstance(h, dict):
                    _feat_set("HYBRID", t, mode, data=h)
            except Exception as e:
                print("[precompute-modules] hybrid", t, mode, e)
        # backtests
        try:
            key_s = _bt_cache_key("strategy", t, 10000)
            data_s = reports.strategy_backtest(t, initial_capital=10000.0)
            if isinstance(data_s, dict):
                _bt_cache_set(key_s, data_s)
        except Exception as e:
            print("[precompute-modules] bt strategy", t, e)
        for hz in ("1M", "3M"):
            try:
                key_f = _bt_cache_key("forecast", t, hz)
                data_f = reports.forecast_quality_backtest(t, horizon=hz)
                if isinstance(data_f, dict):
                    _bt_cache_set(key_f, data_f)
            except Exception as e:
                print("[precompute-modules] bt forecast", t, hz, e)
        # Reports are generated from AI Brief on demand — do not precompute via Twelve here.
        time.sleep(max(_PRECOMPUTE_PAUSE, 0.2))

    # signals
    try:
        _precompute_signals_once()
    except Exception as e:
        print("[precompute-modules] signals", e)
    # crypto
    try:
        _precompute_crypto_once()
    except Exception as e:
        print("[precompute-modules] crypto", e)
    print("[precompute-modules] done")


def _gemini_should_wait(err: BaseException) -> bool:
    s = str(err).lower()
    return any(
        k in s
        for k in (
            "429",
            "503",
            "unavailable",
            "overload",
            "resource exhausted",
            "rate",
            "quota",
            "timeout",
            "timed out",
        )
    )


_AI_BOARD_STATUS: Dict[str, Any] = {
    "running": False,
    "done": 0,
    "total": 0,
    "last_ticker": None,
    "last_horizon": None,
    "last_error": None,
    "last_run_ts": None,
}


def _ai_board_one(ticker: str, horizon: str) -> None:
    """Board row: quant + fundamentals + 3Y + headlines + one strong Gemini synthesis."""
    from concurrent.futures import ThreadPoolExecutor, TimeoutError as FuturesTimeout

    t = ticker.upper().strip()
    hz = _ai_horizon_label(horizon)
    # Richer note needs more time than the old 3-line summary
    budget = float(os.environ.get("AI_BOARD_TICKER_TIMEOUT", "90"))

    def _run() -> None:
        # Twelve only via precompute worker — never on user/AI path
        quant = _pc_get(t, hz)
        if not quant:
            quant = _pc_get(t, "3M") if hz == "6M" else None
        if not quant:
            raise RuntimeError(f"no precompute quant for {t}/{hz}")
        fundamentals = None
        perspective = None
        try:
            fundamentals = core.get_comprehensive_fundamental_analysis(t)
        except Exception as e:
            print(f"[ai-board] fundamentals {t}: {e}")
        try:
            perspective = core.get_3year_perspective(t, None)
        except Exception as e:
            print(f"[ai-board] perspective {t}: {e}")
        ai_full.build_board_row(
            t,
            quant,
            horizon=hz,
            use_cache=True,
            fundamentals=fundamentals if isinstance(fundamentals, dict) else None,
            perspective=perspective if isinstance(perspective, dict) else None,
        )

    attempt = 0
    while attempt < 3:
        attempt += 1
        try:
            with ThreadPoolExecutor(max_workers=1) as ex:
                fut = ex.submit(_run)
                fut.result(timeout=budget)
            _AI_BOARD_STATUS["last_error"] = None
            return
        except FuturesTimeout:
            _AI_BOARD_STATUS["last_error"] = f"{t}/{hz}: timeout {budget:.0f}s"
            print(f"[ai-board] timeout {t}/{hz}")
            return
        except Exception as e:
            _AI_BOARD_STATUS["last_error"] = f"{t}/{hz}: {e}"
            if _gemini_should_wait(e) and attempt < 3:
                wait = min(20.0, 5.0 * attempt)
                print(f"[ai-board] wait {wait:.0f}s {t}/{hz} ({e})")
                time.sleep(wait)
                continue
            print(f"[ai-board] skip {t}/{hz}: {e}")
            return


def _ai_board_once() -> None:
    """After deploy: AI for every ticker × 3M and 6M, saved in ai_full cache."""
    if not ai_full.configured():
        print("[ai-board] GEMINI_API_KEY missing — skip")
        _AI_BOARD_STATUS["last_error"] = "GEMINI_API_KEY not set"
        return
    tickers = _ticker_list_for_precompute()
    horizons = ("3M",)
    pause = float(os.environ.get("AI_BOARD_PAUSE", "0.5"))
    _AI_BOARD_STATUS["running"] = True
    _AI_BOARD_STATUS["done"] = 0
    _AI_BOARD_STATUS["total"] = len(tickers) * len(horizons)
    _AI_BOARD_STATUS["last_error"] = None
    print(f"[ai-board] full AI cache {len(tickers)} tickers × {horizons}")
    try:
        for t in tickers:
            for hz in horizons:
                _AI_BOARD_STATUS["last_ticker"] = t
                _AI_BOARD_STATUS["last_horizon"] = hz
                try:
                    quant = _pc_get(t, hz, allow_stale=True)
                    if not quant:
                        print(f"[ai-board] skip {t}/{hz}: no quant in precompute")
                        continue
                    fundamentals = None
                    perspective = None
                    try:
                        fundamentals = core.get_comprehensive_fundamental_analysis(t)
                    except Exception as e:
                        print(f"[ai-board] fundamentals {t}: {e}")
                    try:
                        perspective = core.get_3year_perspective(t, None)
                    except Exception as e:
                        print(f"[ai-board] perspective {t}: {e}")
                    # 4-agent desk — writes into AI cache (client later only reads)
                    ai_full.build_full(
                        t,
                        quant,
                        fundamentals=fundamentals if isinstance(fundamentals, dict) else None,
                        perspective=perspective if isinstance(perspective, dict) else None,
                        horizon=hz,
                        use_cache=True,
                    )
                except Exception as e:
                    _AI_BOARD_STATUS["last_error"] = f"{t}/{hz}: {e}"
                    print(f"[ai-board] {t}/{hz}: {e}")
                _AI_BOARD_STATUS["done"] = int(_AI_BOARD_STATUS.get("done") or 0) + 1
                time.sleep(pause)
    finally:
        _AI_BOARD_STATUS["running"] = False
        _AI_BOARD_STATUS["last_run_ts"] = time.time()
        print(f"[ai-board] done {_AI_BOARD_STATUS.get('done')}/{_AI_BOARD_STATUS.get('total')}")


def _ai_board_worker() -> None:
    """AI dopiero po tym jak 12 spółek ma prognozy. Nie startuje razem z Twelve."""
    time.sleep(int(os.environ.get("AI_BOARD_START_DELAY", "30")))
    interval = int(os.environ.get("AI_BOARD_INTERVAL", "21600"))
    while True:
        if os.environ.get("AI_PRECOMPUTE_ENABLED", "1") != "1":
            time.sleep(60)
            continue
        try:
            if getattr(core, "_twelve_in_cooldown", lambda: False)():
                print("[ai-board] skip round — Twelve cooldown")
                time.sleep(900)
                continue
            _ai_board_once()
        except Exception as e:
            print("[ai-board] worker:", e)
            _AI_BOARD_STATUS["last_error"] = str(e)
            _AI_BOARD_STATUS["running"] = False
        time.sleep(max(interval, 3600))


def _precompute_worker() -> None:
    time.sleep(2)  # API wstaje – od razu pierwsza runda (po cold start)
    while True:
        if not _PRECOMPUTE_ENABLED:
            time.sleep(30)
            continue
        try:
            _precompute_all_once()
        except Exception as e:
            print("[precompute] worker error:", e)
            _PRECOMPUTE_STATUS["last_error"] = str(e)
            _PRECOMPUTE_STATUS["running"] = False
        time.sleep(_PRECOMPUTE_INTERVAL)




def _analyze_one(
    ticker: str,
    horizon: str = "1M",
    fast: bool = True,
    quality: bool = False,
    sector_override: Optional[str] = None,
) -> Dict[str, Any]:
    """
    Analiza pod Lovable/Render – ZAWSZE z Hit%/MAE (wymagane w produkcie).
    sector_override: np. "Crypto" – NIE mutuje core.sector_mapping (akcje bez zmian).
    """
    ticker = ticker.upper().strip()
    # BTC/USD = 7 znaków; pozwól do 16 (pary krypto)
    if not ticker or len(ticker) > 16:
        raise HTTPException(status_code=400, detail="Invalid ticker")

    days = _horizon_days(horizon)
    horizon_label = _horizon_label(horizon)
    mode = "q" if quality else "std"
    day_key = time.strftime("%Y-%m-%d")
    # v8: izolacja od rankingu krypto / starych wpisów
    cache_key = f"v19|{ticker}|{horizon_label}|{mode}|{day_key}|full"
    now = time.time()
    hit = _ANALYZE_CACHE.get(cache_key)
    if hit and now - hit["ts"] < _ANALYZE_CACHE_TTL:
        data = dict(hit["data"])
        data["cached"] = True
        return data

    if sector_override:
        sector = sector_override
    else:
        sector = core.sector_mapping.get(ticker, "Unknown")

    # długa historia (~8 lat / floor 2015) – więcej sesji pod Hit/backtest
    df = core.get_historical_prices(ticker, days=getattr(core, "DEFAULT_HISTORY_DAYS", 2920))
    if df is None or getattr(df, "empty", True):
        raise HTTPException(status_code=404, detail=f"No price data for {ticker}")

    df = core.calculate_indicators_on_df(df)
    if df is None or getattr(df, "empty", True):
        raise HTTPException(status_code=500, detail="Technical indicators error")

    current_price = _safe_float(df["Close"].iloc[-1])
    rsi = _safe_float(df["RSI"].iloc[-1]) if "RSI" in df.columns else None
    # data ostatniej świecy (Polygon daily = ostatnie zamknięcie sesji)
    try:
        last_idx = df.index[-1]
        as_of = last_idx.strftime("%Y-%m-%d") if hasattr(last_idx, "strftime") else str(last_idx)[:10]
    except Exception:
        as_of = None

    fa = None
    fund_rating = None
    combined = None
    # ZAWSZE te same fundamenty co w pełnej analizie — inaczej % i hit się rozjeżdżają
    try:
        fa = core.get_comprehensive_fundamental_analysis(ticker)
    except Exception as e:
        print(f"fundamental error {ticker}: {e}")
        fa = {"combined_score": 50, "fundamental_rating": None}

    if fa:
        fund_rating = fa.get("fundamental_rating")
        combined = _safe_float(fa.get("combined_score"))

    # Forecast + Hit with up to 2 alternate analysis modes if hit < 50%
    pred_price, direction, chg = None, "NEUTRAL", None
    hit_rate = mae = n_sig = None
    analysis_mode = "default"
    modes_tried = ["default"]
    # więcej okien na 3M; 1M bez zmian
    max_pts = 24 if days > 30 else 18
    try:
        if hasattr(core, "analyze_forecast_with_retries"):
            res = core.analyze_forecast_with_retries(
                df,
                fa or {},
                days,
                sector,
                ticker=ticker,
                max_retries=6 if days > 30 else 4,
                hit_threshold=50.0,
                max_points=max_pts,
            )
            pred_price = _safe_float(res.get("pred_price") or res.get("predicted_price"))
            chg = _safe_float(res.get("change_pct") or res.get("predicted_change_pct"))
            direction = res.get("direction") or "NEUTRAL"
            hit_rate = _safe_float(res.get("hit_rate"))
            mae = _safe_float(res.get("mae"))
            n_sig = res.get("n_significant")
            # bias / rozjazd % (pred - actual historycznie) – do debug / UI
            try:
                data_bias = _safe_float(res.get("bias"))
            except Exception:
                data_bias = None
            analysis_mode = res.get("analysis_mode") or "default"
            modes_tried = res.get("modes_tried") or [analysis_mode]
            soft_hr = _safe_float(res.get("soft_hit_rate"))
            hard_hr = _safe_float(res.get("dir_hit_rate"))
            print(
                f"[analyze] {ticker} {horizon_label}: mode={analysis_mode} "
                f"hit={hit_rate} soft={soft_hr} hard={hard_hr} tried={len(modes_tried)}"
            )
        else:
            pred_price, direction, chg = core.predict_with_technical_influence(
                df, fa or {}, days, sector, ticker=ticker, quiet=True
            )
            pred_price = _safe_float(pred_price)
            chg = _safe_float(chg)
            q = core.backtest_forecast_quality(
                df,
                days_forward=days,
                sector=sector,
                fund_score=combined or 50,
                ticker=ticker,
                max_points=max_pts,
            )
            if q:
                hit_rate = _safe_float(q.get("hit_rate"))
                mae = _safe_float(q.get("mae"))
                n_sig = q.get("n_significant")
    except TypeError:
        try:
            pred_price, direction, chg = core.predict_with_technical_influence(
                df, fa or {}, days, sector
            )
            pred_price = _safe_float(pred_price)
            chg = _safe_float(chg)
        except Exception as e:
            print(f"predict error {ticker}: {e}")
    except Exception as e:
        print(f"predict/retry error {ticker}: {e}")

    data = {
        "ticker": ticker,
        "horizon": horizon_label,
        "days_forward": days,
        "current_price": round(current_price, 4) if current_price is not None else None,
        "price_as_of": as_of,  # data zamknięcia z Polygon (nie „live tick”)
        "predicted_price": round(pred_price, 4) if pred_price is not None else None,
        "predicted_change_pct": round(chg, 2) if chg is not None else None,
        "direction": direction or "NEUTRAL",
        "rsi": round(rsi, 2) if rsi is not None else None,
        "sector": sector,
        "fundamental_rating": fund_rating,
        "combined_score": round(combined, 2) if combined is not None else None,
        "hit_rate": hit_rate,
        "mae": mae,
        "bias": locals().get("data_bias"),
        "n_significant": n_sig,
        "soft_hit_rate": locals().get("soft_hr"),
        "dir_hit_rate": locals().get("hard_hr"),
        "low_confidence": bool(hit_rate is not None and float(hit_rate) < 45.0),
        "analysis_mode": analysis_mode,
        "modes_tried": modes_tried,
        "engine_build": API_BUILD,
        "fast_mode": False,
        "cached": False,
    }
    _ANALYZE_CACHE[cache_key] = {"ts": now, "data": data}
    if len(_ANALYZE_CACHE) > 300:
        oldest = sorted(_ANALYZE_CACHE.items(), key=lambda kv: kv[1]["ts"])[:80]
        for k, _ in oldest:
            _ANALYZE_CACHE.pop(k, None)
    return data


@app.on_event("startup")
def _startup():
    # Od razu wczytaj ostatnie prognozy z dysku — UI nie czeka na świeże Twelve
    try:
        _pc_disk_load()
    except Exception as e:
        print("startup precompute disk:", e)
    key = core.POLYGON_API_KEY or ""
    if not key or key.startswith("WPISZ") or len(key) < 10:
        print("⚠️  Ustaw POLYGON_API_KEY w zmiennych środowiskowych!")
    else:
        print(f"Polygon key: {key[:4]}...{key[-4:]}")
    try:
        core.init_macro_for_api()
    except Exception as e:
        print("startup macro:", e)
    if _PRECOMPUTE_ENABLED:
        # wymuszenie: pamięć analizy zawsze pusta po restarcie (deploy)
        _ANALYZE_CACHE.clear()
        print(f"[cache] PRECOMPUTE_GEN={PRECOMPUTE_GEN} — stare wpisy bez gen odrzucone")
        threading.Thread(target=_precompute_worker, name="precompute", daemon=True).start()
        print(f"[precompute] worker ON — tylko 12 spółek, 1M i 3M")
    else:
        print("[precompute] OFF (PRECOMPUTE_ENABLED=0)")


@app.get("/health")
def health():
    """Minimalny health – nie może wywalić 500 (keepalive / Render)."""
    try:
        key = getattr(core, "TWELVE_DATA_API_KEY", None) or getattr(core, "POLYGON_API_KEY", "") or ""
        key_ok = bool(key) and len(str(key)) > 10 and not str(key).startswith("WPISZ")
    except Exception:
        key, key_ok = "", False
    n = 0
    pre = {}
    try:
        with _PRECOMPUTE_LOCK:
            n = len(_PRECOMPUTE)
            pre = dict(_PRECOMPUTE_STATUS)
    except Exception as e:
        pre = {"error": str(e)}
    return {
        "status": "ok",
        "polygon_key_configured": key_ok,
        "twelve_key_configured": key_ok,
        "ts": int(__import__("time").time()),
        "build": API_BUILD,
        "auth_required": bool(getattr(auth, "AUTH_REQUIRED", False)),
        "supabase_configured": bool(getattr(auth, "supabase_configured", lambda: False)()),
        "supabase_diag": getattr(auth, "supabase_status", lambda: {})(),
        "hit_mode": "full",
        "precompute_enabled": bool(_PRECOMPUTE_ENABLED),
        "precompute_entries": n,
        "precompute_status": pre,
    }


@app.get("/tickers")
def list_tickers():
    return {"tickers": list(getattr(core, "tickers", []))}



@app.get("/public/cache")
def public_cache_tickers():
    """No auth — list what is ready in LIVE precompute (debug / front checks)."""
    _pc_disk_load()
    keys = []
    with _PRECOMPUTE_LOCK:
        keys = sorted(_PRECOMPUTE.keys())
    tickers_1m = sorted({k.split("|")[0] for k in keys if k.endswith("|1M")})
    tickers_3m = sorted({k.split("|")[0] for k in keys if k.endswith("|3M")})
    return {
        "ok": True,
        "entries": len(keys),
        "tickers_1m": tickers_1m,
        "tickers_3m": tickers_3m,
        "build": API_BUILD,
    }



@app.get("/public/sample/{ticker}")
def public_sample_analyze(ticker: str, horizon: str = Query("1M")):
    """No auth. Returns cached forecast only — for browser/debug when frontend shows Failed to fetch."""
    _pc_disk_load()
    tck = (ticker or "").upper().strip()
    hz = (horizon or "1M").upper().strip()
    if hz not in ("1M", "3M"):
        hz = "1M"
    cached = _pc_get(tck, hz, allow_stale=True)
    if not cached or cached.get("current_price") is None:
        raise HTTPException(
            status_code=503,
            detail=f"No cached forecast for {tck}/{hz}. See /public/cache",
        )
    out = {
        "ok": True,
        "ticker": tck,
        "horizon": hz,
        "current_price": cached.get("current_price"),
        "predicted_change_pct": cached.get("predicted_change_pct"),
        "predicted_price": cached.get("predicted_price"),
        "direction": cached.get("direction"),
        "hit_rate": cached.get("hit_rate"),
        "cached": True,
        "note": "Public sample only. App /analyze still requires login.",
    }
    return out


@app.get("/analyze/{ticker}", response_model=AnalyzeResponse)
def analyze(
    ticker: str,
    horizon: str = Query("1M", description="1M lub 3M"),
    fast: int = Query(1, description="kompatybilność"),
    quality: int = Query(1, description="1=więcej punktów Hit% backtestu"),
    refresh: int = Query(0, description="1=pomiń precompute/cache, przelicz teraz"),
    prof: Dict[str, Any] = Depends(get_profile),
):
    """
    Demo: max 2 analizy 1M/3M na miesiąc UTC.
    Standard/Pro: bez limitu liczbowego.
    """
    _gate(prof, "analyze")
    try:
        auth.check_analyze_quota(prof)
    except PermissionError as e:
        raise HTTPException(status_code=402, detail=str(e))

    t = ticker.upper().strip()
    days = _horizon_days(horizon)
    hz = _horizon_label(horizon)

    # CACHE ONLY — never block HTTP on live Twelve calls (browser shows Failed to fetch).
    cached = _pc_get(t, hz, allow_stale=True)
    if not (
        cached
        and cached.get("current_price") is not None
        and cached.get("predicted_change_pct") is not None
    ):
        avail = []
        try:
            with _PRECOMPUTE_LOCK:
                for k in list(_PRECOMPUTE.keys())[:40]:
                    if str(k).endswith(f"|{hz}"):
                        avail.append(str(k).split("|")[0])
        except Exception:
            pass
        hint = (", ".join(sorted(set(avail))[:12]) if avail else "none yet — wait for precompute")
        raise HTTPException(
            status_code=503,
            detail=(
                f"Forecast for {t}/{hz} is not in cache. "
                f"Use a precomputed ticker or wait. Available now: {hint}"
            ),
        )
    cached = dict(cached)
    cached["cached"] = True
    cached.pop("fast_mode", None)
    if (prof.get("plan") or "demo").lower() == "demo":
        new_c = auth.increment_analyze(prof["id"], int(prof.get("analyze_count") or 0))
        prof["analyze_count"] = new_c
    payload = {k: v for k, v in cached.items() if k in AnalyzeResponse.model_fields}
    payload["plan"] = (prof.get("plan") or "demo").lower()
    payload["analyze_remaining"] = auth.remaining_analyze(prof)
    return AnalyzeResponse(**payload)


@app.get("/rankings", response_model=RankingsResponse)
def rankings(
    horizon: str = Query("1M"),
    limit: int = Query(30, ge=1, le=80),
    order: str = Query("top", description="top | bottom — najwyższy / najniższy forecast %"),
    prof: Dict[str, Any] = Depends(get_profile),
):
    """
    Ranking z gotowego cache (precompute / analyze).
    NIE przelicza wszystkich spółek przy requestcie – jak akcje są w cache, ranking jest natychmiastowy.
    order=top | bottom
    """
    _gate(prof, "rankings")
    order_l = (order or "top").strip().lower()
    if order_l not in ("top", "bottom"):
        order_l = "top"
    # Pełna watchlista precompute (+ core.tickers jeśli dłuższa)
    tick_list = list(_ticker_list_for_precompute())
    for t in list(getattr(core, "tickers", []) or []):
        u = str(t).upper().strip()
        if u and u not in tick_list:
            tick_list.append(u)

    items: List[RankingItem] = []
    hz = "3M" if _horizon_days(horizon) > 30 else "1M"
    # Ranking TYLKO z gotowego cache (nawet starsze ceny) — NIGDY nie liczy całej listy na request
    rank_max_age = _PRECOMPUTE_SERVE_MAX_AGE

    def _from_analyze_mem(tk: str, hz_lab: str) -> Optional[Dict[str, Any]]:
        """Szukaj w _ANALYZE_CACHE bez ponownego liczenia."""
        now = time.time()
        best = None
        best_ts = 0.0
        for prefix in (
            f"v19|{tk}|{hz_lab}|", f"v18|{tk}|{hz_lab}|", f"v17|{tk}|{hz_lab}|",
            f"v11|{tk}|{hz_lab}|", f"v10|{tk}|{hz_lab}|", f"v9|{tk}|{hz_lab}|",
        ):
            for k, row in list(_ANALYZE_CACHE.items()):
                if not str(k).startswith(prefix):
                    continue
                ts = float(row.get("ts") or 0)
                if now - ts > max(_ANALYZE_CACHE_TTL * 4, 86400):
                    continue
                if ts >= best_ts and row.get("data"):
                    best_ts = ts
                    best = dict(row["data"])
        return best

    # 1) cache
    by_tk: Dict[str, Dict[str, Any]] = {}
    missing: List[str] = []
    for tk in tick_list:
        d = _pc_get(tk, hz, max_age=rank_max_age, allow_stale=True)
        if not d:
            d = _from_analyze_mem(tk, hz)
        # hit<50 / brak mode → odśwież w tle, ALE zostaw w tabeli (nie znikaj z rankingu)
        need_re = False
        if d and d.get("current_price") is not None:
            am = d.get("analysis_mode")
            hr = d.get("hit_rate")
            try:
                hr_f = float(hr) if hr is not None else None
            except Exception:
                hr_f = None
            # brak ceny albo brak hitu → dociągnij. Hit < 50% zostaje (nie skacze).
            if hr_f is None and am is None:
                need_re = True
            # stary wynik <50% pokazuj, ale MUSI wejść do sync/bg (nowe mode'y)
            by_tk[tk] = d
            if need_re:
                missing.append(tk)
        else:
            missing.append(tk)

    # 2) CACHE-ONLY — never fill from Twelve on user request
    if missing:
        print(f"[rankings] {hz} cache-only missing={missing} (worker will fill)")

    missing_rows = []
    for tk in tick_list:
        d = by_tk.get(tk)
        if not d or d.get("current_price") is None:
            missing_rows.append(tk)
            continue
        try:
            hr_f = _safe_float(d.get("hit_rate"))
            # Hit < 35% — nie pokazuj w rankingu (Top/Bottom)
            if hr_f is not None and float(hr_f) < 35.0:
                print(f"[rankings] hide {tk} hit={hr_f} (<35)")
                continue
            conf = _confidence_from_hit(hr_f)
            items.append(
                RankingItem(
                    ticker=str(d.get("ticker") or tk).upper(),
                    current_price=_safe_float(d.get("current_price")),
                    predicted_change_pct=_safe_float(d.get("predicted_change_pct")),
                    direction=str(d.get("direction") or "NEUTRAL"),
                    sector=str(d.get("sector") or "Unknown"),
                    fundamental_rating=(
                        str(d["fundamental_rating"])
                        if d.get("fundamental_rating") is not None
                        else None
                    ),
                    hit_rate=hr_f,
                    confidence=str(conf.get("confidence") or "unknown"),
                    low_confidence=bool(conf.get("low_confidence")),
                )
            )
        except Exception as e:
            print("rankings skip", tk, e)
            continue

    # Top/Bottom by quality-weighted change (low Hit% cannot lead Top on raw % alone)
    items.sort(
        key=lambda x: _ranking_sort_score(
            x.predicted_change_pct, x.hit_rate, order_l
        ),
        reverse=(order_l == "top"),
    )
    print(f"[rankings] {hz} order={order_l} rows={len(items)} from universe={len(tick_list)} missing_rows={missing_rows[:20]}")
    if len(items) < 12:
        print("[rankings] WARN incomplete table — will bg/sync fill missing")
    items = items[:limit]
    return RankingsResponse(
        horizon=hz,
        items=items,
        disclaimer=(
            "Analytical tool, not investment advice. Rankings weight forecast by historical Hit% (low confidence sinks in Top)."
        ),
    )


@app.get("/fundamentals/{ticker}")
def fundamentals(ticker: str, prof: Dict[str, Any] = Depends(get_profile)):
    _gate(prof, "fundamentals")
    ticker = ticker.upper().strip()
    cached = _feat_get("FUND", ticker, max_age=_PRECOMPUTE_SERVE_MAX_AGE)
    if not cached:
        raise _cache_miss("Fundamentals", ticker)
    return cached


@app.get("/perspective-3y/{ticker}")
def perspective_3y(ticker: str, prof: Dict[str, Any] = Depends(get_profile)):
    _gate(prof, "perspective_3y")
    ticker = ticker.upper().strip()
    cached = _feat_get("PERSP3Y", ticker, max_age=_PRECOMPUTE_SERVE_MAX_AGE)
    if not cached:
        raise _cache_miss("3-year outlook", ticker)
    return cached




def _precompute_backtests_once() -> None:
    """Tylko gdy Twelve nie jest w cooldownie i ticker ma już cache cen."""
    try:
        if getattr(core, "_twelve_in_cooldown", lambda: False)():
            print("[bt-precompute] skip — Twelve cooldown")
            return
    except Exception:
        pass
    tickers = _ticker_list_for_precompute()
    cap = 10000
    for t in tickers:
        try:
            if getattr(core, "_twelve_in_cooldown", lambda: False)():
                print("[bt-precompute] stop — cooldown")
                return
        except Exception:
            pass
        if _pc_get(t, "1M") is None and _pc_get(t, "3M") is None:
            continue
        try:
            key_s = _bt_cache_key("strategy", t, cap)
            data_s = reports.strategy_backtest(t, initial_capital=float(cap))
            if isinstance(data_s, dict):
                _bt_cache_set(key_s, data_s)
        except Exception as e:
            print("[bt-precompute] strategy", t, e)
        for hz in ("1M", "3M"):
            try:
                key_f = _bt_cache_key("forecast", t, hz)
                data_f = reports.forecast_quality_backtest(t, horizon=hz)
                if isinstance(data_f, dict):
                    _bt_cache_set(key_f, data_f)
            except Exception as e:
                print("[bt-precompute] forecast", t, hz, e)
        time.sleep(0.35)
    print(f"[bt-precompute] done for {len(tickers)} tickers")

def _bt_cache_key(kind: str, *parts: Any) -> str:
    day = time.strftime("%Y-%m-%d")
    body = "|".join(str(p) for p in parts)
    return f"bt|{kind}|{body}|{day}"


def _bt_cache_get(key: str) -> Optional[Dict[str, Any]]:
    now = time.time()
    with _BACKTEST_LOCK:
        row = _BACKTEST_CACHE.get(key)
        if not row:
            return None
        if now - float(row["ts"]) > _BACKTEST_CACHE_TTL:
            return None
        out = dict(row["data"])
        out["cached"] = True
        out["age_sec"] = int(now - float(row["ts"]))
        out["cache_ttl_sec"] = _BACKTEST_CACHE_TTL
        return out


def _bt_cache_set(key: str, data: Dict[str, Any]) -> Dict[str, Any]:
    payload = dict(data)
    payload["cached"] = False
    payload["cache_ttl_sec"] = _BACKTEST_CACHE_TTL
    payload["computed_at"] = int(time.time())
    with _BACKTEST_LOCK:
        _BACKTEST_CACHE[key] = {"ts": time.time(), "data": dict(payload)}
        # proste czyszczenie
        if len(_BACKTEST_CACHE) > 400:
            oldest = sorted(_BACKTEST_CACHE.items(), key=lambda kv: kv[1]["ts"])[:100]
            for k, _ in oldest:
                _BACKTEST_CACHE.pop(k, None)
    return payload


@app.get("/backtest/forecast/{ticker}")
def forecast_backtest(
    ticker: str,
    horizon: str = Query("1M"),
    refresh: int = Query(0, description="1=wymuś przeliczenie"),
    prof: Dict[str, Any] = Depends(get_profile),
):
    """Walk-forward Hit%/MAE – wynik cache'owany na serwerze (współdzielony)."""
    _gate(prof, "backtest_forecast")
    t = ticker.upper().strip()
    hz = "3M" if _horizon_days(horizon) > 30 else "1M"
    key = _bt_cache_key("forecast", t, hz)
    hit = _bt_cache_get(key)
    if hit is not None:
        return hit
    raise _cache_miss("Forecast backtest", t)


@app.get("/backtest/strategy/{ticker}")
def strategy_backtest(
    ticker: str,
    capital: float = Query(10000, ge=100, le=1_000_000),
    refresh: int = Query(0, description="1=wymuś przeliczenie"),
    prof: Dict[str, Any] = Depends(get_profile),
):
    """
    Backtest MACD/RSI/ADX + SL/TP.
    Liczony raz na (ticker, capital, dzień) i serwowany z cache – nie per każdy user refresh.
    """
    _gate(prof, "backtest_strategy")
    t = ticker.upper().strip()
    cap = int(round(float(capital)))
    key = _bt_cache_key("strategy", t, cap)
    hit = _bt_cache_get(key)
    if hit is not None:
        return hit
    raise _cache_miss("Strategy backtest", t)


@app.get("/report/{ticker}")
def report_json(
    ticker: str,
    horizon: str = Query("3M"),
    prof: Dict[str, Any] = Depends(get_profile),
):
    """JSON report built from AI Brief cache."""
    _gate(prof, "report")
    t = ticker.upper().strip()
    hz = _ai_horizon_label(horizon)
    ai = None
    try:
        ai = ai_full.peek_cache(t, hz)
        if not ai and hz == "6M":
            ai = ai_full.peek_cache(t, "3M")
    except Exception:
        ai = None
    if not ai:
        raise HTTPException(
            status_code=503,
            detail=f"Run AI Brief for {t}/{hz} first. Reports are generated from AI Brief.",
        )
    try:
        return reports.build_report_from_ai(ai)
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))


@app.get("/report/{ticker}/pdf")
def report_pdf(
    ticker: str,
    horizon: str = Query("3M", description="Must match AI Brief horizon (3M/6M)"),
    prof: Dict[str, Any] = Depends(get_profile),
):
    """PDF built from AI Brief payload only (no live Twelve). Run AI Brief first."""
    _gate(prof, "report")
    t = ticker.upper().strip()
    hz = _ai_horizon_label(horizon)
    ai = None
    try:
        ai = ai_full.peek_cache(t, hz)
        if not ai and hz == "6M":
            ai = ai_full.peek_cache(t, "3M")
    except Exception:
        ai = None
    if not ai:
        raise HTTPException(
            status_code=503,
            detail=(
                f"Run AI Brief for {t}/{hz} first. "
                "Reports are generated from the AI Brief result, not a separate data pull."
            ),
        )
    try:
        data = reports.report_pdf_bytes_from_ai(ai)
    except Exception as e:
        raise HTTPException(status_code=500, detail=f"Report PDF failed: {e}")
    return Response(
        content=bytes(data),
        media_type="application/pdf",
        headers={"Content-Disposition": f'attachment; filename="assetcore_{t}_{hz}_ai_report.pdf"'},
    )


@app.get("/report/{ticker}/xlsx")
def report_xlsx(
    ticker: str,
    horizon: str = Query("3M", description="Must match AI Brief horizon (3M/6M)"),
    prof: Dict[str, Any] = Depends(get_profile),
):
    """Excel built from AI Brief payload only (no live Twelve). Run AI Brief first."""
    _gate(prof, "report")
    t = ticker.upper().strip()
    hz = _ai_horizon_label(horizon)
    ai = None
    try:
        ai = ai_full.peek_cache(t, hz)
        if not ai and hz == "6M":
            ai = ai_full.peek_cache(t, "3M")
    except Exception:
        ai = None
    if not ai:
        raise HTTPException(
            status_code=503,
            detail=(
                f"Run AI Brief for {t}/{hz} first. "
                "Reports are generated from the AI Brief result, not a separate data pull."
            ),
        )
    try:
        data = reports.report_excel_bytes_from_ai(ai)
    except Exception as e:
        raise HTTPException(status_code=500, detail=f"Report Excel failed: {e}")
    return Response(
        content=bytes(data),
        media_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
        headers={"Content-Disposition": f'attachment; filename="assetcore_{t}_{hz}_ai_report.xlsx"'},
    )


@app.get("/hybrid/{ticker}")
def hybrid_analyze(
    ticker: str,
    mode: str = Query("BALANCED", description="AGGRESSIVE | BALANCED | CONSERVATIVE"),
    prof: Dict[str, Any] = Depends(get_profile),
):
    """Hybrid Analyzer – from precompute cache only (Pro)."""
    _gate(prof, "hybrid")
    t = ticker.upper().strip()
    m = (mode or "BALANCED").strip().upper()
    if m in ("ZROWNOwAZONY", "ZRÓWNOWAŻONY", "BALANCED"):
        m = "BALANCED"
    elif m in ("AGRESYWNY", "AGGRESSIVE"):
        m = "AGGRESSIVE"
    elif m in ("BEZPIECZNY", "CONSERVATIVE"):
        m = "CONSERVATIVE"
    cached = _feat_get("HYBRID", t, m, max_age=_PRECOMPUTE_SERVE_MAX_AGE)
    if not cached:
        raise _cache_miss(f"Hybrid ({m})", t)
    return cached


def _signals_cache_key(mode: str, limit: int) -> str:
    m = (mode or "BALANCED").strip()
    return f"signals|{m}|{int(limit)}"


def _build_signals_payload(mode: str, limit: int) -> Dict[str, Any]:
    """Pełny skan hybrid – wołany rzadko (cache / precompute), nie przy każdym odświeżeniu UI."""
    tickers = list(getattr(core, "tickers", []) or [])[: max(int(limit), 1)]
    items = hybrid.scan_signals(tickers=tickers, mode=mode)
    return {
        "mode": mode,
        "count": len(items),
        "items": items,
        "cached": False,
        "cache_ttl_sec": _SIGNALS_CACHE_TTL,
        "computed_at": int(time.time()),
        "disclaimer": (
            "Hybrid signals are a technical tool, not investment advice. "
            "Server caches the scan; the page only displays the last result."
        ),
    }


def _precompute_signals_once() -> None:
    """Odśwież sygnały dla 3 trybów – po rundzie 1M/3M albo gdy cache pusty."""
    modes = ("AGGRESSIVE", "BALANCED", "CONSERVATIVE")
    limit = min(20, max(len(getattr(core, "tickers", []) or []), 8))
    for mode in modes:
        try:
            payload = _build_signals_payload(mode, limit)
            key = _signals_cache_key(mode, limit)
            with _SIGNALS_LOCK:
                _SIGNALS_CACHE[key] = {"ts": time.time(), "data": payload}
            print(f"[signals-cache] refreshed mode={mode} count={payload.get('count')}")
        except Exception as e:
            print(f"[signals-cache] error mode={mode}: {e}")
        time.sleep(0.5)


@app.get("/signals")
def signals(
    mode: str = Query("BALANCED"),
    limit: int = Query(20, ge=1, le=50),
    refresh: int = Query(0, description="1=wymuś przeliczenie (admin/ops)"),
    prof: Dict[str, Any] = Depends(get_profile),
):
    """
    Skaner sygnałów Hybrid (Pro).
    Komercyjnie: wynik liczony rzadko i trzymany w cache; UI tylko odczytuje.
    """
    _gate(prof, "signals")
    mode = (mode or "BALANCED").strip()
    key = _signals_cache_key(mode, limit)
    now = time.time()

    # CACHE-ONLY: never scan hybrid on user request
    with _SIGNALS_LOCK:
        row = _SIGNALS_CACHE.get(key)
        if row and row.get("data"):
            out = dict(row["data"])
            out["cached"] = True
            out["age_sec"] = int(now - float(row["ts"]))
            return out
        # accept any age if present
        for k, row2 in list(_SIGNALS_CACHE.items()):
            if str(k).startswith(f"signals|{mode}|") and row2.get("data"):
                out = dict(row2["data"])
                out["cached"] = True
                out["age_sec"] = int(now - float(row2["ts"]))
                return out
    raise _cache_miss("Signals")



@app.get("/precompute/status")
def precompute_status():
    with _PRECOMPUTE_LOCK:
        keys = sorted(_PRECOMPUTE.keys())
        ages = {k: round(time.time() - _PRECOMPUTE[k]["ts"], 1) for k in keys}
    return {
        "enabled": _PRECOMPUTE_ENABLED,
        "interval_sec": _PRECOMPUTE_INTERVAL,
        "entries": len(keys),
        "keys": keys,
        "ages_sec": ages,
        "status": dict(_PRECOMPUTE_STATUS),
    }


@app.post("/precompute/run")
def precompute_run():
    """Odśwież wszystkie tickery w tle (po wejściu na stronę / po deployu)."""
    def _run():
        try:
            _precompute_all_once()
        except Exception as e:
            print("[precompute/run]", e)
    threading.Thread(target=_run, daemon=True).start()
    return {"started": True, "message": "Precompute uruchomiony w tle – nie blokuje UI"}


@app.api_route("/keepalive", methods=["GET", "HEAD"])
def keepalive():
    """
    Ping dla UptimeRobot / cron (co 5 min) – trzyma Render Free przy życiu.
    Nie skraca analizy timeoutem – tylko budzi dyno i dba o precompute w tle.
    """
    with _PRECOMPUTE_LOCK:
        n = len(_PRECOMPUTE)
        last = _PRECOMPUTE_STATUS.get("last_full_run_ts")
        running = bool(_PRECOMPUTE_STATUS.get("running"))
    stale = last is None or (time.time() - float(last)) > (_PRECOMPUTE_INTERVAL * 1.2)
    kicked = False
    if _PRECOMPUTE_ENABLED and not running and (n == 0 or stale):
        threading.Thread(target=_precompute_all_once, daemon=True, name="pc-keepalive").start()
        kicked = True
    return {
        "ok": True,
        "ts": int(time.time()),
        "precompute_entries": n,
        "precompute_kicked": kicked,
        "precompute_running": running,
        "build": API_BUILD,
        "hint": "Ustaw UptimeRobot HTTP(s) co 5 min na ten URL",
    }



@app.get("/me")
def me(prof: Dict[str, Any] = Depends(get_profile)):
    """Profil, plan, pozostałe analizy Demo, lista feature."""
    return auth.public_me(prof)


@app.get("/plans")
def list_plans():
    """Publiczny cennik feature (bez auth) – pod stronę Pricing."""
    return {
        "demo": auth.public_me({"plan": "demo", "analyze_count": 0, "analyze_month": auth._month_key()})["plans"]["demo"],
        "standard": auth.public_me({"plan": "standard", "analyze_count": 0})["plans"]["standard"],
        "pro": auth.public_me({"plan": "pro", "analyze_count": 0})["plans"]["pro"],
        "note": "Płatności: Stripe Checkout → webhook ustawia plan na profilu.",
    }



# ---------------------------------------------------------------------------
# Stripe Checkout Session (Standard / Pro)
# Env: STRIPE_SECRET_KEY, STRIPE_PRICE_STANDARD, STRIPE_PRICE_PRO
# ---------------------------------------------------------------------------
class CreateCheckoutBody(BaseModel):
    plan: str = Field(..., description="standard | pro")
    success_url: Optional[str] = None
    cancel_url: Optional[str] = None


@app.post("/billing/create-checkout")
async def create_checkout(
    body: CreateCheckoutBody,
    request: Request,
    authorization: Optional[str] = Header(None),
):
    """
    Tworzy Stripe Checkout Session (subscription).
    ZAWSZE wymaga Bearer JWT (nawet gdy AUTH_REQUIRED=0), żeby nie było anonymous.
    Metadata: supabase_user_id + plan → webhook ustawia profiles.plan.
    """
    plan = (body.plan or "").lower().strip()
    if plan not in ("standard", "pro"):
        raise HTTPException(status_code=400, detail="plan must be standard or pro")

    if not authorization or not authorization.lower().startswith("bearer "):
        raise HTTPException(
            status_code=401,
            detail="Login required: missing Authorization Bearer token",
        )
    token = authorization.split(" ", 1)[1].strip()
    try:
        user = auth.verify_supabase_jwt(token)
    except Exception as e:
        raise HTTPException(status_code=401, detail=f"Login required: invalid token ({e})")
    uid = str(user.get("id") or "")
    if not uid:
        raise HTTPException(status_code=401, detail="Login required: no user id in token")
    try:
        prof = auth.ensure_profile(uid, email=user.get("email"))
    except Exception as e:
        raise HTTPException(status_code=500, detail=f"Profile error: {e}")

    secret = (os.environ.get("STRIPE_SECRET_KEY") or "").strip()
    if not secret or not secret.startswith("sk_"):
        raise HTTPException(status_code=503, detail="STRIPE_SECRET_KEY not configured on server")

    price_standard = (os.environ.get("STRIPE_PRICE_STANDARD") or "").strip()
    price_pro = (os.environ.get("STRIPE_PRICE_PRO") or "").strip()
    price_id = price_pro if plan == "pro" else price_standard
    if not price_id or not price_id.startswith("price_"):
        raise HTTPException(
            status_code=503,
            detail=f"Missing env STRIPE_PRICE_{plan.upper()} (must be price_...)",
        )

    success = (body.success_url or "").strip()
    cancel = (body.cancel_url or "").strip() or "https://future-fin-scan.lovable.app/pricing"

    # Zawsze ląduj na /analiza (unikaj /billing/success → 404 na Lovable SPA)
    if not success or "billing/success" in success:
        origin = "https://future-fin-scan.lovable.app"
        if cancel.startswith("http"):
            try:
                from urllib.parse import urlparse
                origin = f"{urlparse(cancel).scheme}://{urlparse(cancel).netloc}"
            except Exception:
                pass
        success = f"{origin}/analiza?session_id={{CHECKOUT_SESSION_ID}}"
    elif "{CHECKOUT_SESSION_ID}" not in success:
        sep = "&" if "?" in success else "?"
        success = f"{success}{sep}session_id={{CHECKOUT_SESSION_ID}}"

    try:
        import stripe
        stripe.api_key = secret
        checkout_kwargs = dict(
            mode="subscription",
            line_items=[{"price": price_id, "quantity": 1}],
            success_url=success,
            cancel_url=cancel,
            client_reference_id=uid,
            metadata={
                "supabase_user_id": uid,
                "plan": plan,
            },
            subscription_data={
                "metadata": {
                    "supabase_user_id": uid,
                    "plan": plan,
                }
            },
            allow_promotion_codes=True,
        )
        # Reuse existing Stripe customer when known (portal + upgrades)
        existing_customer = (prof.get("stripe_customer_id") or "").strip()
        if existing_customer:
            checkout_kwargs["customer"] = existing_customer
        else:
            email = (user.get("email") or prof.get("email") or "").strip()
            if email:
                checkout_kwargs["customer_email"] = email
        session = stripe.checkout.Session.create(**checkout_kwargs)
    except Exception as e:
        print("[stripe] create-checkout error:", e)
        raise HTTPException(status_code=502, detail=f"Stripe error: {e}")

    return {
        "url": session.url,
        "session_id": session.id,
        "plan": plan,
    }






@app.post("/billing/portal")
def billing_portal(
    authorization: Optional[str] = Header(None),
):
    """
    Stripe Customer Portal – anulowanie odnawiania / zarządzanie subskrypcją.
    Wymaga Bearer JWT. customer_id z profiles.stripe_customer_id (z webhooka checkout).
    Env opcjonalnie: BILLING_PORTAL_RETURN_URL
    """
    if not authorization or not authorization.lower().startswith("bearer "):
        raise HTTPException(
            status_code=401,
            detail="Login required: missing Authorization Bearer token",
        )
    token = authorization.split(" ", 1)[1].strip()
    try:
        user = auth.verify_supabase_jwt(token)
    except Exception as e:
        raise HTTPException(status_code=401, detail=f"Login required: invalid token ({e})")
    uid = str(user.get("id") or "")
    if not uid:
        raise HTTPException(status_code=401, detail="Login required: no user id in token")

    try:
        prof = auth.ensure_profile(uid, email=user.get("email"))
    except Exception as e:
        raise HTTPException(status_code=500, detail=f"Profile error: {e}")

    customer_id = (prof.get("stripe_customer_id") or "").strip()
    if not customer_id:
        raise HTTPException(
            status_code=400,
            detail="No Stripe customer on this account. Buy a plan first.",
        )

    secret = (os.environ.get("STRIPE_SECRET_KEY") or "").strip()
    if not secret or not secret.startswith("sk_"):
        raise HTTPException(status_code=503, detail="STRIPE_SECRET_KEY not configured on server")

    return_url = (os.environ.get("BILLING_PORTAL_RETURN_URL") or "").strip()
    if not return_url:
        return_url = "https://future-fin-scan.lovable.app/konto"

    try:
        import stripe
        stripe.api_key = secret
        session = stripe.billing_portal.Session.create(
            customer=customer_id,
            return_url=return_url,
        )
    except Exception as e:
        print("[stripe] portal error:", e)
        raise HTTPException(status_code=502, detail=f"Stripe portal error: {e}")

    return {"url": session.url}


@app.get("/billing/confirm-session")
def confirm_session(
    session_id: str = Query(..., description="Stripe Checkout session id (cs_...)"),
    authorization: Optional[str] = Header(None),
):
    """
    Zapasowe ustawienie planu po powrocie z Stripe (gdy webhook nie dojdzie).
    Front: /billing/success?session_id=cs_...
    """
    session_id = (session_id or "").strip()
    if not session_id.startswith("cs_"):
        raise HTTPException(status_code=400, detail="Invalid session_id")

    # opcjonalnie zweryfikuj usera z JWT
    uid_from_jwt = None
    if authorization and authorization.lower().startswith("bearer "):
        try:
            user = auth.verify_supabase_jwt(authorization.split(" ", 1)[1].strip())
            uid_from_jwt = str(user.get("id") or "")
        except Exception as e:
            print("[stripe] confirm jwt:", e)

    secret = (os.environ.get("STRIPE_SECRET_KEY") or "").strip()
    if not secret:
        raise HTTPException(status_code=503, detail="STRIPE_SECRET_KEY missing")

    try:
        import stripe
        stripe.api_key = secret
        sess = stripe.checkout.Session.retrieve(session_id)
    except Exception as e:
        raise HTTPException(status_code=502, detail=f"Stripe retrieve: {e}")

    status = getattr(sess, "payment_status", None) or (sess.get("payment_status") if isinstance(sess, dict) else None)
    if status not in ("paid", "no_payment_required"):
        # subscription mode often "paid" after success
        mode = getattr(sess, "mode", None) or (sess.get("mode") if isinstance(sess, dict) else None)
        sc = getattr(sess, "status", None) or (sess.get("status") if isinstance(sess, dict) else None)
        if sc not in ("complete",):
            raise HTTPException(status_code=400, detail=f"Session not paid/complete (payment_status={status}, status={sc})")

    if isinstance(sess, dict):
        meta = sess.get("metadata") or {}
        client_ref = sess.get("client_reference_id")
    else:
        meta = getattr(sess, "metadata", None) or {}
        if hasattr(meta, "to_dict"):
            try:
                meta = meta.to_dict()
            except Exception:
                meta = dict(meta) if meta else {}
        elif not isinstance(meta, dict):
            try:
                meta = dict(meta)
            except Exception:
                meta = {}
        client_ref = getattr(sess, "client_reference_id", None)

    uid = (meta.get("supabase_user_id") or meta.get("user_id") or client_ref or "")
    uid = str(uid).strip()
    plan = (meta.get("plan") or "").lower().strip()

    if uid_from_jwt and uid and uid_from_jwt != uid:
        raise HTTPException(status_code=403, detail="Session user mismatch")
    if not uid:
        uid = uid_from_jwt or ""
    if not uid:
        raise HTTPException(status_code=400, detail="No user id in session metadata")
    if plan not in auth.VALID_PLANS or plan == "demo":
        raise HTTPException(status_code=400, detail=f"Invalid plan in session: {plan!r}")

    customer_id = None
    sub_id = None
    period_end = None
    sub_status = "active"
    try:
        if isinstance(sess, dict):
            customer_id = sess.get("customer")
            sub_id = sess.get("subscription")
        else:
            customer_id = getattr(sess, "customer", None)
            sub_id = getattr(sess, "subscription", None)
        if sub_id:
            sub = stripe.Subscription.retrieve(str(sub_id))
            sub_d = sub.to_dict() if hasattr(sub, "to_dict") else dict(sub)
            ts = sub_d.get("current_period_end")
            if ts:
                from datetime import datetime, timezone
                period_end = datetime.fromtimestamp(int(ts), tz=timezone.utc).isoformat()
            sub_status = (sub_d.get("status") or "active").lower()
    except Exception as e:
        print("[stripe] confirm retrieve sub", e)

    try:
        auth.apply_subscription_state(
            uid,
            plan=plan,
            status=sub_status,
            period_end=period_end,
            customer_id=str(customer_id) if customer_id else None,
            subscription_id=str(sub_id) if sub_id else None,
        )
    except Exception as e:
        print("[stripe] confirm set_plan error", e)
        raise HTTPException(status_code=500, detail=f"set_plan failed: {e}")

    print(f"[stripe] confirm-session OK plan={plan} user={uid} until={period_end}")
    return {
        "ok": True,
        "plan": plan,
        "user_id": uid,
        "subscription_status": sub_status,
        "plan_period_end": period_end,
        "next_payment_at": period_end,
    }


@app.post("/billing/stripe-webhook")
async def stripe_webhook(request: Request):
    """
    Pełny cykl subskrypcji Stripe → profiles.

    Eventy (ustaw w Stripe Dashboard → Webhooks):
      - checkout.session.completed
      - customer.subscription.updated
      - customer.subscription.deleted
      - invoice.paid
      - invoice.payment_failed

    URL: https://findash-api-rtxz.onrender.com/billing/stripe-webhook
    """
    secret = os.environ.get("STRIPE_WEBHOOK_SECRET") or ""
    payload = await request.body()
    sig = request.headers.get("stripe-signature", "")

    if not secret:
        try:
            import json
            event = json.loads(payload.decode("utf-8"))
        except Exception:
            raise HTTPException(status_code=400, detail="Bad payload")
    else:
        try:
            import stripe
            event = stripe.Webhook.construct_event(payload, sig, secret)
        except Exception as e:
            raise HTTPException(status_code=400, detail=f"Webhook error: {e}")

    if isinstance(event, dict):
        etype = event.get("type")
        data_obj = (event.get("data") or {}).get("object") or {}
    else:
        etype = getattr(event, "type", None)
        data = getattr(event, "data", None)
        data_obj = getattr(data, "object", None) if data is not None else None
        if data_obj is not None and hasattr(data_obj, "to_dict"):
            try:
                data_obj = data_obj.to_dict()
            except Exception:
                pass
        if data_obj is None:
            data_obj = {}

    def _as_dict(obj: Any) -> Dict[str, Any]:
        if obj is None:
            return {}
        if isinstance(obj, dict):
            return obj
        if hasattr(obj, "to_dict"):
            try:
                return obj.to_dict()
            except Exception:
                pass
        try:
            return dict(obj)
        except Exception:
            return {}

    def _meta(obj: Dict[str, Any]) -> Dict[str, Any]:
        m = obj.get("metadata") or {}
        return m if isinstance(m, dict) else _as_dict(m)

    def _uid_from(obj: Dict[str, Any], *extra_meta_sources: Dict[str, Any]) -> Optional[str]:
        meta = _meta(obj)
        for src in extra_meta_sources:
            if src:
                meta = {**_meta(src), **meta}
        uid = (
            meta.get("supabase_user_id")
            or meta.get("user_id")
            or obj.get("client_reference_id")
        )
        return str(uid).strip() if uid else None

    def _iso_from_ts(ts: Any) -> Optional[str]:
        if ts is None:
            return None
        try:
            from datetime import datetime, timezone
            return datetime.fromtimestamp(int(ts), tz=timezone.utc).isoformat()
        except Exception:
            return None

    def _plan_from_meta(meta: Dict[str, Any]) -> Optional[str]:
        p = (meta.get("plan") or "").lower().strip()
        return p if p in ("standard", "pro") else None

    data_obj = _as_dict(data_obj)

    try:
        import stripe as stripe_mod
        stripe_mod.api_key = (os.environ.get("STRIPE_SECRET_KEY") or "").strip()
    except Exception:
        stripe_mod = None  # type: ignore

    # ----- checkout.session.completed -----
    if etype == "checkout.session.completed":
        meta = _meta(data_obj)
        uid = _uid_from(data_obj)
        plan = _plan_from_meta(meta)
        customer_id = data_obj.get("customer")
        sub_id = data_obj.get("subscription")
        period_end = None
        status = "active"
        if sub_id and stripe_mod and getattr(stripe_mod, "api_key", None):
            try:
                sub = stripe_mod.Subscription.retrieve(str(sub_id))
                sub_d = sub.to_dict() if hasattr(sub, "to_dict") else _as_dict(sub)
                period_end = _iso_from_ts(sub_d.get("current_period_end"))
                status = (sub_d.get("status") or "active").lower()
                sm = _meta(sub_d)
                if not plan:
                    plan = _plan_from_meta(sm)
                if not uid:
                    uid = sm.get("supabase_user_id") or sm.get("user_id")
            except Exception as e:
                print("[stripe] retrieve sub after checkout", e)
        print(f"[stripe] checkout.session.completed uid={uid!r} plan={plan!r} sub={sub_id!r}")
        if uid and plan in auth.VALID_PLANS and plan != "demo":
            try:
                auth.apply_subscription_state(
                    str(uid),
                    plan=plan,
                    status=status,
                    period_end=period_end,
                    customer_id=str(customer_id) if customer_id else None,
                    subscription_id=str(sub_id) if sub_id else None,
                )
                print(f"[stripe] plan set OK plan={plan} user={uid} until={period_end}")
            except Exception as e:
                print("[stripe] set after checkout error", e)
                raise HTTPException(status_code=500, detail=str(e))
        else:
            print("[stripe] skip checkout set_plan (uid/plan incomplete)")

    # ----- subscription updated / deleted -----
    elif etype in ("customer.subscription.updated", "customer.subscription.deleted"):
        sub = data_obj
        meta = _meta(sub)
        uid = meta.get("supabase_user_id") or meta.get("user_id")
        plan = _plan_from_meta(meta)
        status = (sub.get("status") or "").lower()
        period_end = _iso_from_ts(sub.get("current_period_end"))
        customer_id = sub.get("customer")
        sub_id = sub.get("id")
        print(f"[stripe] {etype} uid={uid!r} status={status} plan={plan!r}")

        # lookup uid by subscription id if metadata missing
        if not uid and sub_id and auth.SUPABASE_URL and auth.SUPABASE_SERVICE:
            try:
                import requests as req
                url = (
                    f"{auth.SUPABASE_URL}/rest/v1/profiles"
                    f"?stripe_subscription_id=eq.{sub_id}&select=id,plan"
                )
                r = req.get(url, headers=auth._sb_headers(True), timeout=15)
                if r.status_code == 200 and r.json():
                    uid = r.json()[0].get("id")
            except Exception as e:
                print("[stripe] lookup by sub id", e)

        if not uid:
            print("[stripe] subscription event without uid – skip")
        elif etype == "customer.subscription.deleted" or status in (
            "canceled", "cancelled", "unpaid", "incomplete_expired"
        ):
            try:
                auth.apply_subscription_state(
                    str(uid),
                    demote_to_demo=True,
                    status=status or "canceled",
                    period_end=period_end,
                    customer_id=str(customer_id) if customer_id else None,
                    subscription_id=str(sub_id) if sub_id else None,
                )
                print(f"[stripe] demoted to demo user={uid}")
            except Exception as e:
                print("[stripe] demote error", e)
        else:
            # active / past_due / trialing
            try:
                auth.apply_subscription_state(
                    str(uid),
                    plan=plan,  # may be None → keep existing plan field
                    status=status or "active",
                    period_end=period_end,
                    customer_id=str(customer_id) if customer_id else None,
                    subscription_id=str(sub_id) if sub_id else None,
                )
                # past_due: nie nadajemy wyższego planu; status zapisany, enforce w /me
                print(f"[stripe] sub updated user={uid} status={status} until={period_end}")
            except Exception as e:
                print("[stripe] sub update error", e)

    # ----- invoice.paid → odnów okres, upewnij się że plan płatny -----
    elif etype == "invoice.paid":
        inv = data_obj
        meta = _meta(inv)
        sub_id = inv.get("subscription")
        customer_id = inv.get("customer")
        uid = meta.get("supabase_user_id") or meta.get("user_id")
        plan = _plan_from_meta(meta)
        period_end = None
        status = "active"
        if sub_id and stripe_mod and getattr(stripe_mod, "api_key", None):
            try:
                sub = stripe_mod.Subscription.retrieve(str(sub_id))
                sub_d = sub.to_dict() if hasattr(sub, "to_dict") else _as_dict(sub)
                period_end = _iso_from_ts(sub_d.get("current_period_end"))
                status = (sub_d.get("status") or "active").lower()
                sm = _meta(sub_d)
                if not uid:
                    uid = sm.get("supabase_user_id") or sm.get("user_id")
                if not plan:
                    plan = _plan_from_meta(sm)
            except Exception as e:
                print("[stripe] invoice.paid retrieve sub", e)
        if not uid and sub_id and auth.SUPABASE_URL and auth.SUPABASE_SERVICE:
            try:
                import requests as req
                url = (
                    f"{auth.SUPABASE_URL}/rest/v1/profiles"
                    f"?stripe_subscription_id=eq.{sub_id}&select=id,plan"
                )
                r = req.get(url, headers=auth._sb_headers(True), timeout=15)
                if r.status_code == 200 and r.json():
                    row = r.json()[0]
                    uid = row.get("id")
                    if not plan:
                        p = (row.get("plan") or "").lower()
                        plan = p if p in ("standard", "pro") else None
            except Exception as e:
                print("[stripe] invoice.paid lookup", e)
        print(f"[stripe] invoice.paid uid={uid!r} plan={plan!r}")
        if uid and plan in ("standard", "pro"):
            try:
                auth.apply_subscription_state(
                    str(uid),
                    plan=plan,
                    status=status,
                    period_end=period_end,
                    customer_id=str(customer_id) if customer_id else None,
                    subscription_id=str(sub_id) if sub_id else None,
                )
            except Exception as e:
                print("[stripe] invoice.paid apply", e)

    # ----- invoice.payment_failed → past_due; po okresie grace enforce → demo -----
    elif etype == "invoice.payment_failed":
        inv = data_obj
        meta = _meta(inv)
        sub_id = inv.get("subscription")
        customer_id = inv.get("customer")
        uid = meta.get("supabase_user_id") or meta.get("user_id")
        period_end = None
        if sub_id and stripe_mod and getattr(stripe_mod, "api_key", None):
            try:
                sub = stripe_mod.Subscription.retrieve(str(sub_id))
                sub_d = sub.to_dict() if hasattr(sub, "to_dict") else _as_dict(sub)
                period_end = _iso_from_ts(sub_d.get("current_period_end"))
                sm = _meta(sub_d)
                if not uid:
                    uid = sm.get("supabase_user_id") or sm.get("user_id")
            except Exception as e:
                print("[stripe] payment_failed retrieve", e)
        if not uid and sub_id and auth.SUPABASE_URL and auth.SUPABASE_SERVICE:
            try:
                import requests as req
                url = (
                    f"{auth.SUPABASE_URL}/rest/v1/profiles"
                    f"?stripe_subscription_id=eq.{sub_id}&select=id"
                )
                r = req.get(url, headers=auth._sb_headers(True), timeout=15)
                if r.status_code == 200 and r.json():
                    uid = r.json()[0].get("id")
            except Exception as e:
                print("[stripe] payment_failed lookup", e)
        print(f"[stripe] invoice.payment_failed uid={uid!r}")
        if uid:
            try:
                auth.apply_subscription_state(
                    str(uid),
                    status="past_due",
                    period_end=period_end,
                    customer_id=str(customer_id) if customer_id else None,
                    subscription_id=str(sub_id) if sub_id else None,
                )
                # Nie ustawiamy od razu demo – Stripe ponawia; po cancel/deleted → demo.
                # enforce_subscription_access zdejmie plan gdy period_end minie + past_due.
            except Exception as e:
                print("[stripe] payment_failed apply", e)

    return {"received": True}





class AdminSetPlanBody(BaseModel):
    user_id: Optional[str] = None
    email: Optional[str] = None
    plan: str = Field(..., description="demo|standard|pro")


def _require_admin(x_admin_secret: Optional[str] = Header(None, alias="X-Admin-Secret")) -> None:
    expected = (os.environ.get("ADMIN_SECRET") or "").strip()
    if not expected:
        raise HTTPException(
            status_code=503,
            detail="Set ADMIN_SECRET on Render to manage plans",
        )
    if not x_admin_secret or x_admin_secret.strip() != expected:
        raise HTTPException(status_code=403, detail="Invalid admin secret")


@app.post("/billing/admin/set-plan")
def admin_set_plan(
    body: AdminSetPlanBody,
    x_admin_secret: Optional[str] = Header(None, alias="X-Admin-Secret"),
):
    """
    Admin: ustaw plan userowi (Render/Supabase profiles = źródło prawdy).
    Header: X-Admin-Secret: <ADMIN_SECRET z Render>
    Body JSON: {"user_id":"uuid","plan":"standard"} albo {"email":"...","plan":"pro"}
    """
    _require_admin(x_admin_secret)
    plan = (body.plan or "").lower().strip()
    if plan not in auth.VALID_PLANS:
        raise HTTPException(status_code=400, detail="plan must be demo|standard|pro")

    uid = (body.user_id or "").strip()
    if not uid and body.email:
        # lookup po email w profiles
        if not auth.SUPABASE_URL or not auth.SUPABASE_SERVICE:
            raise HTTPException(status_code=503, detail="Supabase service not configured")
        import requests as req
        url = f"{auth.SUPABASE_URL}/rest/v1/profiles?email=eq.{body.email.strip()}&select=id,email,plan"
        r = req.get(url, headers=auth._sb_headers(True), timeout=15)
        if r.status_code != 200:
            raise HTTPException(status_code=502, detail=f"profiles lookup: {r.status_code} {r.text[:200]}")
        rows = r.json() or []
        if not rows:
            raise HTTPException(status_code=404, detail="No profile with that email")
        uid = str(rows[0]["id"])
    if not uid:
        raise HTTPException(status_code=400, detail="user_id or email required")

    try:
        auth.set_plan(uid, plan)
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))
    prof = auth.fetch_profile(uid) or {"id": uid, "plan": plan}
    return {"ok": True, "user_id": uid, "plan": (prof.get("plan") or plan), "email": prof.get("email")}


@app.get("/billing/admin/profile")
def admin_get_profile(
    user_id: Optional[str] = Query(None),
    email: Optional[str] = Query(None),
    x_admin_secret: Optional[str] = Header(None, alias="X-Admin-Secret"),
):
    """Admin: podgląd planu. Header X-Admin-Secret."""
    _require_admin(x_admin_secret)
    if email and not user_id:
        import requests as req
        url = f"{auth.SUPABASE_URL}/rest/v1/profiles?email=eq.{email.strip()}&select=*"
        r = req.get(url, headers=auth._sb_headers(True), timeout=15)
        if r.status_code != 200:
            raise HTTPException(status_code=502, detail=r.text[:300])
        rows = r.json() or []
        if not rows:
            raise HTTPException(status_code=404, detail="not found")
        return rows[0]
    if not user_id:
        raise HTTPException(status_code=400, detail="user_id or email")
    prof = auth.fetch_profile(user_id)
    if not prof:
        raise HTTPException(status_code=404, detail="not found")
    return prof


@app.post("/billing/set-plan-dev")
def set_plan_dev(
    plan: str = Query(..., description="demo|standard|pro"),
    prof: Dict[str, Any] = Depends(get_profile),
):
    """Tylko gdy DEV_AUTH_BYPASS=1 – ręczne ustawienie planu do testów."""
    if not auth.DEV_AUTH_BYPASS:
        raise HTTPException(status_code=403, detail="Only available when DEV_AUTH_BYPASS=1")
    auth.set_plan(prof["id"], plan)
    prof2 = auth.ensure_profile(prof["id"], email=prof.get("email"))
    return auth.public_me(prof2)



@app.get("/gov/contracts")
def gov_contracts(
    q: Optional[str] = Query(None, description="Słowa kluczowe (np. semiconductor, cybersecurity)"),
    company: Optional[str] = Query(None, description="Nazwa odbiorcy / firmy"),
    days: int = Query(30, ge=1, le=1825, description="Okres wstecz od dziś"),
    limit: int = Query(25, ge=1, le=100),
    page: int = Query(1, ge=1, le=50),
    min_amount: Optional[float] = Query(None, ge=0, description="Minimalna kwota kontraktu USD"),
    min_stars: int = Query(1, ge=1, le=3, description="Min importance stars 1-3"),
    sort: str = Query("Start Date", description="Start Date | Award Amount | End Date"),
    order: str = Query("desc", description="desc = najnowsze / największe pierwsze"),
    prof: Dict[str, Any] = Depends(get_profile),
):
    """Przyznane kontrakty federalne USA. Bez q/company = lista najnowszych w okresie."""
    _gate(prof, "gov_contracts")
    keywords = [q] if q and q.strip() else None
    data = gov.search_awarded_contracts(
        keywords=keywords,
        recipient_name=company,
        days=days,
        limit=limit,
        page=page,
        min_amount=min_amount,
        min_stars=min_stars,
        sort_by=sort,
        order=order,
    )
    if not data.get("ok"):
        raise HTTPException(status_code=502, detail=data.get("error") or "USASpending error")
    return data


@app.get("/gov/contracts/latest")
def gov_contracts_latest(
    days: int = Query(30, ge=1, le=365, description="Ile dni wstecz"),
    limit: int = Query(40, ge=1, le=100),
    min_stars: int = Query(1, ge=1, le=3, description="Min importance stars 1-3"),
    prof: Dict[str, Any] = Depends(get_profile),
):
    """Najnowsze przyznane kontrakty federalne (lista pod zakładkę Kontrakty USA)."""
    _gate(prof, "gov_contracts")
    data = gov.latest_awarded_contracts(days=days, limit=limit, min_stars=min_stars)
    if not data.get("ok"):
        raise HTTPException(status_code=502, detail=data.get("error") or "USASpending error")
    return data


@app.get("/gov/contracts/company/{name}")
def gov_contracts_company(
    name: str,
    days: int = Query(365, ge=1, le=1825),
    limit: int = Query(25, ge=1, le=100),
    min_stars: int = Query(1, ge=1, le=3, description="Min importance stars 1-3"),
    prof: Dict[str, Any] = Depends(get_profile),
):
    """Kontrakty przyznane firmie (po nazwie recipient)."""
    _gate(prof, "gov_contracts")
    data = gov.search_by_company_name(name, days=days, limit=limit, min_stars=min_stars)
    if not data.get("ok"):
        raise HTTPException(status_code=502, detail=data.get("error") or "USASpending error")
    return data






@app.get("/congress/trades")
def congress_trades_list(
    ticker: Optional[str] = Query(None, description="Filter by ticker e.g. NVDA"),
    action: Optional[str] = Query(None, description="buy | sell"),
    chamber: Optional[str] = Query(None, description="house | senate"),
    limit: int = Query(40, ge=1, le=100),
    min_stars: int = Query(1, ge=1, le=3, description="Min importance stars 1-3"),
    prof: Dict[str, Any] = Depends(get_profile),
):
    """
    Congress STOCK Act disclosures (House + Senate).
    Pro plan feature.
    Each row includes importance / importance_stars (1–3).
    """
    _gate(prof, "congress_trades")
    data = congress.search_trades(
        ticker=ticker,
        action=action,
        chamber=chamber,
        limit=limit,
        min_stars=min_stars,
    )
    if not data.get("ok"):
        raise HTTPException(status_code=502, detail=data.get("error") or "Congress trades upstream error")
    return data


@app.get("/congress/trades/ticker/{symbol}")
def congress_trades_ticker(
    symbol: str,
    limit: int = Query(40, ge=1, le=100),
    min_stars: int = Query(1, ge=1, le=3, description="Min importance stars 1-3"),
    prof: Dict[str, Any] = Depends(get_profile),
):
    """Congress disclosures for one ticker."""
    _gate(prof, "congress_trades")
    data = congress.trades_for_ticker(symbol, limit=limit, min_stars=min_stars)
    if not data.get("ok"):
        raise HTTPException(status_code=502, detail=data.get("error") or "Congress trades upstream error")
    return data


@app.get("/congress/trades/latest")
def congress_trades_latest(
    limit: int = Query(40, ge=1, le=100),
    min_stars: int = Query(1, ge=1, le=3, description="Min importance stars 1-3"),
    prof: Dict[str, Any] = Depends(get_profile),
):
    """Newest disclosures."""
    _gate(prof, "congress_trades")
    data = congress.latest_trades(limit=limit, min_stars=min_stars)
    if not data.get("ok"):
        raise HTTPException(status_code=502, detail=data.get("error") or "Congress trades upstream error")
    return data



# ---------------------------------------------------------------------------
# User portfolio watchlist (Pro) — stored on profiles.portfolio_tickers
# SQL (once): alter table public.profiles add column if not exists portfolio_tickers text default '[]';
# ---------------------------------------------------------------------------

class PortfolioBody(BaseModel):
    tickers: List[str] = Field(default_factory=list)


class AiFeedbackBody(BaseModel):
    ticker: str
    hit_rate: Optional[float] = None
    note: Optional[str] = None
    narrative_ok: Optional[bool] = None
    horizon: Optional[str] = "3M"
    quality: Optional[str] = None
    predicted_change_pct: Optional[float] = None


class AiOutcomeBody(BaseModel):
    ticker: str
    horizon: Optional[str] = "3M"
    predicted_change_pct: Optional[float] = None
    realized_change_pct: Optional[float] = None
    hit_rate_at_forecast: Optional[float] = None
    note: Optional[str] = None


def _parse_portfolio(raw: Any) -> List[str]:
    import json as _json
    if raw is None:
        return []
    if isinstance(raw, list):
        seq = raw
    else:
        s = str(raw).strip()
        if not s:
            return []
        try:
            seq = _json.loads(s)
        except Exception:
            seq = [x.strip() for x in s.replace(";", ",").split(",")]
    out, seen = [], set()
    for x in seq:
        u = str(x).upper().strip()
        if not u or len(u) > 12 or u in seen:
            continue
        seen.add(u)
        out.append(u)
        if len(out) >= 40:
            break
    return out


@app.get("/me/portfolio")
def me_portfolio(prof: Dict[str, Any] = Depends(get_profile)):
    _gate(prof, "portfolio")
    raw = None
    try:
        full = auth.fetch_profile(prof["id"]) or prof
        raw = full.get("portfolio_tickers")
    except Exception:
        raw = prof.get("portfolio_tickers")
    tickers = _parse_portfolio(raw)
    return {"ok": True, "tickers": tickers, "count": len(tickers)}


@app.put("/me/portfolio")
def me_portfolio_put(body: PortfolioBody, prof: Dict[str, Any] = Depends(get_profile)):
    _gate(prof, "portfolio")
    import json as _json
    tickers = _parse_portfolio(body.tickers)
    try:
        auth._update_profile(prof["id"], {"portfolio_tickers": _json.dumps(tickers)})
    except Exception as e:
        # Column may be missing — still return list; client keeps localStorage
        return {
            "ok": True,
            "tickers": tickers,
            "count": len(tickers),
            "persisted": False,
            "warning": str(e)[:180],
        }
    return {"ok": True, "tickers": tickers, "count": len(tickers), "persisted": True}


@app.post("/congress/portfolio/check")
def congress_portfolio_check(body: PortfolioBody, prof: Dict[str, Any] = Depends(get_profile)):
    """For each portfolio ticker, list matching Congress disclosures."""
    _gate(prof, "congress_trades")
    tickers = _parse_portfolio(body.tickers)
    if not tickers:
        return {"ok": True, "tickers": [], "matches": [], "summary": {"with_trades": 0, "total": 0}}
    matches = []
    with_trades = 0
    for tk in tickers:
        try:
            data = congress.trades_for_ticker(tk, limit=12, min_stars=1)
            rows = list(data.get("results") or []) if data.get("ok") else []
        except Exception:
            rows = []
        if rows:
            with_trades += 1
        matches.append({
            "ticker": tk,
            "count": len(rows),
            "has_congress_activity": bool(rows),
            "trades": rows[:12],
        })
    return {
        "ok": True,
        "tickers": tickers,
        "matches": matches,
        "summary": {"with_trades": with_trades, "total": len(tickers)},
        "disclaimer": "STOCK Act disclosures only. Not investment advice. Reporting lag applies.",
    }


# ---------------------------------------------------------------------------
# CRYPTO – ten sam silnik, BEZ mutacji core.sector_mapping, BEZ parallel spam
# ---------------------------------------------------------------------------
CRYPTO_PAIRS = [
    "BTC/USD", "ETH/USD", "SOL/USD", "XRP/USD", "ADA/USD",
    "DOGE/USD", "AVAX/USD", "LINK/USD", "DOT/USD", "LTC/USD",
]



def _crypto_cache_key(pair: str, hz: str) -> str:
    return f"crypto_v1|{pair}|{hz}|{time.strftime('%Y-%m-%d')}"


def _crypto_payload_from_raw(pair: str, hz: str, days: int, raw: dict) -> dict:
    return {
        "ticker": raw.get("symbol") or pair,
        "symbol": pair,
        "horizon": hz,
        "days_forward": days,
        "current_price": raw.get("current_price"),
        "predicted_price": raw.get("predicted_price"),
        "predicted_change_pct": raw.get("predicted_change_pct"),
        "direction": raw.get("direction") or "NEUTRAL",
        "rsi": raw.get("rsi"),
        "sector": "Crypto",
        "fundamental_rating": None,
        "combined_score": raw.get("combined_score"),
        "hit_rate": raw.get("hit_rate"),
        "mae": raw.get("mae"),
        "n_significant": raw.get("n_significant"),
        "asset_class": "crypto",
        "engine": raw.get("engine"),
        "cached": False,
        "disclaimer": (
            "Crypto technical model (momentum/EMA/RSI). Not investment advice. High risk."
        ),
    }


def _precompute_crypto_once() -> None:
    """Policz wszystkie pary krypto 1M+3M i zapisz w _ANALYZE_CACHE."""
    pairs = list(CRYPTO_PAIRS)
    print(f"[crypto-precompute] start {len(pairs)} pairs × 1M/3M")
    now = time.time()
    for pair in pairs:
        for hz, days in (("1M", 21), ("3M", 63)):
            try:
                raw = core.analyze_crypto_pair(pair, days_forward=days)
                if not raw or raw.get("current_price") is None:
                    continue
                data = _crypto_payload_from_raw(pair, hz, days, raw)
                key = _crypto_cache_key(pair, hz)
                _ANALYZE_CACHE[key] = {"ts": now, "data": dict(data)}
            except Exception as e:
                print("[crypto-precompute]", pair, hz, e)
            time.sleep(0.2)
    print(f"[crypto-precompute] done, cache_size~{len(_ANALYZE_CACHE)}")

def _crypto_symbol(raw: str) -> str:
    s = (raw or "").strip().upper().replace(" ", "")
    if not s:
        raise HTTPException(status_code=400, detail="Empty crypto symbol")
    if s.startswith("X:") and s.endswith("USD") and len(s) > 5:
        return f"{s[2:-3]}/USD"
    if "/" in s:
        return s
    if s.endswith("USD") and len(s) > 3 and not s.isalpha():
        return f"{s[:-3]}/USD"
    if s.isalpha() and 2 <= len(s) <= 10:
        return f"{s}/USD"
    return s


@app.get("/crypto/tickers")
def crypto_tickers(prof: Dict[str, Any] = Depends(get_profile)):
    """Lista par + cena z cache analizy (bez live Twelve na każde wejście)."""
    _gate(prof, "crypto")
    items = []
    now = time.time()
    for pair in CRYPTO_PAIRS:
        price = None
        # prefer 1M precompute price
        for hz in ("1M", "3M"):
            row = _ANALYZE_CACHE.get(_crypto_cache_key(pair, hz))
            if row and now - float(row["ts"]) < _ANALYZE_CACHE_TTL:
                price = row["data"].get("current_price")
                if price is not None:
                    break
        items.append({
            "symbol": pair,
            "base": pair.split("/")[0],
            "quote": "USD",
            "price": _safe_float(price),
            "cached": price is not None,
        })
    return {
        "count": len(items),
        "items": items,
        "disclaimer": "Crypto prices from server cache (precompute). Not investment advice.",
    }


@app.get("/crypto/analyze/{symbol:path}")
def crypto_analyze(
    symbol: str,
    horizon: str = Query("1M", description="1M lub 3M"),
    refresh: int = Query(0),
    prof: Dict[str, Any] = Depends(get_profile),
):
    _gate(prof, "crypto")
    try:
        auth.check_analyze_quota(prof)
    except PermissionError as e:
        raise HTTPException(status_code=402, detail=str(e))

    pair = _crypto_symbol(symbol)
    days = _horizon_days(horizon)
    hz = "3M" if days > 30 else "1M"
    if refresh:
        for k in list(_ANALYZE_CACHE.keys()):
            if pair in k or pair.replace("/", "") in k.replace("/", ""):
                _ANALYZE_CACHE.pop(k, None)

    # CACHE-ONLY crypto
    cache_key = _crypto_cache_key(pair, hz)
    now = time.time()
    hit = _ANALYZE_CACHE.get(cache_key)
    if not hit or not hit.get("data"):
        # any-age fallback same day key prefix
        raise _cache_miss("Crypto forecast", pair)
    data = dict(hit["data"])
    data["cached"] = True

    if (prof.get("plan") or "demo").lower() == "demo":
        new_c = auth.increment_analyze(prof["id"], int(prof.get("analyze_count") or 0))
        prof["analyze_count"] = new_c

    data["plan"] = (prof.get("plan") or "demo").lower()
    data["analyze_remaining"] = auth.remaining_analyze(prof)
    return data


@app.get("/crypto/rankings")
def crypto_rankings(
    horizon: str = Query("1M"),
    limit: int = Query(8, ge=1, le=12),
    prof: Dict[str, Any] = Depends(get_profile),
):
    """Ranking krypto z cache precompute – bez Twelve per request."""
    _gate(prof, "crypto")
    days = _horizon_days(horizon)
    hz = "3M" if days > 30 else "1M"
    items = []
    now = time.time()
    for pair in CRYPTO_PAIRS:
        key = _crypto_cache_key(pair, hz)
        row = _ANALYZE_CACHE.get(key)
        if not row or now - float(row["ts"]) > _ANALYZE_CACHE_TTL:
            continue
        d = row["data"]
        if d.get("current_price") is None:
            continue
        items.append({
            "ticker": pair,
            "current_price": d.get("current_price"),
            "predicted_change_pct": d.get("predicted_change_pct"),
            "direction": d.get("direction") or "NEUTRAL",
            "sector": "Crypto",
            "fundamental_rating": None,
            "hit_rate": d.get("hit_rate"),
            "cached": True,
        })
    items.sort(
        key=lambda x: (x.get("predicted_change_pct") is not None, x.get("predicted_change_pct") or -999),
        reverse=True,
    )
    items = items[:limit]
    return {
        "horizon": hz,
        "items": items,
        "cached": True,
        "disclaimer": "Crypto from server precompute cache. Not investment advice.",
    }




@app.get("/ai/full/{ticker}")
def ai_full_analysis(
    ticker: str,
    horizon: str = Query("3M", description="3M or 6M only"),
    refresh: bool = Query(False, description="Rebuild AI text if cached; quant always from precompute"),
    prof: Dict[str, Any] = Depends(get_profile),
):
    """
    AI Brief: horizons 3M / 6M.
    Quant/fundamentals/3Y ONLY from precompute cache (no Twelve on this path).
    AI text: serve cache, or build once via Gemini and store (still no Twelve).
    """
    _gate(prof, "ai_brief")
    if not ai_full.configured():
        raise HTTPException(
            status_code=503,
            detail="GEMINI_API_KEY not configured on server. Set it in Render Environment.",
        )
    t = ticker.upper().strip()
    hz = _ai_horizon_label(horizon)

    quant = _pc_get(t, hz, allow_stale=True)
    if not quant and hz == "6M":
        quant = _pc_get(t, "3M", allow_stale=True)
    if not quant:
        raise _cache_miss("AI quant/forecast", t)

    if not refresh:
        try:
            cached_ai = ai_full.peek_cache(t, hz)
            if cached_ai:
                data = dict(cached_ai)
                data["cached"] = True
                data["plan"] = (prof.get("plan") or "demo").lower()
                data["mode"] = "four_agents_cached"
                data["quant_source"] = "precompute"
                return data
        except Exception:
            pass

    # Build AI text from cached quant + cached fund/3Y only (Gemini, never Twelve)
    fundamentals = _feat_get("FUND", t, max_age=_PRECOMPUTE_SERVE_MAX_AGE)
    perspective = _feat_get("PERSP3Y", t, max_age=_PRECOMPUTE_SERVE_MAX_AGE)
    try:
        data = ai_full.build_full(
            t,
            quant,
            fundamentals=fundamentals if isinstance(fundamentals, dict) else None,
            perspective=perspective if isinstance(perspective, dict) else None,
            horizon=hz,
            use_cache=not refresh,
        )
    except Exception as e:
        print("[ai_full] error", e)
        raise HTTPException(status_code=502, detail=f"AI analysis failed: {e}")
    data = dict(data)
    data["plan"] = (prof.get("plan") or "demo").lower()
    data["mode"] = "four_agents"
    data["quant_source"] = "precompute"
    data["cached"] = False
    data["agents_used"] = data.get("agents_used") or [
        "fundamentals",
        "quant",
        "world_news",
        "editor",
    ]
    return data



@app.post("/ai/feedback")
def ai_feedback(
    body: AiFeedbackBody,
    prof: Dict[str, Any] = Depends(get_profile),
):
    """Feedback only for AI calibration (Hit% / narrative). Does not change quant model."""
    _gate(prof, "ai_brief")
    return ai_full.add_feedback(
        body.ticker,
        hit_rate=body.hit_rate,
        note=body.note,
        narrative_ok=body.narrative_ok,
        horizon=body.horizon,
        quality=body.quality,
        predicted_change_pct=body.predicted_change_pct,
    )


@app.post("/ai/outcome")
def ai_outcome(
    body: AiOutcomeBody,
    prof: Dict[str, Any] = Depends(get_profile),
):
    """Log predicted vs realized — AI confidence only."""
    _gate(prof, "ai_brief")
    return ai_full.log_outcome(
        body.ticker,
        horizon=body.horizon,
        predicted_change_pct=body.predicted_change_pct,
        realized_change_pct=body.realized_change_pct,
        hit_rate_at_forecast=body.hit_rate_at_forecast,
        note=body.note,
    )


@app.get("/ai/feedback/summary")
def ai_feedback_summary(
    ticker: Optional[str] = Query(None),
    prof: Dict[str, Any] = Depends(get_profile),
):
    _gate(prof, "ai_brief")
    return ai_full.feedback_summary(ticker)


@app.get("/ai/brief/{ticker}")
def ai_news_brief(
    ticker: str,
    refresh: bool = Query(False, description="Bypass cache and regenerate"),
    prof: Dict[str, Any] = Depends(get_profile),
):
    """
    Multi-agent AI news brief (Gemini): headlines → news → risk → editor.
    Standard/Pro. Cached server-side (AI_BRIEF_CACHE_MINUTES).
    """
    _gate(prof, "ai_brief")
    if not ai_brief.configured():
        raise HTTPException(
            status_code=503,
            detail="GEMINI_API_KEY not configured on server",
        )
    try:
        data = ai_brief.build_brief(ticker, use_cache=not refresh)
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))
    except Exception as e:
        print("[ai_brief] error", e)
        raise HTTPException(status_code=502, detail=f"AI brief failed: {e}")
    data = dict(data)
    data["plan"] = (prof.get("plan") or "demo").lower()
    return data


@app.get("/ai/rankings")
def ai_rankings(
    horizon: str = Query("3M"),
    limit: int = Query(12, ge=1, le=50),
    prof: Dict[str, Any] = Depends(get_profile),
):
    """Top AI briefs already computed after deploy (3M/6M). Fills in as the board finishes."""
    _gate(prof, "ai_brief")
    hz = _ai_horizon_label(horizon)
    items = ai_full.ranking_rows(hz, limit=limit)
    return {
        "horizon": hz,
        "items": items,
        "count": len(items),
        "status": {
            "running": bool(_AI_BOARD_STATUS.get("running")),
            "done": _AI_BOARD_STATUS.get("done") or 0,
            "total": _AI_BOARD_STATUS.get("total") or 0,
            "last_ticker": _AI_BOARD_STATUS.get("last_ticker"),
            "last_horizon": _AI_BOARD_STATUS.get("last_horizon"),
            "last_error": _AI_BOARD_STATUS.get("last_error"),
            "last_run_ts": _AI_BOARD_STATUS.get("last_run_ts"),
        },
        "disclaimer": (
            "Ranked by AssetCore forecast %. AI text is cached from the post-deploy board. "
            "Not investment advice."
        ),
    }


@app.get("/ai/status")
def ai_status(prof: Dict[str, Any] = Depends(get_profile)):
    """Czy Gemini skonfigurowane (bez ujawniania klucza)."""
    _gate(prof, "ai_brief")
    st = ai_brief.status()
    if isinstance(st, dict):
        st = dict(st)
        st["board"] = {
            "running": bool(_AI_BOARD_STATUS.get("running")),
            "done": _AI_BOARD_STATUS.get("done") or 0,
            "total": _AI_BOARD_STATUS.get("total") or 0,
            "last_ticker": _AI_BOARD_STATUS.get("last_ticker"),
            "last_horizon": _AI_BOARD_STATUS.get("last_horizon"),
            "last_error": _AI_BOARD_STATUS.get("last_error"),
            "last_run_ts": _AI_BOARD_STATUS.get("last_run_ts"),
        }
    return st


@app.get("/")
def root():
    return {
        "service": "FinDash Analysis API",
        "docs": "/docs",
        "build": API_BUILD,
        "endpoints": [
            "GET /health",
            "GET /me",
            "GET /gov/contracts",
            "GET /plans",
            "GET /tickers",
            "GET /analyze/{ticker}?horizon=1M|3M",
            "GET /rankings?horizon=1M|3M&limit=12&order=top|bottom",
            "GET /fundamentals/{ticker}",
            "GET /ai/brief/{ticker}",
            "GET /ai/full/{ticker}",
            "GET /ai/rankings?horizon=1M|3M",
            "POST /ai/feedback",
            "POST /ai/outcome",
            "GET /ai/feedback/summary",
            "GET /ai/status",
            "GET /perspective-3y/{ticker}",
            "GET /hybrid/{ticker}",
            "GET /signals",
            "GET /crypto/tickers",
            "GET /crypto/analyze/{symbol}",
            "GET /crypto/rankings",
            "GET /precompute/status",
            "POST /precompute/run",
            "GET /keepalive",
            "GET /backtest/forecast/{ticker}",
            "GET /backtest/strategy/{ticker}",
            "GET /report/{ticker}",
            "GET /report/{ticker}/pdf",
            "GET /report/{ticker}/xlsx",
            "POST /billing/create-checkout",
            "GET /congress/trades",
            "GET /congress/trades/latest",
            "GET /congress/trades/ticker/{symbol}",
            "POST /billing/portal",
            "GET /billing/confirm-session",
            "POST /billing/stripe-webhook",
        ],
    }
