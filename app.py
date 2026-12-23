"""
Snuggle Vault Tracker — standalone service.
Tracks Snuggle vault LP positions (Base) for one or more wallets.
"""

import os
import time
import json
import fcntl
import base64
import hashlib
import hmac
import logging
import threading
from urllib.parse import urlencode

import requests
from flask import Flask, jsonify, request, Response, redirect, make_response
from flask_cors import CORS
from web3 import Web3
from dotenv import load_dotenv

from snuggle_adapter import (
    fetch_snuggle_positions,
    block_for_timestamp,
    holdings_at_block,
    VAULT_ADDRESS, VIEWHELPER_ADDRESS,
    MAXFI_VAULT_ADDRESS, MAXFI_VIEWHELPER_ADDRESS,
)

load_dotenv()

app = Flask(__name__, static_folder="static")
CORS(app)

logging.basicConfig(level=logging.INFO)

# ── Auth (HTML form + session cookie; Basic Auth still accepted) ───────────
# Password-only gate for Basic Auth (username ignored), matching the previous
# check. Browser visitors get an HTML /login page + 30-day signed cookie so
# Chrome/iOS Passwords can autofill; scripts keep using Authorization: Basic.
_PASSWORD = os.environ.get("PASSWORD", "")
_USERNAME = os.environ.get("USERNAME", "")  # optional; when set, form login checks it
_SESSION_COOKIE = "snuggle_session"
_SESSION_MAX_AGE = 30 * 24 * 60 * 60  # 30 days
_AUTH_PUBLIC_ENDPOINTS = {"login_get", "login_post"}


def _session_signing_key() -> bytes:
    """HMAC key for the session cookie. Prefer SESSION_SECRET; otherwise
    derive a stable key from PASSWORD so no new env var is required."""
    explicit = os.environ.get("SESSION_SECRET", "")
    if explicit:
        return hashlib.sha256(explicit.encode("utf-8")).digest()
    return hashlib.sha256(b"snuggle-tracker-session-v1\0" + _PASSWORD.encode("utf-8")).digest()


def _password_ok(password: str) -> bool:
    if not _PASSWORD:
        return True
    return hmac.compare_digest(password or "", _PASSWORD)


def _username_ok(username: str) -> bool:
    """When USERNAME env is unset, any username is accepted (same as the
    old Basic Auth path, which discarded the username). When set, form
    login must match — Basic Auth still only checks the password so
    existing scripts keep working unchanged."""
    if not _USERNAME:
        return True
    return hmac.compare_digest(username or "", _USERNAME)


def _check_basic_auth() -> bool:
    auth = request.headers.get("Authorization", "")
    if not auth.startswith("Basic "):
        return False
    try:
        decoded = base64.b64decode(auth[6:]).decode("utf-8")
        _, pw = decoded.split(":", 1)
        return _password_ok(pw)
    except Exception:
        return False


def _sign_session(expiry: int) -> str:
    payload = str(int(expiry))
    sig = hmac.new(_session_signing_key(), payload.encode("utf-8"), hashlib.sha256).hexdigest()
    return f"{payload}.{sig}"


def _session_valid(token: str) -> bool:
    if not token or "." not in token:
        return False
    payload, sig = token.rsplit(".", 1)
    expected = hmac.new(
        _session_signing_key(), payload.encode("utf-8"), hashlib.sha256
    ).hexdigest()
    if not hmac.compare_digest(sig, expected):
        return False
    try:
        expiry = int(payload)
    except ValueError:
        return False
    return expiry >= int(time.time())


def _request_is_authenticated() -> bool:
    if _check_basic_auth():
        return True
    return _session_valid(request.cookies.get(_SESSION_COOKIE, ""))


def _wants_html_challenge() -> bool:
    """Browser page loads → redirect to /login. API/JSON clients → 401 JSON.
    Never send WWW-Authenticate: Basic (avoids the native browser popup)."""
    if request.path.startswith("/api/"):
        return False
    accept = (request.headers.get("Accept") or "").lower()
    if "text/html" in accept:
        return True
    if "application/json" in accept:
        return False
    # Default for non-API routes (e.g. `/` with */*): treat as a page load.
    return True


def _safe_next_path(raw: str | None) -> str:
    """Only allow same-origin relative paths (no open redirects)."""
    if not raw or not isinstance(raw, str):
        return "/"
    candidate = raw.strip()
    if not candidate.startswith("/") or candidate.startswith("//"):
        return "/"
    if "://" in candidate or "\\" in candidate or "\n" in candidate or "\r" in candidate:
        return "/"
    return candidate


def _cookie_secure() -> bool:
    if request.is_secure:
        return True
    proto = (request.headers.get("X-Forwarded-Proto") or "").split(",")[0].strip().lower()
    return proto == "https"


def _unauthorized_response():
    if _wants_html_challenge():
        # Flask's full_path always ends with `?` even with no query string.
        raw_next = request.full_path
        if raw_next.endswith("?"):
            raw_next = raw_next[:-1]
        next_path = _safe_next_path(raw_next or request.path)
        return redirect("/login?" + urlencode({"next": next_path}))
    return jsonify({"error": "Unauthorized"}), 401


@app.before_request
def require_auth():
    if not _PASSWORD:
        return
    if request.endpoint in _AUTH_PUBLIC_ENDPOINTS:
        return
    if _request_is_authenticated():
        return
    return _unauthorized_response()


_LOGIN_PAGE = """<!DOCTYPE html>
<html lang="en">
<head>
<meta charset="UTF-8">
<meta name="viewport" content="width=device-width, initial-scale=1.0">
<title>Sign in · Snuggle Tracker</title>
<link rel="icon" href="data:image/svg+xml,<svg xmlns='http://www.w3.org/2000/svg' viewBox='0 0 32 32'><rect width='32' height='32' rx='6' fill='%230f1318'/><text y='24' x='4' font-size='22' fill='%234a9eff'>&#9670;</text></svg>">
<style>
  :root {{
    --bg: #090c10; --surface: #0f1318; --border: #1d2330; --border2: #252d3a;
    --text: #c8d0de; --muted: #7a8899; --green: #2dcd7a;
    --red: #f4545c; --red-dim: rgba(244,84,92,0.12); --blue: #4a9eff;
    --mono: 'IBM Plex Mono', 'SF Mono', Consolas, monospace;
  }}
  * {{ box-sizing: border-box; }}
  body {{
    margin: 0; min-height: 100vh; display: flex; align-items: center; justify-content: center;
    background: radial-gradient(ellipse 80% 60% at 50% -10%, #101820 0%, var(--bg) 55%);
    color: var(--text); font-family: var(--mono); padding: 24px;
  }}
  .login {{
    width: 100%; max-width: 420px; background: var(--surface);
    border: 1px solid var(--border); border-radius: 12px; padding: 36px 32px 32px;
  }}
  .brand {{ font-size: 22px; font-weight: 600; margin-bottom: 6px; }}
  .brand span {{ color: var(--blue); }}
  .sub {{ color: var(--muted); font-size: 14px; margin-bottom: 28px; line-height: 1.45; }}
  label {{ display: block; font-size: 13px; color: var(--muted); text-transform: uppercase;
    letter-spacing: 0.06em; margin-bottom: 8px; }}
  input {{
    width: 100%; background: var(--bg); border: 1px solid var(--border2); color: var(--text);
    font-family: var(--mono); font-size: 18px; padding: 14px 16px; border-radius: 8px;
    margin-bottom: 20px;
  }}
  input:focus {{ outline: none; border-color: var(--blue); }}
  button {{
    width: 100%; background: var(--blue); color: #fff; border: none; font-family: var(--mono);
    font-size: 16px; font-weight: 600; padding: 14px 16px; border-radius: 8px; cursor: pointer;
  }}
  button:hover {{ filter: brightness(1.08); }}
  .error {{
    background: var(--red-dim); border: 1px solid rgba(244,84,92,0.35); color: var(--red);
    border-radius: 8px; padding: 12px 14px; font-size: 14px; margin-bottom: 20px;
  }}
</style>
</head>
<body>
  <div class="login">
    <div class="brand"><span>◈</span> Snuggle Tracker</div>
    <div class="sub">Sign in to continue. Saved passwords autofill on this page.</div>
    {error_html}
    <form method="POST" action="/login" autocomplete="on">
      <input type="hidden" name="next" value="{next_path}">
      <label for="username">Username</label>
      <input id="username" name="username" type="text" autocomplete="username"
             autocapitalize="off" autocorrect="off" spellcheck="false" required autofocus>
      <label for="password">Password</label>
      <input id="password" name="password" type="password" autocomplete="current-password" required>
      <button type="submit">Sign in</button>
    </form>
  </div>
</body>
</html>
"""


def _render_login_page(next_path: str = "/", error: str | None = None) -> Response:
    error_html = f'<div class="error" role="alert">{error}</div>' if error else ""
    # Escape for HTML attribute / body — next_path is already validated.
    safe_next = (
        next_path.replace("&", "&amp;")
        .replace('"', "&quot;")
        .replace("<", "&lt;")
        .replace(">", "&gt;")
    )
    html = _LOGIN_PAGE.format(error_html=error_html, next_path=safe_next)
    return Response(html, 200, {"Content-Type": "text/html; charset=utf-8"})


@app.route("/login", methods=["GET"])
def login_get():
    next_path = _safe_next_path(request.args.get("next"))
    if _PASSWORD and _request_is_authenticated():
        return redirect(next_path)
    return _render_login_page(next_path=next_path)


@app.route("/login", methods=["POST"])
def login_post():
    next_path = _safe_next_path(request.form.get("next") or request.args.get("next"))
    if not _PASSWORD:
        return redirect(next_path)

    username = request.form.get("username", "")
    password = request.form.get("password", "")
    if not (_username_ok(username) and _password_ok(password)):
        return _render_login_page(next_path=next_path, error="Invalid username or password.")

    expiry = int(time.time()) + _SESSION_MAX_AGE
    resp = make_response(redirect(next_path))
    resp.set_cookie(
        _SESSION_COOKIE,
        _sign_session(expiry),
        max_age=_SESSION_MAX_AGE,
        expires=expiry,
        httponly=True,
        samesite="Lax",
        secure=_cookie_secure(),
        path="/",
    )
    return resp

# ── RPC setup ─────────────────────────────────────────────────────────────
ALCHEMY_BASE = os.environ.get("ALCHEMY_BASE", "")
DEFAULT_WALLET = os.environ.get("DEFAULT_WALLET", "").strip()
# Falls back to DEFAULT_WALLET if you use the same wallet for both protocols.
DEFAULT_WALLET_MAXFI = os.environ.get("DEFAULT_WALLET_MAXFI", "").strip() or DEFAULT_WALLET

_w3 = None

def get_w3():
    global _w3
    if _w3 is None and ALCHEMY_BASE:
        _w3 = Web3(Web3.HTTPProvider(ALCHEMY_BASE))
    return _w3

# ── Simple in-memory cache (mirrors lp-tracker's pattern) ───────────────────
_cache = {}
_stale_cache = {}
CACHE_TTL = 120

# ── Token price lookup (GeckoTerminal onchain API, by contract address) ────
# Fully free, keyless — no signup required. Confirmed against
# GeckoTerminal's public "Keyless Public API" docs.
_GECKOTERMINAL_TOKEN_PRICE_URL = "https://api.geckoterminal.com/api/v2/simple/networks/base/token_price/{}"


def get_token_prices_usd(addresses: list) -> dict:
    """
    Returns {lowercase_address: price_usd}. Missing/failed lookups are
    simply absent from the returned dict — caller treats those as
    "price unavailable" rather than erroring the whole request.

    Uses GeckoTerminal's free onchain API (no API key needed).
    """
    if not addresses:
        return {}
    unique = sorted(set(a.lower() for a in addresses))
    url = _GECKOTERMINAL_TOKEN_PRICE_URL.format(",".join(unique))
    try:
        resp = requests.get(url, timeout=8)
        resp.raise_for_status()
        data = resp.json()
        token_prices = data.get("data", {}).get("attributes", {}).get("token_prices", {})
        return {addr.lower(): float(price) for addr, price in token_prices.items()}
    except Exception as e:
        app.logger.warning("GeckoTerminal price fetch failed: %s", e)
        return {}


# ── Pool trading volume (GeckoTerminal OHLCV, by pool address) ─────────────
# Same free/keyless API family as token prices above. Pool-level, not
# wallet/position-specific — shared across anyone tracking the same
# pool — so cached separately with a longer TTL (daily-granularity data
# doesn't need to be fresher than that, and it keeps us well under
# GeckoTerminal's free-tier rate limit).
_GECKOTERMINAL_OHLCV_URL = "https://api.geckoterminal.com/api/v2/networks/base/pools/{}/ohlcv/day"
_POOL_VOLUME_CACHE = {}
_POOL_VOLUME_CACHE_TTL = 1800  # 30 minutes

_VOLUME_RANGE_DAYS = {"7d": 7, "30d": 30, "60d": 60, "90d": 90, "180d": 180}


def get_pool_volume_usd(pool_address: str, days: int) -> list:
    """Returns [{"ts": unix_seconds, "volume_usd": float}, ...] in
    chronological order (oldest first), one entry per day, for the
    given pool over the last `days` days. Raises on failure — unlike
    get_token_prices_usd, there's no sane "missing" fallback for a
    whole volume chart, so the caller surfaces the error instead of
    silently showing an empty chart."""
    cache_key = f"{pool_address.lower()}:{days}"
    cached = _POOL_VOLUME_CACHE.get(cache_key)
    if cached and time.time() - cached["fetched_at"] < _POOL_VOLUME_CACHE_TTL:
        return cached["candles"]

    url = _GECKOTERMINAL_OHLCV_URL.format(pool_address)
    resp = requests.get(url, params={"aggregate": 1, "limit": days, "currency": "usd"}, timeout=10)
    resp.raise_for_status()
    data = resp.json()
    ohlcv_list = data.get("data", {}).get("attributes", {}).get("ohlcv_list", [])
    # GeckoTerminal returns newest-first; charts want chronological.
    candles = sorted(
        ({"ts": row[0], "volume_usd": row[5]} for row in ohlcv_list),
        key=lambda c: c["ts"],
    )
    _POOL_VOLUME_CACHE[cache_key] = {"candles": candles, "fetched_at": time.time()}
    return candles


def enrich_with_usd_and_apr(positions: list) -> list:
    """Adds range_width_pct, USD values, and a lifetime-average APR
    estimate to each position. Fields are None where price data or
    holdings weren't available — never fabricated."""
    all_addresses = []
    for p in positions:
        all_addresses.append(p["token0"]["address"])
        all_addresses.append(p["token1"]["address"])
        if p.get("reward_token_address"):
            all_addresses.append(p["reward_token_address"])
    prices = get_token_prices_usd(all_addresses)

    now = time.time()
    for p in positions:
        p["range_width_pct"] = p["range_width_bps"] / 100.0

        price0 = prices.get(p["token0"]["address"].lower())
        price1 = prices.get(p["token1"]["address"].lower())
        p["price0_usd"], p["price1_usd"] = price0, price1
        p["reward_price_usd"] = prices.get(p["reward_token_address"].lower()) if p.get("reward_token_address") else None

        position_value_usd = None
        if p["amount0"] is not None and p["amount1"] is not None and price0 is not None and price1 is not None:
            position_value_usd = p["amount0"] * price0 + p["amount1"] * price1
        p["position_value_usd"] = position_value_usd

        cumulative_fees_usd = None
        if price0 is not None and price1 is not None:
            cumulative_fees_usd = p["cumulative_fees0"] * price0 + p["cumulative_fees1"] * price1
        p["cumulative_fees_usd"] = cumulative_fees_usd

        pending_reward_usd = None
        if p.get("pending_reward") is not None and p.get("reward_token_address"):
            reward_price = prices.get(p["reward_token_address"].lower())
            if reward_price is not None:
                pending_reward_usd = p["pending_reward"] * reward_price
        p["pending_reward_usd"] = pending_reward_usd

        # Lifetime-average APR: (fees earned / current value) annualized
        # over days since deposit. This is a lifetime average, NOT the
        # same methodology as Snuggle's own "Earnings Rate" (which
        # appears to be a recent-window rate, not lifetime) — labelled
        # accordingly in the UI to avoid implying it matches exactly.
        lifetime_apr_pct = None
        days_held = (now - p["deposit_timestamp"]) / 86400.0
        if (cumulative_fees_usd is not None and position_value_usd
                and position_value_usd > 0 and days_held > 0.5):
            lifetime_apr_pct = (cumulative_fees_usd / position_value_usd) * (365.0 / days_held) * 100.0
        p["lifetime_apr_pct"] = lifetime_apr_pct
        p["days_held"] = days_held

        # Distance from current price to each range edge, as a % of
        # current price — matches lptracker.info's "X% away" convention
        # (verified against its own displayed numbers).
        pct_from_lower = None
        pct_from_upper = None
        cp, pl, pu = p.get("current_price"), p.get("price_lower"), p.get("price_upper")
        if cp and pl is not None and pu is not None and cp > 0:
            pct_from_lower = (cp - pl) / cp * 100.0
            pct_from_upper = (pu - cp) / cp * 100.0
        p["pct_from_lower"] = pct_from_lower
        p["pct_from_upper"] = pct_from_upper

        # Out-of-range duration, in seconds. 0 means currently in range.
        p["out_of_range_seconds"] = (now - p["out_of_range_since"]) if p["out_of_range_since"] > 0 else 0

    return positions


def attach_pnl(positions: list, protocol_name: str) -> list:
    """Attaches pnl_usd/pnl_pct to each position, relative to the
    baseline recorded in known_<protocol>.json by the background
    snapshot loop. Read-only — this file's writer is capture_snapshot()
    exclusively, to avoid two code paths racing on the same file.
    Positions with no recorded baseline (brand new, or fetched under a
    non-default wallet the snapshot loop doesn't track) get None —
    never a fabricated number."""
    known = _read_json_locked(_known_positions_file_path(protocol_name), {})
    for p in positions:
        entry = known.get(str(p["token_id"]))
        baseline = entry.get("baseline_value_usd") if entry else None
        pnl_usd = None
        pnl_pct = None
        if (baseline is not None and baseline > 0
                and p["position_value_usd"] is not None):
            pnl_usd = p["position_value_usd"] - baseline
            pnl_pct = pnl_usd / baseline * 100.0
        p["baseline_value_usd"] = baseline
        p["pnl_usd"] = pnl_usd
        p["pnl_pct"] = pnl_pct
    return positions


def _hold_baseline_file_path(protocol: str) -> str:
    return os.path.join(HISTORY_DIR, f"hold_baseline_{protocol}.json")


def attach_vs_hold(positions: list, protocol_name: str) -> list:
    """LP vs simply holding the starting tokens, over the same window as
    P&L (baseline_ts -> now), everything valued at TODAY's prices so
    price moves cancel out and only LP performance remains.

      hold  = tokens at baseline (liquidity + uncollected) x prices now
      lp    = tokens now (liquidity + uncollected) x prices now
              + fees collected in window if NOT auto-compounding
                (compounded fees are already inside the liquidity)
              + reward tokens earned in window (staked positions)
      vs_hold = lp - hold

    Baseline holdings come from archive reads (compute_hold_baselines),
    cached per position. None until computed — never estimated."""
    baselines = _read_json_locked(_hold_baseline_file_path(protocol_name), {})
    for p in positions:
        p["hold_value_usd"] = p["lp_value_usd"] = p["vs_hold_usd"] = p["vs_hold_pct"] = None
        p["vs_hold_flag"] = None
        b = baselines.get(str(p["token_id"]))
        pr0, pr1 = p.get("price0_usd"), p.get("price1_usd")
        if not b or b.get("error") or pr0 is None or pr1 is None or p["amount0"] is None:
            continue
        d0, d1 = p["token0"]["decimals"], p["token1"]["decimals"]
        hold = (b["amount0_raw"] / 10 ** d0) * pr0 + (b["amount1_raw"] / 10 ** d1) * pr1
        now0 = p["amount0"] + (p.get("uncollected_fees0") or 0.0)
        now1 = p["amount1"] + (p.get("uncollected_fees1") or 0.0)
        if not p.get("auto_compound"):
            now0 += max(p["cum_fees0_raw"] - b["cum_fees0_raw"], 0) / 10 ** d0
            now1 += max(p["cum_fees1_raw"] - b["cum_fees1_raw"], 0) / 10 ** d1
        lp = now0 * pr0 + now1 * pr1
        rp = p.get("reward_price_usd")
        if p.get("is_staked") and rp is not None:
            earned_raw = (int(p["cumulative_rewards_raw"]) - b["cum_rewards_raw"]) - b["pending_reward_raw"]
            reward_now = p.get("pending_reward") or 0.0
            lp += (earned_raw / 1e18 + reward_now) * rp
        p["hold_value_usd"] = hold
        p["lp_value_usd"] = lp
        p["vs_hold_usd"] = lp - hold
        p["vs_hold_pct"] = (lp - hold) / hold * 100.0 if hold > 0 else None
        # A top-up mid-window would show up as a big "gain" vs hold
        if hold > 0 and lp / hold > 1.25:
            p["vs_hold_flag"] = "possible deposit during window"
    return positions


def compute_hold_baselines(protocol_name: str, vault_address: str, max_per_cycle: int = 3):
    """Fill in missing baseline holdings via archive reads at each
    position's P&L baseline time. One-time per position."""
    w3 = get_w3()
    if not w3:
        return
    known = _read_json_locked(_known_positions_file_path(protocol_name), {})
    path = _hold_baseline_file_path(protocol_name)
    baselines = _read_json_locked(path, {})
    done = 0
    for tid, entry in known.items():
        if tid in baselines or not entry.get("baseline_ts") or done >= max_per_cycle:
            continue
        try:
            block = block_for_timestamp(w3, entry["baseline_ts"])
            h = holdings_at_block(w3, vault_address, int(tid), block)
            h["baseline_ts"] = entry["baseline_ts"]
            baselines[tid] = h
            app.logger.info("vs-hold baseline %s #%s at block %s", protocol_name, tid, block)
        except Exception as e:
            app.logger.warning("vs-hold baseline failed %s #%s: %s", protocol_name, tid, e)
            if "429" in str(e):
                break  # rate limit: retry next cycle
            baselines[tid] = {"error": str(e)[:200], "baseline_ts": entry["baseline_ts"]}
        done += 1
    _write_json_locked(path, baselines)


def compute_portfolio_summary(positions: list) -> dict:
    """Aggregate totals across all positions. Value-weighted average
    APR (weighted by each position's USD value) rather than a naive
    average, so a small position's noisy APR doesn't skew the total."""
    total_value_usd = sum(p["position_value_usd"] for p in positions if p["position_value_usd"] is not None)
    total_fees_usd = sum(p["cumulative_fees_usd"] for p in positions if p["cumulative_fees_usd"] is not None)

    weighted_apr_sum = 0.0
    weight_total = 0.0
    for p in positions:
        if p["lifetime_apr_pct"] is not None and p["position_value_usd"]:
            weighted_apr_sum += p["lifetime_apr_pct"] * p["position_value_usd"]
            weight_total += p["position_value_usd"]
    blended_apr_pct = (weighted_apr_sum / weight_total) if weight_total > 0 else None

    # Total P&L: sum of pnl_usd across positions that have a baseline.
    # total_pnl_pct is baseline-weighted (total pnl / total baseline),
    # not an average of each position's %, so a large position doesn't
    # get diluted by a small one's noisy percentage.
    pnl_positions = [p for p in positions if p.get("pnl_usd") is not None]
    total_pnl_usd = sum(p["pnl_usd"] for p in pnl_positions) if pnl_positions else None
    total_baseline_usd = sum(p["baseline_value_usd"] for p in pnl_positions) if pnl_positions else 0
    total_pnl_pct = (total_pnl_usd / total_baseline_usd * 100.0) if total_pnl_usd is not None and total_baseline_usd > 0 else None

    return {
        "total_value_usd": total_value_usd if total_value_usd > 0 else None,
        "total_fees_usd": total_fees_usd if total_fees_usd > 0 else None,
        "blended_apr_pct": blended_apr_pct,
        "position_count": len(positions),
        "out_of_range_count": sum(1 for p in positions if not p["in_range"]),
        "total_pnl_usd": total_pnl_usd,
        "total_pnl_pct": total_pnl_pct,
        **_vs_hold_totals(positions),
    }


def _vs_hold_totals(positions: list) -> dict:
    vh = [p for p in positions if p.get("vs_hold_usd") is not None]
    if not vh:
        return {"total_vs_hold_usd": None, "total_vs_hold_pct": None, "vs_hold_positions": 0}
    total = sum(p["vs_hold_usd"] for p in vh)
    hold = sum(p["hold_value_usd"] for p in vh)
    return {"total_vs_hold_usd": total, "total_vs_hold_pct": total / hold * 100.0 if hold > 0 else None,
            "vs_hold_positions": len(vh)}


@app.route("/")
def index():
    return app.send_static_file("index.html")


def _handle_positions_request(cache_prefix: str, vault_address: str, view_helper_address: str,
                               default_wallet: str):
    """Shared logic for both /api/snuggle/positions and /api/maxfi/positions —
    same caching, error-handling, and enrichment, just pointed at different
    contract addresses."""
    wallet = request.args.get("wallet", "").strip() or default_wallet
    if not wallet:
        return jsonify({"error": f"No wallet specified and no default wallet configured for {cache_prefix}"}), 400
    if not wallet.startswith("0x") or len(wallet) != 42:
        return jsonify({"error": "Invalid wallet address"}), 400

    cache_key = f"{cache_prefix}:{wallet.lower()}"
    bust = request.args.get("bust", "0") == "1"
    cached = _cache.get(cache_key)
    if not bust and cached and time.time() - cached["fetched_at"] < CACHE_TTL:
        return jsonify({"positions": cached["positions"], "portfolio": cached["portfolio"],
                        "cached": True, "fetched_at": cached["fetched_at"]})

    w3 = get_w3()
    if not w3:
        return jsonify({"error": "ALCHEMY_BASE RPC not configured"}), 500

    try:
        positions = fetch_snuggle_positions(wallet, w3, vault_address, view_helper_address)
        positions = enrich_with_usd_and_apr(positions)
        positions = attach_pnl(positions, cache_prefix)
        positions = attach_vs_hold(positions, cache_prefix)
    except Exception as e:
        app.logger.error("%s fetch failed for %s: %s", cache_prefix, wallet, e)
        stale = _stale_cache.get(cache_key)
        if stale:
            app.logger.warning("Serving stale %s data for %s", cache_prefix, wallet)
            return jsonify({"positions": stale["positions"], "portfolio": stale["portfolio"],
                            "cached": True, "stale": True, "fetched_at": stale["fetched_at"]})
        return jsonify({"error": str(e)}), 500

    portfolio = compute_portfolio_summary(positions)
    result = {"positions": positions, "portfolio": portfolio, "fetched_at": time.time()}
    _cache[cache_key] = result
    _stale_cache[cache_key] = result
    return jsonify({"positions": positions, "portfolio": portfolio, "cached": False,
                    "fetched_at": result["fetched_at"]})


@app.route("/api/snuggle/positions")
def api_snuggle_positions():
    """GET /api/snuggle/positions?wallet=0x... — Snuggle's own deployment."""
    return _handle_positions_request("snuggle", VAULT_ADDRESS, VIEWHELPER_ADDRESS, DEFAULT_WALLET)


@app.route("/api/maxfi/positions")
def api_maxfi_positions():
    """GET /api/maxfi/positions?wallet=0x... — MaxFi's separate deployment
    of the same contract architecture (confirmed: maxfi.tech is
    white-labeled Snuggle, "Powered by Snuggle" in their own footer)."""
    return _handle_positions_request("maxfi", MAXFI_VAULT_ADDRESS, MAXFI_VIEWHELPER_ADDRESS, DEFAULT_WALLET_MAXFI)


@app.route("/api/health")
def health():
    return jsonify({"ok": True, "rpc_configured": bool(ALCHEMY_BASE)})


# ── Out-of-range Pushover alerts ─────────────────────────────────────────
# Background thread polling every ALERT_CHECK_INTERVAL seconds. Alerts once
# per "stuck episode" (tracked by out_of_range_since timestamp) rather than
# repeatedly — a position that's been out of range for days won't spam you
# every poll, only once when it first crosses the threshold.
PUSHOVER_TOKEN = os.environ.get("PUSHOVER_TOKEN", "")
PUSHOVER_USER = os.environ.get("PUSHOVER_USER", "")
OUT_OF_RANGE_ALERT_HOURS = float(os.environ.get("OUT_OF_RANGE_ALERT_HOURS", "6"))
ALERT_CHECK_INTERVAL = 600  # 10 minutes

_alerted_episodes = {}  # {token_id: out_of_range_since value already alerted for}


def send_pushover(title: str, message: str):
    if not PUSHOVER_TOKEN or not PUSHOVER_USER:
        app.logger.warning("Pushover not configured — skipping alert: %s", title)
        return
    try:
        requests.post(
            "https://api.pushover.net/1/messages.json",
            data={"token": PUSHOVER_TOKEN, "user": PUSHOVER_USER, "title": title, "message": message},
            timeout=8,
        )
    except Exception as e:
        app.logger.warning("Pushover send failed: %s", e)


def check_out_of_range_alerts():
    """Runs in a background thread. Checks both Snuggle's and MaxFi's
    positions and fires a Pushover alert for any position freshly
    crossing the out-of-range threshold."""
    if not PUSHOVER_TOKEN or not PUSHOVER_USER:
        return  # nowhere to send — stay quiet, don't spam logs on every poll
    w3 = get_w3()
    if not w3:
        return

    threshold_seconds = OUT_OF_RANGE_ALERT_HOURS * 3600

    protocols = [
        ("Snuggle", DEFAULT_WALLET, VAULT_ADDRESS, VIEWHELPER_ADDRESS),
        ("MaxFi", DEFAULT_WALLET_MAXFI, MAXFI_VAULT_ADDRESS, MAXFI_VIEWHELPER_ADDRESS),
    ]

    for protocol_name, wallet, vault_address, view_helper_address in protocols:
        if not wallet:
            continue
        try:
            positions = fetch_snuggle_positions(wallet, w3, vault_address, view_helper_address)
        except Exception as e:
            app.logger.warning("Alert check (%s): fetch failed: %s", protocol_name, e)
            continue

        for p in positions:
            oor_since = p["out_of_range_since"]
            # Episode key includes protocol so Snuggle and MaxFi token IDs
            # (which can collide as plain integers) never clash.
            episode_key = (protocol_name, p["token_id"])
            if oor_since == 0:
                _alerted_episodes.pop(episode_key, None)  # back in range — reset for next episode
                continue
            duration = time.time() - oor_since
            if duration >= threshold_seconds and _alerted_episodes.get(episode_key) != oor_since:
                sym0, sym1 = p["token0"]["symbol"], p["token1"]["symbol"]
                hours = duration / 3600
                send_pushover(
                    f"{protocol_name} position stuck out of range",
                    f"{sym0}/{sym1} #{p['token_id']} has been out of range for {hours:.1f}h. "
                    f"Check if auto-rebalance/keeper is functioning.",
                )
                _alerted_episodes[episode_key] = oor_since


def _alert_polling_loop():
    while True:
        try:
            check_out_of_range_alerts()
        except Exception as e:
            app.logger.error("Alert polling loop error: %s", e)
        time.sleep(ALERT_CHECK_INTERVAL)


# Started at module level (not inside __main__) so it runs under gunicorn too.
_alert_thread = threading.Thread(target=_alert_polling_loop, daemon=True)
_alert_thread.start()


# ── Historical snapshots ─────────────────────────────────────────────────
# Stored on a Railway persistent volume (/data by default — survives
# redeploys and restarts, unlike the rest of this app's state). Only
# records going forward from whenever this is first deployed — there's
# no way to reconstruct past portfolio value from current on-chain state,
# so "7d"/"30d" views will be sparse until that much real time has passed.
HISTORY_DIR = os.environ.get("HISTORY_DIR", "/data")
SNAPSHOT_INTERVAL = 3600  # 1 hour


def _history_file_path(protocol: str) -> str:
    return os.path.join(HISTORY_DIR, f"history_{protocol}.json")


# flock() only reliably serializes across separate PROCESSES (e.g. multiple
# gunicorn workers) — verified it does NOT reliably serialize across
# threads within one process (a 20-thread test lost all but 1 write).
# This app's background threads live within a single process, so a real
# in-process Lock is required in addition to flock for cross-process safety.
_history_lock = threading.Lock()


def _read_json_locked(path: str, default):
    if not os.path.exists(path):
        return default
    try:
        with open(path, "r") as f:
            fcntl.flock(f, fcntl.LOCK_SH)
            try:
                return json.load(f)
            finally:
                fcntl.flock(f, fcntl.LOCK_UN)
    except Exception as e:
        app.logger.warning("Failed to read %s: %s", path, e)
        return default


def _write_json_locked_nolock(path: str, data):
    """Does the flock-protected file write WITHOUT acquiring the
    in-process _history_lock — for callers that already hold it as
    part of a larger read-modify-write critical section."""
    os.makedirs(os.path.dirname(path), exist_ok=True)
    try:
        if not os.path.exists(path):
            with open(path, "w") as f:
                json.dump(data if isinstance(data, list) else [], f)
        with open(path, "r+") as f:
            fcntl.flock(f, fcntl.LOCK_EX)
            try:
                f.seek(0)
                f.truncate()
                json.dump(data, f)
            finally:
                fcntl.flock(f, fcntl.LOCK_UN)
    except Exception as e:
        app.logger.error("Failed to write %s: %s", path, e)


def _write_json_locked(path: str, data):
    with _history_lock:  # single in-process lock covers all state files — writes are infrequent
        _write_json_locked_nolock(path, data)


def load_history(protocol: str) -> list:
    return _read_json_locked(_history_file_path(protocol), [])


def append_history_snapshot(protocol: str, snapshot: dict):
    path = _history_file_path(protocol)
    with _history_lock:  # held for the ENTIRE read-modify-write — do not release in between
        history = _read_json_locked(path, [])
        history.append(snapshot)
        _write_json_locked_nolock(path, history)


def _known_positions_file_path(protocol: str) -> str:
    return os.path.join(HISTORY_DIR, f"known_{protocol}.json")


def _closed_positions_file_path(protocol: str) -> str:
    return os.path.join(HISTORY_DIR, f"closed_{protocol}.json")


TRANSFER_TOPIC = "0x" + Web3.keccak(text="Transfer(address,address,uint256)").hex().lstrip("0x")
CASHOUT_POLL_INTERVAL = 600  # seconds — one indexed query per protocol per cycle
# Previously scanned eth_getLogs in 10-block chunks (free-tier cap), which cost
# ~4,300 calls per token per day on Base and exhausted the Alchemy CU quota.
# alchemy_getAssetTransfers covers any block range in one (paged) call.

ERC20_MINI_ABI = [{
    "inputs": [], "name": "decimals",
    "outputs": [{"internalType": "uint8", "name": "", "type": "uint8"}],
    "stateMutability": "view", "type": "function",
}, {
    "inputs": [], "name": "symbol",
    "outputs": [{"internalType": "string", "name": "", "type": "string"}],
    "stateMutability": "view", "type": "function",
}]
_token_meta_cache = {}


def _token_meta_cached(w3, addr: str) -> tuple:
    key = addr.lower()
    if key not in _token_meta_cache:
        c = w3.eth.contract(address=Web3.to_checksum_address(addr), abi=ERC20_MINI_ABI)
        _token_meta_cache[key] = (c.functions.symbol().call(), c.functions.decimals().call())
    return _token_meta_cache[key]


def _cashout_state_file_path() -> str:
    return os.path.join(HISTORY_DIR, "cashout_state.json")


def _cashout_log_file_path() -> str:
    return os.path.join(HISTORY_DIR, "cashout_log.json")


def _get_asset_transfers(rpc_url: str, from_block: int, to_block: int, from_addr: str, to_addr: str, contracts: list) -> list:
    """All ERC-20 transfers from_addr -> to_addr for the given token
    contracts in [from_block, to_block], via Alchemy's indexed
    alchemy_getAssetTransfers (no block-range cap, paged at 1000)."""
    transfers = []
    page_key = None
    while True:
        params = {
            "fromBlock": hex(from_block), "toBlock": hex(to_block),
            "fromAddress": from_addr, "toAddress": to_addr,
            "contractAddresses": contracts,
            "category": ["erc20"],
            "excludeZeroValue": True,
            "maxCount": hex(1000),
        }
        if page_key:
            params["pageKey"] = page_key
        payload = {"jsonrpc": "2.0", "id": 1, "method": "alchemy_getAssetTransfers", "params": [params]}
        resp = requests.post(rpc_url, json=payload, timeout=20)
        data = resp.json()
        if "error" in data:
            raise RuntimeError(f"RPC error: {data['error']}")
        transfers.extend(data["result"]["transfers"])
        page_key = data["result"].get("pageKey")
        if not page_key:
            return transfers


def check_cashout_transfers():
    """Detects auto-compound 'cash out' transfers landing directly in
    the tracked wallets — Transfer events FROM a known vault TO the
    position owner, for tokens involved in that owner's current
    positions. Confirmed on-chain earlier that these land as direct
    transfers in the same rebalance transaction, not a separate claim.

    Uses one alchemy_getAssetTransfers query per protocol per cycle
    covering the whole block range since the last check. Starts
    tracking from whenever this first runs, not retroactively. The
    checkpoint only advances when every protocol's query succeeded,
    so a failed cycle is retried instead of silently skipped."""
    w3 = get_w3()
    if w3 is None:
        return
    rpc_url = ALCHEMY_BASE
    current_block = w3.eth.block_number

    state = _read_json_locked(_cashout_state_file_path(), {})
    last_checked = state.get("last_checked_block")
    if last_checked is None:
        # First run ever — start from now, don't attempt to backfill.
        _write_json_locked(_cashout_state_file_path(), {"last_checked_block": current_block})
        return
    if current_block <= last_checked:
        return

    cases = [
        ("snuggle", DEFAULT_WALLET, VAULT_ADDRESS, VIEWHELPER_ADDRESS),
        ("maxfi", DEFAULT_WALLET_MAXFI, MAXFI_VAULT_ADDRESS, MAXFI_VIEWHELPER_ADDRESS),
    ]
    new_entries = []
    all_ok = True
    for protocol, wallet, vault_addr, view_helper_addr in cases:
        if not wallet:
            continue
        try:
            positions = fetch_snuggle_positions(wallet, w3, vault_addr, view_helper_addr)
        except Exception as e:
            app.logger.warning("Cashout check: position fetch failed for %s: %s", protocol, e)
            all_ok = False
            continue

        token_addrs = set()
        for p in positions:
            token_addrs.add(p["token0"]["address"])
            token_addrs.add(p["token1"]["address"])

        if not token_addrs:
            continue
        try:
            transfers = _get_asset_transfers(
                rpc_url, last_checked + 1, current_block, vault_addr, wallet, sorted(token_addrs))
        except Exception as e:
            app.logger.warning("Cashout check: transfer query failed for %s [%d,%d]: %s",
                               protocol, last_checked + 1, current_block, e)
            all_ok = False
            continue
        for t in transfers:
            raw = t.get("rawContract") or {}
            token_addr = raw.get("address")
            if not token_addr or raw.get("value") is None:
                continue
            match = next((a for a in token_addrs if a.lower() == token_addr.lower()), token_addr)
            sym, dec = _token_meta_cached(w3, match)
            new_entries.append({
                "protocol": protocol,
                "token_symbol": sym,
                "token_address": match,
                "amount": int(raw["value"], 16) / (10 ** dec),
                "tx_hash": t["hash"],
                "block_number": int(t["blockNum"], 16),
                "detected_at": time.time(),
            })

    if new_entries:
        # Value in USD using current prices — a reasonable snapshot
        # approximation since detection happens close to real-time.
        addrs = list({e["token_address"] for e in new_entries})
        prices = get_token_prices_usd(addrs)
        for e in new_entries:
            price = prices.get(e["token_address"].lower())
            e["amount_usd"] = e["amount"] * price if price is not None else None

        with _history_lock:
            log = _read_json_locked(_cashout_log_file_path(), [])
            seen = {(e.get("tx_hash"), (e.get("token_address") or "").lower(), e.get("amount")) for e in log}
            log.extend(e for e in new_entries
                       if (e["tx_hash"], e["token_address"].lower(), e["amount"]) not in seen)
            _write_json_locked_nolock(_cashout_log_file_path(), log)

    if all_ok:
        _write_json_locked(_cashout_state_file_path(), {"last_checked_block": current_block})


def _cashout_loop():
    while True:
        try:
            check_cashout_transfers()
        except Exception as e:
            app.logger.error("Cashout loop error: %s", e)
        time.sleep(CASHOUT_POLL_INTERVAL)


_cashout_thread = threading.Thread(target=_cashout_loop, daemon=True)
_cashout_thread.start()


@app.route("/api/cashout-log")
def api_cashout_log():
    log = _read_json_locked(_cashout_log_file_path(), [])
    total_usd = sum(e["amount_usd"] for e in log if e.get("amount_usd") is not None)
    by_token = {}
    for e in log:
        key = e["token_symbol"]
        by_token.setdefault(key, 0.0)
        by_token[key] += e["amount"]
    return jsonify({
        "entries": log,
        "entry_count": len(log),
        "total_usd": total_usd if log else None,
        "totals_by_token": by_token,
    })


def capture_snapshot(protocol_name: str, wallet: str, vault_address: str, view_helper_address: str):
    if not wallet:
        return
    w3 = get_w3()
    if not w3:
        return
    try:
        positions = fetch_snuggle_positions(wallet, w3, vault_address, view_helper_address)
        positions = enrich_with_usd_and_apr(positions)
        portfolio = compute_portfolio_summary(positions)
    except Exception as e:
        # Deliberately return before touching known/closed state below —
        # a failed fetch must never be mistaken for "wallet has zero
        # positions now", which would falsely mark everything closed.
        app.logger.warning("Snapshot capture (%s) failed: %s", protocol_name, e)
        return

    now = time.time()
    snapshot = {
        "ts": now,
        "total_value_usd": portfolio["total_value_usd"],
        "total_fees_usd": portfolio["total_fees_usd"],
        "blended_apr_pct": portfolio["blended_apr_pct"],
        "position_count": portfolio["position_count"],
        "out_of_range_count": portfolio["out_of_range_count"],
    }
    append_history_snapshot(protocol_name, snapshot)

    # Per-position history — one file per (protocol, token_id), same
    # pattern as the portfolio-level file, so the same load/filter/lock
    # logic works for both without new code paths.
    for p in positions:
        pos_snapshot = {
            "ts": now,
            "token_id": p["token_id"],
            "pool": f"{p['token0']['symbol']}/{p['token1']['symbol']}",
            "value_usd": p["position_value_usd"],
            "fees_usd": p["cumulative_fees_usd"],
            "apr_pct": p["lifetime_apr_pct"],
            "in_range": p["in_range"],
        }
        append_history_snapshot(f"{protocol_name}_pos_{p['token_id']}", pos_snapshot)

    # ── Discover new / remove closed positions ──────────────────────────
    # "Known" = the set of token_ids seen live as of the last successful
    # check. New positions need no special handling — they just start
    # accumulating per-position history above, automatically. Closed
    # ones (previously known, now absent) get a final marker appended to
    # their history and move into the closed-positions record.
    known_path = _known_positions_file_path(protocol_name)
    closed_path = _closed_positions_file_path(protocol_name)

    with _history_lock:
        known = _read_json_locked(known_path, {})  # {str(token_id): {"pool": ..., "last_seen": ts}}
        current_ids = {str(p["token_id"]) for p in positions}
        current_by_id = {str(p["token_id"]): p for p in positions}

        closed_now = [tid for tid in known if tid not in current_ids]

        if closed_now:
            closed_list = _read_json_locked(closed_path, [])
            for tid in closed_now:
                last_known = known[tid]
                closed_list.append({
                    "token_id": int(tid),
                    "pool": last_known.get("pool"),
                    "closed_at": now,
                    "last_value_usd": last_known.get("last_value_usd"),
                })
                # Final marker in the position's own history file, so its
                # chart visibly shows where it ends rather than just
                # stopping with no explanation.
                _append_to_list_at_path(
                    _history_file_path(f"{protocol_name}_pos_{tid}"),
                    {"ts": now, "token_id": int(tid), "closed": True},
                )
                _alerted_episodes.pop((_PROTOCOL_DISPLAY_NAME.get(protocol_name, protocol_name), int(tid)), None)
            _write_json_locked_nolock(closed_path, closed_list)

        # Rebuild the known set from current positions (drops closed ones,
        # adds new ones, refreshes last_value_usd/last_seen for the rest).
        #
        # baseline_value_usd/baseline_ts: a "P&L since we started tracking"
        # marker, NOT true lifetime cost basis (we have no historical
        # deposit-time price data). Set once per token_id and carried
        # forward untouched after that. Self-healing: any tid missing a
        # baseline — a brand-new discovery, OR one of the positions that
        # was already open before this feature existed — just gets
        # baselined at its current value on whichever cycle first sees
        # it with a valid position_value_usd. No migration step needed.
        new_known = {}
        for tid in current_ids:
            p = current_by_id[tid]
            prior = known.get(tid, {})
            baseline_value_usd = prior.get("baseline_value_usd")
            baseline_ts = prior.get("baseline_ts")
            if baseline_value_usd is None and p["position_value_usd"] is not None:
                baseline_value_usd = p["position_value_usd"]
                baseline_ts = now
            new_known[tid] = {
                "pool": f"{p['token0']['symbol']}/{p['token1']['symbol']}",
                "pool_address": p["pool_address"],
                "last_value_usd": p["position_value_usd"],
                "last_seen": now,
                "baseline_value_usd": baseline_value_usd,
                "baseline_ts": baseline_ts,
            }
        _write_json_locked_nolock(known_path, new_known)

    try:
        compute_hold_baselines(protocol_name, vault_address)
    except Exception as e:
        app.logger.warning("vs-hold baseline pass failed (%s): %s", protocol_name, e)


def _append_to_list_at_path(path: str, item: dict):
    """Like append_history_snapshot but takes a raw path — used for the
    closed-position marker, which writes into an existing per-position
    history file identified by the SAME naming scheme. Caller must
    already hold _history_lock."""
    history = _read_json_locked(path, [])
    history.append(item)
    _write_json_locked_nolock(path, history)


def _snapshot_loop():
    while True:
        try:
            capture_snapshot("snuggle", DEFAULT_WALLET, VAULT_ADDRESS, VIEWHELPER_ADDRESS)
            capture_snapshot("maxfi", DEFAULT_WALLET_MAXFI, MAXFI_VAULT_ADDRESS, MAXFI_VIEWHELPER_ADDRESS)
        except Exception as e:
            app.logger.error("Snapshot loop error: %s", e)
        time.sleep(SNAPSHOT_INTERVAL)


_snapshot_thread = threading.Thread(target=_snapshot_loop, daemon=True)
_snapshot_thread.start()


_RANGE_TO_SECONDS = {"7d": 7 * 86400, "30d": 30 * 86400, "90d": 90 * 86400, "all": None}

# Must match exactly the protocol_name strings used as the first element
# of the tuples in check_out_of_range_alerts()'s `protocols` list —
# "maxfi".capitalize() gives "Maxfi", not "MaxFi", so this can't be
# derived automatically without risking a silent mismatch.
_PROTOCOL_DISPLAY_NAME = {"snuggle": "Snuggle", "maxfi": "MaxFi"}


@app.route("/api/<protocol>/history")
def api_history(protocol):
    if protocol not in ("snuggle", "maxfi"):
        return jsonify({"error": "Unknown protocol"}), 404

    range_key = request.args.get("range", "30d")
    if range_key not in _RANGE_TO_SECONDS:
        return jsonify({"error": "range must be one of: 7d, 30d, 90d, all"}), 400

    history = load_history(protocol)
    window_seconds = _RANGE_TO_SECONDS[range_key]
    if window_seconds is not None:
        cutoff = time.time() - window_seconds
        history = [s for s in history if s["ts"] >= cutoff]

    return jsonify({"snapshots": history, "range": range_key})


@app.route("/api/<protocol>/history/<int:token_id>")
def api_position_history(protocol, token_id):
    if protocol not in ("snuggle", "maxfi"):
        return jsonify({"error": "Unknown protocol"}), 404

    range_key = request.args.get("range", "30d")
    if range_key not in _RANGE_TO_SECONDS:
        return jsonify({"error": "range must be one of: 7d, 30d, 90d, all"}), 400

    history = load_history(f"{protocol}_pos_{token_id}")
    window_seconds = _RANGE_TO_SECONDS[range_key]
    if window_seconds is not None:
        cutoff = time.time() - window_seconds
        history = [s for s in history if s["ts"] >= cutoff]

    return jsonify({"snapshots": history, "range": range_key, "token_id": token_id})


@app.route("/api/<protocol>/closed")
def api_closed_positions(protocol):
    if protocol not in ("snuggle", "maxfi"):
        return jsonify({"error": "Unknown protocol"}), 404
    closed = _read_json_locked(_closed_positions_file_path(protocol), [])
    closed_sorted = sorted(closed, key=lambda c: c["closed_at"], reverse=True)
    return jsonify({"closed": closed_sorted})


@app.route("/api/<protocol>/pool-volume/<int:token_id>")
def api_pool_volume(protocol, token_id):
    """Pool trading volume (USD), daily bars — external market data via
    GeckoTerminal, not our own tracked history. Looks up the position's
    pool_address from known_<protocol>.json (populated by the
    background snapshot loop) rather than an RPC call, so this stays
    fast even for a position the live wallet fetch hasn't touched."""
    if protocol not in ("snuggle", "maxfi"):
        return jsonify({"error": "Unknown protocol"}), 404

    range_key = request.args.get("range", "30d")
    if range_key not in _VOLUME_RANGE_DAYS:
        return jsonify({"error": "range must be one of: 7d, 30d, 60d, 90d, 180d"}), 400

    known = _read_json_locked(_known_positions_file_path(protocol), {})
    entry = known.get(str(token_id))
    pool_address = entry.get("pool_address") if entry else None
    if not pool_address:
        return jsonify({"error": "Pool address not yet known for this position — "
                                  "check back after the next snapshot cycle."}), 404

    try:
        candles = get_pool_volume_usd(pool_address, _VOLUME_RANGE_DAYS[range_key])
    except Exception as e:
        app.logger.warning("Pool volume fetch failed for %s: %s", pool_address, e)
        return jsonify({"error": "Volume data unavailable right now"}), 502

    return jsonify({"candles": candles, "range": range_key, "token_id": token_id})


if __name__ == "__main__":
    app.run(host="0.0.0.0", port=int(os.environ.get("PORT", 8080)), debug=True)
