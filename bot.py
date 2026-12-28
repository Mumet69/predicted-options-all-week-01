"""Theta Harbor Options - live bot for predicted-options-all-week-01.

Strategy in one paragraph: MPPM(gamma=10) punishes variance hard, and long
options bleed theta, so this bot only ever *buys* near-the-money options
(defined risk = premium paid, no naked short, no liquidation path) with
expiries comfortably past the race deadline, sized by premium rather than
notional. Total premium at risk is capped near 18% of equity, each leg near
2.5%, spread across two Deribit crypto underlyings (24/7) and five liquid US
names (regular session only, which also puts the window on the NYSE grid).
Direction comes from a short daily-trend score per underlying: long calls in
an uptrend, long puts in a downtrend, nothing when the trend is flat.
Entries are staggered (at most two US legs per session, crypto legs paced
hours apart) so one bad open cannot fill the whole book at one price.
Exits are mechanical: take profit at +60% of premium, stop at -45%, leave on
a strong trend flip, and flatten everything before the deadline so no leg
is left to expiry mechanics. Every race order is tagged mf1.<commit8>.<n>
with a persistent counter; without COMMIT8 the bot only observes.

Prices: predicted.gg serves no quotes. Deribit legs use Deribit's public
ticker (bid/ask/mark/IV) and index; US underlyings use Yahoo's public chart
closes for trend/spot and a Black-Scholes estimate (fixed per-name IV) only
to size contracts - the venue fills at its own ask. A Deribit leg is skipped
when its quoted spread exceeds 6% of mid (the venue refuses above 10% and
surcharges above 5%).

Env: CT_API_KEY (required), RACE_COMMIT8 or COMMIT8 (required to order),
PREDICTED_API_URL/CT_API_URL, BOT_STATE (default bot-state.json),
BOT_ONCE=1 for a single cycle, BOT_INTERVAL_SEC (default 900).
Stdlib only.
"""
from __future__ import annotations

import http.client
import json
import math
import os
import re
import time
import urllib.error
import urllib.request
from datetime import date, datetime, time as dtime, timedelta, timezone
from zoneinfo import ZoneInfo

API = (os.environ.get("PREDICTED_API_URL") or os.environ.get("CT_API_URL")
       or "https://api.predicted.gg").rstrip("/")
KEY = os.environ.get("CT_API_KEY", "").strip()
COMMIT8 = (os.environ.get("RACE_COMMIT8") or os.environ.get("COMMIT8") or "").strip().lower()
STATE_PATH = os.environ.get("BOT_STATE", "bot-state.json")
UA = "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 Chrome/131.0 Safari/537.36"
DEADLINE = datetime(2027, 1, 4, 21, 30, tzinfo=timezone.utc)
FLATTEN_US = datetime(2027, 1, 4, 20, 35, tzinfo=timezone.utc)   # before 21:00 UTC close
FLATTEN_ALL = datetime(2027, 1, 4, 21, 5, tzinfo=timezone.utc)
NY = ZoneInfo("America/New_York")
NYSE_HOLIDAYS = {date(2026, 12, 25), date(2027, 1, 1), date(2027, 1, 18)}

PREMIUM_BUDGET_FRAC = 0.18
LEG_PREMIUM_FRAC = 0.026
TAKE_PROFIT = 0.60
STOP_LOSS = -0.45
MAX_US_ENTRIES_PER_SESSION = 2
CRYPTO_ENTRY_GAP_SEC = 6 * 3600
REENTRY_COOLDOWN_SEC = 20 * 3600

# underlying -> (expiry, strike grid, assumed IV for sizing)
US_BOOK = {
    "SPY": (date(2027, 1, 22), 1.0, 0.20),
    "QQQ": (date(2027, 1, 22), 1.0, 0.24),
    "AAPL": (date(2027, 1, 15), 5.0, 0.30),
    "MSFT": (date(2027, 1, 15), 5.0, 0.28),
    "NVDA": (date(2027, 1, 15), 5.0, 0.45),
}
# underlying -> (deribit prefix, expiry label, strike grid, qty step)
CRYPTO_BOOK = {
    "BTC-USD": ("BTC_USDC", "29JAN27", 1000.0, 0.01),
    "ETH-USD": ("ETH_USDC", "29JAN27", 25.0, 0.1),
}


def log(event, **kw):
    print(json.dumps({"ts": datetime.now(timezone.utc).isoformat(), "event": event, **kw}),
          flush=True)


def http_json(url, payload=None, auth=False, tries=4):
    """JSON over HTTP with retries; tolerates truncated chunked bodies."""
    last = None
    for attempt in range(tries):
        data = json.dumps(payload).encode() if payload is not None else None
        headers = {"Accept": "application/json", "User-Agent": UA}
        if data is not None:
            headers["Content-Type"] = "application/json"
        if auth:
            headers["Authorization"] = "Bearer " + KEY
        req = urllib.request.Request(url, data=data, headers=headers,
                                     method="POST" if data is not None else "GET")
        try:
            with urllib.request.urlopen(req, timeout=30) as resp:
                raw = resp.read()
            return json.loads(raw.decode())
        except urllib.error.HTTPError as exc:
            body = exc.read().decode(errors="replace")
            if exc.code < 500 and exc.code != 429:
                raise RuntimeError(f"HTTP {exc.code} {url}: {body[:300]}") from exc
            last = RuntimeError(f"HTTP {exc.code} {url}: {body[:200]}")
        except http.client.IncompleteRead as exc:
            try:
                return json.loads(exc.partial.decode())
            except Exception:
                last = exc
        except (urllib.error.URLError, TimeoutError, ConnectionError) as exc:
            last = exc
        time.sleep(min(2 ** attempt, 8))
    raise RuntimeError(f"request failed {url}: {last}")


def load_state():
    try:
        st = json.load(open(STATE_PATH))
    except Exception:
        st = {}
    st.setdefault("n", 0)
    st.setdefault("legs", {})          # symbol -> {underlying, entry_premium, qty, opened_at}
    st.setdefault("last_entry", {})    # underlying -> epoch
    st.setdefault("us_entries_by_day", {})
    st.setdefault("orders_sent", 0)
    return st


def save_state(st):
    tmp = STATE_PATH + ".tmp"
    with open(tmp, "w") as fh:
        json.dump(st, fh, indent=2)
    os.replace(tmp, STATE_PATH)


# ---------- market data (public, no keys) ----------

def yahoo_closes(ticker):
    url = f"https://query1.finance.yahoo.com/v8/finance/chart/{ticker}?interval=1d&range=1mo"
    res = http_json(url)["chart"]["result"][0]
    closes = [c for c in res["indicators"]["quote"][0]["close"] if c]
    return float(res["meta"]["regularMarketPrice"]), closes


def coinbase_closes(product):
    url = f"https://api.exchange.coinbase.com/products/{product}/candles?granularity=86400"
    rows = http_json(url)  # [time, low, high, open, close, volume], newest first
    closes = [float(r[4]) for r in reversed(rows)]
    return closes[-1], closes


def trend_score(closes):
    """Weighted 5d/10d momentum; ~0 means no directional edge worth theta."""
    if len(closes) < 11:
        return 0.0
    r5 = closes[-1] / closes[-6] - 1.0
    r10 = closes[-1] / closes[-11] - 1.0
    return 0.6 * r5 + 0.4 * r10


def deribit_ticker(symbol):
    url = "https://www.deribit.com/api/v2/public/ticker?instrument_name=" + symbol
    return http_json(url)["result"]


def bs_price(spot, strike, years, iv, is_call):
    if years <= 0 or iv <= 0:
        return max(0.0, spot - strike) if is_call else max(0.0, strike - spot)
    d1 = (math.log(spot / strike) + 0.5 * iv * iv * years) / (iv * math.sqrt(years))
    d2 = d1 - iv * math.sqrt(years)
    cdf = lambda x: 0.5 * (1.0 + math.erf(x / math.sqrt(2.0)))
    if is_call:
        return spot * cdf(d1) - strike * cdf(d2)
    return strike * cdf(-d2) - spot * cdf(-d1)


def occ_symbol(root, expiry, is_call, strike):
    return f"{root}{expiry:%y%m%d}{'C' if is_call else 'P'}{int(round(strike * 1000)):08d}"


def instrument_ok(symbol):
    try:
        inst = http_json(f"{API}/v1/instruments/{symbol}", auth=True)
    except Exception as exc:
        log("instrument_lookup_failed", symbol=symbol, error=str(exc)[:200])
        return False
    return inst.get("asset_class") == "option" and inst.get("status") == "active"


def nyse_open(now):
    local = now.astimezone(NY)
    if local.weekday() >= 5 or local.date() in NYSE_HOLIDAYS:
        return False
    return dtime(9, 35) <= local.time() <= dtime(15, 50)


# ---------- orders ----------

def place_order(st, symbol, side, qty_text):
    """One tagged market order. Counter is persisted before sending so a
    crash can never reuse a client_order_id."""
    st["n"] += 1
    st["orders_sent"] += 1
    tag = f"mf1.{COMMIT8}.{st['n']}"
    save_state(st)
    body = {"client_order_id": tag, "symbol": symbol, "asset_class": "option",
            "side": side, "type": "market", "qty": qty_text, "time_in_force": "day"}
    resp = http_json(API + "/v1/orders", body, auth=True, tries=2)
    order = resp.get("order", {}) if isinstance(resp, dict) else {}
    log("order", symbol=symbol, side=side, qty=qty_text, tag=tag,
        status=order.get("status"), filled_qty=order.get("filled_qty"))
    return order


def fmt_qty(qty, step):
    decimals = max(0, -int(math.floor(math.log10(step)))) if step < 1 else 0
    return f"{qty:.{decimals}f}"


# ---------- one cycle ----------

def cycle(st):
    now = datetime.now(timezone.utc)
    account = http_json(API + "/v1/account", auth=True)
    equity = float(account["equity"])
    positions = {}
    for p in http_json(API + "/v1/positions", auth=True).get("items", []):
        if float(p.get("qty") or 0) != 0:
            positions[p["symbol"]] = p
    log("cycle", equity=equity, positions=sorted(positions),
        nyse_open=nyse_open(now), commit8=COMMIT8 or None, n=st["n"])

    # Adopt anything held that state does not know (restart safety).
    for sym, p in positions.items():
        if sym not in st["legs"]:
            st["legs"][sym] = {"underlying": None, "entry_premium": None,
                               "qty": float(p["qty"]), "adopted": True}
    for sym in list(st["legs"]):
        if sym not in positions:
            del st["legs"][sym]
    save_state(st)

    if not re.fullmatch(r"[0-9a-f]{8}", COMMIT8 or ""):
        log("observe_only_no_commit8")
        return
    if now >= DEADLINE:
        log("past_deadline_no_orders")
        return

    # --- exits first ---
    for sym, p in list(positions.items()):
        qty = float(p["qty"])
        if qty <= 0:
            log("unexpected_short_position_left_alone", symbol=sym, qty=qty)
            continue
        is_us = not sym.startswith(("BTC_USDC", "ETH_USDC"))
        leg = st["legs"].get(sym, {})
        entry = leg.get("entry_premium")
        mark = float(p["mark_price"]) if p.get("mark_price") is not None else None
        reason = None
        if now >= FLATTEN_ALL or (is_us and now >= FLATTEN_US):
            reason = "flatten_before_deadline"
        elif entry and mark:
            pnl = mark / entry - 1.0
            if pnl >= TAKE_PROFIT:
                reason = f"take_profit {pnl:.2f}"
            elif pnl <= STOP_LOSS:
                reason = f"stop_loss {pnl:.2f}"
        if reason is None and leg.get("underlying"):
            # Strong trend flip against the leg's direction: theta is no
            # longer being paid for by drift, so leave.
            und = leg["underlying"]
            is_call = sym.endswith("-C") or sym[-9:-8] == "C"
            try:
                closes = (coinbase_closes(und)[1] if und in CRYPTO_BOOK
                          else yahoo_closes(und)[1])
                score = trend_score(closes)
                if (is_call and score < -0.01) or (not is_call and score > 0.01):
                    reason = f"trend_flip {score:.3f}"
            except Exception as exc:
                log("trend_check_failed", symbol=sym, error=str(exc)[:200])
        if reason and (not is_us or nyse_open(now) or now >= FLATTEN_US):
            step = 0.01 if sym.startswith("BTC") else 0.1 if sym.startswith("ETH") else 1
            try:
                place_order(st, sym, "sell", fmt_qty(qty, step))
                if leg.get("underlying"):
                    st["last_entry"][leg["underlying"]] = time.time()
                st["legs"].pop(sym, None)
                positions.pop(sym, None)
                log("exit", symbol=sym, reason=reason)
            except Exception as exc:
                log("exit_failed", symbol=sym, error=str(exc)[:300])
            save_state(st)

    # --- entries ---
    premium_deployed = sum(
        (leg.get("entry_premium") or 0) * leg.get("qty", 0)
        * (100 if not sym.startswith(("BTC_USDC", "ETH_USDC")) else 1)
        for sym, leg in st["legs"].items())
    budget = equity * PREMIUM_BUDGET_FRAC
    leg_target = equity * LEG_PREMIUM_FRAC
    held_underlyings = {leg.get("underlying") for leg in st["legs"].values()}
    today_ny = now.astimezone(NY).date().isoformat()
    us_today = st["us_entries_by_day"].get(today_ny, 0)

    candidates = []  # (underlying, symbol, qty_text, est_premium_total, is_us)
    # Crypto legs: real Deribit quotes, spread-guarded.
    for und, (prefix, exp_label, grid, step) in CRYPTO_BOOK.items():
        if und in held_underlyings:
            continue
        if time.time() - st["last_entry"].get(und, 0) < CRYPTO_ENTRY_GAP_SEC and st["last_entry"].get(und):
            continue
        try:
            spot, closes = coinbase_closes(und)
            score = trend_score(closes)
            if abs(score) < 0.004:
                log("skip_flat_trend", underlying=und, score=round(score, 4))
                continue
            strike = round(spot / grid) * grid
            sym = f"{prefix}-{exp_label}-{int(strike)}-{'C' if score > 0 else 'P'}"
            tick = deribit_ticker(sym)
            bid, ask = tick.get("best_bid_price"), tick.get("best_ask_price")
            if not bid or not ask or ask <= 0:
                log("skip_no_quote", symbol=sym)
                continue
            mid = (bid + ask) / 2
            if (ask - bid) / mid > 0.06:
                log("skip_wide_spread", symbol=sym, spread_frac=round((ask - bid) / mid, 4))
                continue
            qty = math.floor((leg_target / ask) / step) * step
            if qty < step:
                continue
            candidates.append((und, sym, fmt_qty(qty, step), qty * ask, False, ask, qty))
        except Exception as exc:
            log("crypto_candidate_failed", underlying=und, error=str(exc)[:300])

    # US legs: session-gated, staggered per session.
    if nyse_open(now) and now < FLATTEN_US:
        for und, (expiry, grid, iv) in US_BOOK.items():
            if und in held_underlyings:
                continue
            if time.time() - st["last_entry"].get(und, 0) < REENTRY_COOLDOWN_SEC and st["last_entry"].get(und):
                continue
            try:
                spot, closes = yahoo_closes(und)
                score = trend_score(closes)
                if abs(score) < 0.003:
                    log("skip_flat_trend", underlying=und, score=round(score, 4))
                    continue
                strike = round(spot / grid) * grid
                years = max((expiry - now.date()).days, 1) / 365.0
                est = bs_price(spot, strike, years, iv, score > 0)
                if est <= 0:
                    continue
                contracts = max(1, int(round(leg_target / (est * 100))))
                sym = occ_symbol(und, expiry, score > 0, strike)
                if not instrument_ok(sym):
                    # neighbouring strike on the grid, once
                    strike2 = strike + grid
                    sym2 = occ_symbol(und, expiry, score > 0, strike2)
                    if not instrument_ok(sym2):
                        log("skip_unknown_contract", symbol=sym)
                        continue
                    sym, strike = sym2, strike2
                    est = bs_price(spot, strike, years, iv, score > 0)
                candidates.append((und, sym, str(contracts), contracts * est * 100,
                                   True, est, float(contracts)))
            except Exception as exc:
                log("us_candidate_failed", underlying=und, error=str(exc)[:300])
    else:
        log("us_session_closed_or_flatten_window")

    for und, sym, qty_text, premium, is_us, unit_premium, qty in candidates:
        if premium_deployed + premium > budget:
            log("skip_premium_budget", symbol=sym, deployed=round(premium_deployed),
                budget=round(budget))
            continue
        if is_us and us_today >= MAX_US_ENTRIES_PER_SESSION:
            log("skip_us_session_stagger", symbol=sym, us_today=us_today)
            continue
        try:
            order = place_order(st, sym, "buy", qty_text)
        except Exception as exc:
            log("entry_failed", symbol=sym, error=str(exc)[:300])
            continue
        st["legs"][sym] = {"underlying": und, "entry_premium": unit_premium,
                           "qty": qty, "opened_at": now.isoformat()}
        st["last_entry"][und] = time.time()
        if is_us:
            us_today += 1
            st["us_entries_by_day"][today_ny] = us_today
        premium_deployed += premium
        save_state(st)


def main():
    if not KEY:
        raise SystemExit("CT_API_KEY is required")
    st = load_state()
    log("start", commit8=COMMIT8 or None, n=st["n"], once=bool(os.environ.get("BOT_ONCE")))
    while True:
        try:
            cycle(st)
        except Exception as exc:
            log("cycle_failed", error=str(exc)[:400])
        if os.environ.get("BOT_ONCE"):
            return 0
        time.sleep(int(os.environ.get("BOT_INTERVAL_SEC", "900")))


if __name__ == "__main__":
    raise SystemExit(main())
