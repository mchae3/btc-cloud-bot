"""
BTC Quant Lab — TFSA Multi-ETF Low-Frequency Engine (Pure Python 3.9)
=====================================================================
Implements QIS-7 validated TFSA zero-commission US 3x ETF + Gold + SGOV sleeves:
  1. growth   (H5_DXY40_M60 — Battle H Grand Champion v3):
     {SOXL, TQQQ, GLD} active-sleeve dynamic reallocation (cap 60% per asset), SMA40 2d + FBVol60 + SGOV
     + Macro Dollar Liquidity Filter: when DXY (DX-Y.NYB) > SMA40, scale 3x equity (SOXL/TQQQ) by 0.60 (keep GLD untouched)
     -> 16/16 plateau pass | 11Y CAGR 33.2% | MDD 24.0% (-6.1%p) | Sh 1.25 | Cal 1.38 | Val +97.6% | OOS +142.8% (MDD 13.6%, Sh 1.88)
     -> Graceful fallback to v2 (100% scale) if DX-Y.NYB fetch is unavailable
  2. balanced (EW_SOXL_TQQQ_GLD_FBV60) : 1/3 SOXL + 1/3 TQQQ + 1/3 GLD, SMA40 2d + FBVol60 + SGOV
     -> 11Y CAGR 28.6% | MDD 25.7% | Sh 1.13 | Val +69.9% | OOS +108.7% (MDD 14.1%, Sh 1.54)
  3. rotation (A3_Top2_B2060_FBV60)    : Top-2 of {SOXL,TQQQ,UPRO,GLD} by Blend(20d,60d) + FBVol60
     -> 11Y CAGR 34.0% | MDD 40.1% | Sh 1.00 | Harsh #1 (CAGR 28.1% / MDD 35.9%) | OOS +155.5%

Strict QIS-7 Guarantees:
  - Pure stdlib Python 3.9 (runs identically in workspace, ~/.btc-quant-lab, and btc-cloud-bot).
  - Strictly causal (Prefix Invariant: 0.0 diff across historical cutoffs).
  - Closed-day canonical state separated from live 15:50 ET provisional close preview.
  - 15% rebalance deadband (full BUY/SELL always triggers; partial trims <15%p -> HOLD).
"""

import json
import math
import ssl
import threading
import time
import urllib.request
from datetime import datetime, timezone
from pathlib import Path
from zoneinfo import ZoneInfo

ET_TZ = ZoneInfo("America/New_York")
TORONTO_TZ = ZoneInfo("America/Toronto")

TFSA_SYMBOLS = ("SOXL", "TQQQ", "UPRO", "GLD")
DXY_SYMBOL = "DX-Y.NYB"
DXY_SMA_LEN = 40
DXY_EQUITY_MULT = 0.60
ANN_FACTOR = 252.0
DEFAULT_VOL_TARGET = 60.0
DEFAULT_DEADBAND_PCT = 15.0

_CACHE_LOCK = threading.Lock()
_YAHOO_CACHE = {}  # sym -> {"ts": float, "bars": list, "live_price": float, "market_state": str}


def _get_ssl_context():
    cafile = ssl.get_default_verify_paths().cafile
    if cafile and Path(cafile).is_file():
        return ssl.create_default_context(cafile=str(cafile))
    try:
        import certifi
        return ssl.create_default_context(cafile=certifi.where())
    except ImportError:
        pass
    mac_ca = Path("/etc/ssl/cert.pem")
    if mac_ca.is_file():
        return ssl.create_default_context(cafile=str(mac_ca))
    return ssl.create_default_context()


def _http_get_json(url, timeout=12):
    req = urllib.request.Request(
        url,
        headers={
            "User-Agent": "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36",
            "Accept": "application/json",
        },
    )
    with urllib.request.urlopen(req, timeout=timeout, context=_get_ssl_context()) as resp:
        return json.loads(resp.read().decode("utf-8"))


def fetch_yahoo_etf_daily(symbol, range_str="2y", ttl_sec=60.0, now_s=None):
    """Fetch split/dividend-adjusted daily OHLC bars + live regularMarketPrice from Yahoo Finance."""
    now_t = time.time() if now_s is None else float(now_s)
    with _CACHE_LOCK:
        cached = _YAHOO_CACHE.get(symbol)
        if cached is not None and (now_t - cached["ts"]) < ttl_sec:
            return cached["bars"], cached["live_price"], cached["market_state"]

    url = (
        f"https://query1.finance.yahoo.com/v8/finance/chart/{symbol}"
        f"?range={range_str}&interval=1d&events=div%2Csplits"
    )
    data = _http_get_json(url, timeout=12)
    res = data["chart"]["result"][0]
    meta = res.get("meta") or {}
    ts_list = res.get("timestamp") or []
    q = (res.get("indicators") or {}).get("quote", [{}])[0]
    adj_wrap = (res.get("indicators") or {}).get("adjclose", [{}])
    adj_list = adj_wrap[0].get("adjclose") if adj_wrap else None

    opens = q.get("open") or []
    highs = q.get("high") or []
    lows = q.get("low") or []
    closes = q.get("close") or []

    bars = []
    seen = set()
    for i, ts in enumerate(ts_list):
        if i >= len(closes):
            break
        o = opens[i] if i < len(opens) else None
        h = highs[i] if i < len(highs) else None
        l = lows[i] if i < len(lows) else None
        c = closes[i]
        ac = adj_list[i] if (adj_list and i < len(adj_list)) else c
        if any(x is None or not math.isfinite(x) or x <= 0 for x in (o, h, l, c)):
            continue
        if ac is None or not math.isfinite(ac) or ac <= 0:
            ac = c
        ratio = ac / c
        d_et = datetime.fromtimestamp(int(ts), tz=ET_TZ).strftime("%Y-%m-%d")
        if d_et in seen:
            continue
        seen.add(d_et)
        ao = o * ratio
        ah = max(h * ratio, ao, ac)
        al = min(l * ratio, ao, ac)
        bars.append({
            "date": d_et,
            "open": round(ao, 6),
            "high": round(ah, 6),
            "low": round(al, 6),
            "close": round(ac, 6),
        })

    bars.sort(key=lambda x: x["date"])
    raw_live = meta.get("regularMarketPrice")
    live_px = float(raw_live) if (raw_live is not None and math.isfinite(float(raw_live)) and float(raw_live) > 0) else (
        float(bars[-1]["close"]) if bars else 0.0
    )
    market_state = str(meta.get("marketState") or "CLOSED")

    with _CACHE_LOCK:
        _YAHOO_CACHE[symbol] = {
            "ts": time.time(),
            "bars": bars,
            "live_price": live_px,
            "market_state": market_state,
        }
    return bars, live_px, market_state


def _compute_series_features(closes, ann_factor=ANN_FACTOR):
    """Strictly causal indicators using indices <= i only."""
    n = len(closes)
    sma40 = [None] * n
    ret20 = [None] * n
    ret60 = [None] * n
    rv5 = [None] * n
    rv20 = [None] * n
    dret = [None] * n

    for i in range(n):
        c = closes[i]
        if c is None or c <= 0:
            continue
        if i > 0 and closes[i - 1] is not None and closes[i - 1] > 0:
            dret[i] = c / closes[i - 1] - 1.0
        if i >= 39:
            w = closes[i - 39 : i + 1]
            if all(x is not None and x > 0 for x in w):
                sma40[i] = sum(w) / 40.0
        if i >= 20 and closes[i - 20] is not None and closes[i - 20] > 0:
            ret20[i] = c / closes[i - 20] - 1.0
        if i >= 60 and closes[i - 60] is not None and closes[i - 60] > 0:
            ret60[i] = c / closes[i - 60] - 1.0
        if i >= 5:
            rs5 = [x for x in dret[i - 4 : i + 1] if x is not None]
            if len(rs5) == 5:
                mu = sum(rs5) / 5.0
                var = sum((x - mu) ** 2 for x in rs5) / 4.0
                rv5[i] = math.sqrt(max(0.0, var)) * math.sqrt(ann_factor) * 100.0
        if i >= 20:
            rs20 = [x for x in dret[i - 19 : i + 1] if x is not None]
            if len(rs20) == 20:
                mu = sum(rs20) / 20.0
                var = sum((x - mu) ** 2 for x in rs20) / 19.0
                rv20[i] = math.sqrt(max(0.0, var)) * math.sqrt(ann_factor) * 100.0

    return {
        "sma40": sma40,
        "ret20": ret20,
        "ret60": ret60,
        "rv5": rv5,
        "rv20": rv20,
    }


def _compute_sma_trend_history(closes, sma40, confirm_days=2):
    """Causal trend history: immediate BUY on close > sma40, SELL after confirm_days consecutive closes < sma40."""
    n = len(closes)
    in_pos_arr = [False] * n
    below_arr = [0] * n
    in_pos = False
    below = 0
    for i in range(n):
        c = closes[i]
        ln = sma40[i]
        if c is None or ln is None:
            in_pos = False
            below = 0
        elif not in_pos:
            if c > ln:
                in_pos = True
                below = 0
        else:
            if c < ln:
                below += 1
                if below >= confirm_days:
                    in_pos = False
                    below = 0
            else:
                below = 0
        in_pos_arr[i] = in_pos
        below_arr[i] = below
    return in_pos_arr, below_arr


def _fbvol_scale(rv5_val, rv20_val, vol_target=DEFAULT_VOL_TARGET):
    if vol_target <= 0:
        return 1.0
    if rv20_val is None or rv20_val <= 1e-6:
        return 1.0
    eff = max(rv20_val, rv5_val) if rv5_val is not None else rv20_val
    return min(1.0, vol_target / max(eff, 1e-6))


def _build_top2_rotation_history(n, symbols, trend_by_sym, feats_by_sym, vol_target=DEFAULT_VOL_TARGET, rebal_every=5, rank_buffer=0.03):
    """Causal Top-2 Blend(20d,60d) + FBVol rotation weight history (matches research_small_seed_rotation.py A3_Top2_B2060_FBV60)."""
    weights = [{} for _ in range(n)]
    cur_picks = []
    for i in range(n):
        scored = {}
        for sym in symbols:
            if i < 60 or not trend_by_sym[sym][i]:
                continue
            r20 = feats_by_sym[sym]["ret20"][i]
            r60 = feats_by_sym[sym]["ret60"][i]
            if r20 is None or r60 is None:
                continue
            scored[sym] = 0.5 * r20 + 0.5 * r60
        cur_picks = [s for s in cur_picks if s in scored]
        if (i % rebal_every == 0) or (len(cur_picks) < 2 and len(scored) > len(cur_picks)):
            ranked = sorted(
                scored.keys(),
                key=lambda s: scored[s] + (rank_buffer if s in cur_picks else 0.0),
                reverse=True,
            )
            cur_picks = ranked[:2]
        w = {}
        for sym in cur_picks:
            sc = _fbvol_scale(feats_by_sym[sym]["rv5"][i], feats_by_sym[sym]["rv20"][i], vol_target)
            w[sym] = 0.5 * sc
        tot = sum(w.values())
        if tot > 1.0:
            for s in list(w.keys()):
                w[s] /= tot
        weights[i] = w
    return weights


def _evaluate_deadband_action(prev_weights, cur_weights, deadband_pct=DEFAULT_DEADBAND_PCT):
    """Check whether rebalancing is required under deadband_pct (full entry/exit always triggers)."""
    db = float(deadband_pct) / 100.0
    changes = []
    needs_rebalance = False
    for sym in TFSA_SYMBOLS:
        pw = float(prev_weights.get(sym, 0.0))
        cw = float(cur_weights.get(sym, 0.0))
        diff = cw - pw
        flipped = (pw <= 1e-6 and cw > 1e-6) or (pw > 1e-6 and cw <= 1e-6)
        if flipped or abs(diff) >= db:
            needs_rebalance = True
            if pw <= 1e-6 and cw > 1e-6:
                act = "BUY"
            elif pw > 1e-6 and cw <= 1e-6:
                act = "SELL_ALL"
            elif diff > 0:
                act = "ADD"
            else:
                act = "TRIM"
            changes.append({
                "symbol": sym,
                "action": act,
                "prevPct": round(pw * 100.0, 1),
                "targetPct": round(cw * 100.0, 1),
                "deltaPct": round(diff * 100.0, 1),
            })
    return {
        "needsRebalance": needs_rebalance,
        "code": "REBALANCE" if needs_rebalance else "HOLD",
        "label": "🟢 리밸런싱 필요" if needs_rebalance else "⚪ 유지 (HOLD · 15% 데드밴드 이내)",
        "changes": changes,
    }


def _pack_profile(profile_id, name, desc, stats_note, prev_w, cur_w, seed_usd, deadband_pct):
    alloc = {}
    invested = 0.0
    for sym in TFSA_SYMBOLS:
        w = max(0.0, float(cur_w.get(sym, 0.0)))
        if w > 1e-6:
            alloc[sym] = {
                "weightPct": round(w * 100.0, 1),
                "usd": round(seed_usd * w, 2),
            }
            invested += w
    sgov_w = max(0.0, 1.0 - invested)
    alloc["SGOV"] = {
        "weightPct": round(sgov_w * 100.0, 1),
        "usd": round(seed_usd * sgov_w, 2),
    }
    action = _evaluate_deadband_action(prev_w, cur_w, deadband_pct=deadband_pct)
    return {
        "id": profile_id,
        "name": name,
        "desc": desc,
        "statsNote": stats_note,
        "investedPct": round(invested * 100.0, 1),
        "cashSgovPct": round(sgov_w * 100.0, 1),
        "allocations": alloc,
        "weights": {s: round(float(cur_w.get(s, 0.0)), 6) for s in TFSA_SYMBOLS},
        "prevWeights": {s: round(float(prev_w.get(s, 0.0)), 6) for s in TFSA_SYMBOLS},
        "action": action,
    }


def _align_causal_close_series(bars, target_dates, as_of_date=None):
    """Strictly causal forward-fill alignment of an external daily bar series onto target_dates."""
    n = len(target_dates)
    if not bars:
        return [None] * n
    filtered = [
        (b["date"], float(b["close"]))
        for b in bars
        if (as_of_date is None or b["date"] < as_of_date)
        and b.get("close") is not None
        and math.isfinite(float(b["close"]))
        and float(b["close"]) > 0
    ]
    filtered.sort(key=lambda x: x[0])
    out = []
    p = 0
    last_v = None
    nf = len(filtered)
    for d in target_dates:
        while p < nf and filtered[p][0] <= d:
            last_v = filtered[p][1]
            p += 1
        out.append(last_v)
    return out


def _compute_simple_sma(values, length):
    n = len(values)
    L = int(length)
    out = [None] * n
    if L <= 0:
        return out
    for i in range(L - 1, n):
        w = values[i - L + 1 : i + 1]
        if all(x is not None and x > 0 for x in w):
            out[i] = sum(w) / float(L)
    return out


def compute_tfsa_portfolio_from_bars(
    bars_by_sym,
    live_prices=None,
    as_of_date=None,
    seed_usd=1000.0,
    vol_target=DEFAULT_VOL_TARGET,
    deadband_pct=DEFAULT_DEADBAND_PCT,
    market_state="CLOSED",
    dxy_bars=None,
    dxy_live_price=None,
    dxy_sma_len=DXY_SMA_LEN,
    dxy_equity_mult=DXY_EQUITY_MULT,
):
    """
    Pure deterministic causal computation from daily bars (and optional live provisional prices).
    - bars_by_sym: dict[sym -> list of {'date','open','high','low','close'}]
    - as_of_date: YYYY-MM-DD (ET). Bars with date < as_of_date are treated as closed canonical days;
                  if live_prices is supplied, a provisional bar at as_of_date is appended for live 15:50 ET preview.
    - dxy_bars: optional DX-Y.NYB daily bars for Battle H v3 macro liquidity filter (DXY > SMA40 -> 3x equity * 0.60).
                Gracefully falls back to 1.0x (v2 behavior) if omitted or unavailable.
    """
    seed = max(1.0, float(seed_usd))
    for sym in TFSA_SYMBOLS:
        if sym not in bars_by_sym or len(bars_by_sym[sym]) < 65:
            return {"available": False, "error": f"{sym} 일봉 데이터 부족 (최소 65일 필요)"}

    # Canonical closed dates strictly < as_of_date (or all bars if as_of_date is None)
    soxl_bars = [b for b in bars_by_sym["SOXL"] if (as_of_date is None or b["date"] < as_of_date)]
    if len(soxl_bars) < 65:
        return {"available": False, "error": "확정 일봉 데이터 부족"}

    dates = [b["date"] for b in soxl_bars]
    aligned_close = {}
    for sym in TFSA_SYMBOLS:
        by_d = {b["date"]: float(b["close"]) for b in bars_by_sym[sym] if (as_of_date is None or b["date"] < as_of_date)}
        arr = []
        last_v = None
        for d in dates:
            v = by_d.get(d)
            if v is not None and v > 0:
                last_v = v
            arr.append(v if (v is not None and v > 0) else last_v)
        aligned_close[sym] = arr

    raw_dxy_bars = dxy_bars if dxy_bars is not None else bars_by_sym.get(DXY_SYMBOL)
    dxy_aligned = _align_causal_close_series(raw_dxy_bars, dates, as_of_date=as_of_date)

    is_provisional = False
    if live_prices and as_of_date:
        valid_live = all(
            (sym in live_prices and live_prices[sym] is not None and float(live_prices[sym]) > 0)
            for sym in TFSA_SYMBOLS
        )
        if valid_live:
            is_provisional = True
            dates = dates + [as_of_date]
            for sym in TFSA_SYMBOLS:
                aligned_close[sym] = aligned_close[sym] + [float(live_prices[sym])]
            dxy_live = dxy_live_price if dxy_live_price is not None else live_prices.get(DXY_SYMBOL)
            if dxy_live is not None and math.isfinite(float(dxy_live)) and float(dxy_live) > 0:
                dxy_aligned = dxy_aligned + [float(dxy_live)]
            else:
                dxy_aligned = dxy_aligned + [dxy_aligned[-1] if dxy_aligned else None]

    n = len(dates)
    feats = {s: _compute_series_features(aligned_close[s]) for s in TFSA_SYMBOLS}
    dxy_sma = _compute_simple_sma(dxy_aligned, dxy_sma_len)
    trends = {}
    belows = {}
    for s in TFSA_SYMBOLS:
        tr, bl = _compute_sma_trend_history(aligned_close[s], feats[s]["sma40"], confirm_days=2)
        trends[s] = tr
        belows[s] = bl

    # Compute full causal histories for all 3 profiles
    dyn_growth_hist = []
    ew_bal_hist = []
    dxy_mult_val = float(dxy_equity_mult)
    for i in range(n):
        # Battle H Grand Champion v3 (H5_DXY40_M60):
        # Active uptrends in {SOXL, TQQQ, GLD} share cash up to 60% cap * FBVol60.
        # When DXY > SMA40 (USD liquidity tightening), scale 3x equity (SOXL/TQQQ) by 0.60; keep GLD untouched.
        dxy_tight = bool(
            dxy_aligned[i] is not None
            and dxy_sma[i] is not None
            and dxy_sma[i] > 0
            and dxy_aligned[i] > dxy_sma[i]
        )
        eq_mult = dxy_mult_val if dxy_tight else 1.0
        active_stg = [s for s in ("SOXL", "TQQQ", "GLD") if i >= 60 and trends[s][i]]
        wg = {}
        if active_stg:
            raw_slot = min(0.60, 1.0 / float(len(active_stg)))
            for s in active_stg:
                sc = _fbvol_scale(feats[s]["rv5"][i], feats[s]["rv20"][i], vol_target)
                m = eq_mult if s in ("SOXL", "TQQQ") else 1.0
                wg[s] = raw_slot * sc * m
        dyn_growth_hist.append(wg)

        wb = {}
        for s in ("SOXL", "TQQQ", "GLD"):
            if i >= 60 and trends[s][i]:
                wb[s] = (1.0 / 3.0) * _fbvol_scale(feats[s]["rv5"][i], feats[s]["rv20"][i], vol_target)
        ew_bal_hist.append(wb)

    rot_hist = _build_top2_rotation_history(n, TFSA_SYMBOLS, trends, feats, vol_target=vol_target, rebal_every=5, rank_buffer=0.03)

    idx_cur = n - 1
    idx_prev = max(0, n - 2)

    assets_summary = []
    for s in TFSA_SYMBOLS:
        px = aligned_close[s][idx_cur]
        prev_px = aligned_close[s][idx_prev]
        chg_pct = ((px / prev_px) - 1.0) * 100.0 if (prev_px and prev_px > 0) else 0.0
        sma40_v = feats[s]["sma40"][idx_cur]
        dist_sma = ((px / sma40_v) - 1.0) * 100.0 if (sma40_v and sma40_v > 0) else 0.0
        rv5_v = feats[s]["rv5"][idx_cur]
        rv20_v = feats[s]["rv20"][idx_cur]
        eff_v = max(rv20_v, rv5_v) if (rv20_v is not None and rv5_v is not None) else rv20_v
        scale_v = _fbvol_scale(rv5_v, rv20_v, vol_target)
        r20 = feats[s]["ret20"][idx_cur]
        r60 = feats[s]["ret60"][idx_cur]
        blend_m = (0.5 * r20 + 0.5 * r60) * 100.0 if (r20 is not None and r60 is not None) else None
        in_up = trends[s][idx_cur]
        bl_cnt = belows[s][idx_cur]
        if in_up and bl_cnt == 1:
            trend_label = "⚠️ 이탈 1일차 (내일 추가 이탈 시 청산)"
            trend_code = "WARN_EXIT_1D"
        elif in_up:
            trend_label = "🟢 상승 추세"
            trend_code = "UP"
        else:
            trend_label = "🔴 하락/현금"
            trend_code = "DOWN"
        assets_summary.append({
            "symbol": s,
            "price": round(px, 2),
            "changePct": round(chg_pct, 2),
            "sma40": round(sma40_v, 2) if sma40_v is not None else None,
            "distSma40Pct": round(dist_sma, 2),
            "inUptrend": in_up,
            "belowCount": bl_cnt,
            "trendCode": trend_code,
            "trendLabel": trend_label,
            "rv5Pct": round(rv5_v, 1) if rv5_v is not None else None,
            "rv20Pct": round(rv20_v, 1) if rv20_v is not None else None,
            "effVolPct": round(eff_v, 1) if eff_v is not None else None,
            "fbVolScalePct": round(scale_v * 100.0, 1),
            "blendMomPct": round(blend_m, 1) if blend_m is not None else None,
        })

    dxy_cur = dxy_aligned[idx_cur]
    dxy_prev = dxy_aligned[idx_prev]
    dxy_s_cur = dxy_sma[idx_cur]
    dxy_avail = (dxy_cur is not None and dxy_s_cur is not None and dxy_s_cur > 0)
    dxy_tight_cur = bool(dxy_avail and dxy_cur > dxy_s_cur)
    dxy_dist = ((dxy_cur / dxy_s_cur) - 1.0) * 100.0 if dxy_avail else None
    dxy_chg = ((dxy_cur / dxy_prev) - 1.0) * 100.0 if (dxy_cur and dxy_prev and dxy_prev > 0) else 0.0
    dxy_scale_pct = round((dxy_mult_val if dxy_tight_cur else 1.0) * 100.0, 1)
    if dxy_tight_cur:
        dxy_label = f"⚠️ 강달러 긴축 (3x주식 {int(round(dxy_mult_val * 100))}% 축소 · GLD 유지)"
    elif dxy_avail:
        dxy_label = "🟢 달러 완화/중립 (3x주식 100% 정상)"
    else:
        dxy_label = "⚪ DXY 미수신 (v2 폴백 100%)"

    macro_filter = {
        "available": dxy_avail,
        "symbol": DXY_SYMBOL,
        "smaLen": int(dxy_sma_len),
        "price": round(dxy_cur, 2) if dxy_cur is not None else None,
        "changePct": round(dxy_chg, 2) if dxy_cur is not None else None,
        "sma": round(dxy_s_cur, 2) if dxy_s_cur is not None else None,
        "distSmaPct": round(dxy_dist, 2) if dxy_dist is not None else None,
        "isTightening": dxy_tight_cur,
        "equityScalePct": dxy_scale_pct,
        "label": dxy_label,
    }

    profiles = {
        "growth": _pack_profile(
            "growth",
            "👑 동적 성장 v3 (STG 60%캡 · DXY40 필터)",
            "SOXL·TQQQ·GLD 추세 동적배분(60%캡) · DXY>40일선 시 3x주식 60% 축소(GLD 유지) · FBVol60 · SGOV",
            "Battle H 우승(16/16 고원): 11년 CAGR 33.2% · MDD 24.0%(-6.1%p) · Sh 1.25 · OOS +142.8%(MDD 13.6%, Sh 1.88)",
            dyn_growth_hist[idx_prev],
            dyn_growth_hist[idx_cur],
            seed,
            deadband_pct,
        ),
        "balanced": _pack_profile(
            "balanced",
            "🛡️ 초안정 (SOXL·TQQQ·GLD 3분할)",
            "SOXL·TQQQ·GLD 각 33.3% SMA40 2일확인 · FBVol60 · 유휴 SGOV",
            "11년 CAGR 27.8% · MDD 24.7% · Sh 1.11 · OOS +102.7% (MDD 14.1%)",
            ew_bal_hist[idx_prev],
            ew_bal_hist[idx_cur],
            seed,
            deadband_pct,
        ),
        "rotation": _pack_profile(
            "rotation",
            "⚡ Top-2 로테이션 (4종 동적선별)",
            "SOXL/TQQQ/UPRO/GLD 중 추세통과 Blend(20·60d) 상위 2종 · FBVol60",
            "가혹 스트레스 1위 (CAGR 29.6% · MDD 35.1%) · OOS +147.8% (Sh 1.53)",
            rot_hist[idx_prev],
            rot_hist[idx_cur],
            seed,
            deadband_pct,
        ),
    }

    return {
        "available": True,
        "asOfDate": dates[idx_cur],
        "prevClosedDate": dates[idx_prev],
        "isProvisionalLive": is_provisional,
        "marketState": market_state,
        "seedUsd": round(seed, 2),
        "volTargetPct": float(vol_target),
        "deadbandPct": float(deadband_pct),
        "defaultProfile": "growth",
        "macroFilter": macro_filter,
        "assets": assets_summary,
        "profiles": profiles,
        "auditNote": "QIS-7 11년(16~26) 검증 · TFSA 비과세·수수료 0% · 익일 시가 체결 · 15% 데드밴드 · DXY40 유동성 필터",
    }


def get_tfsa_live_snapshot(seed_usd=1000.0, now_s=None):
    """Fetch live + historical Yahoo daily data for SOXL/TQQQ/UPRO/GLD (+ optional DX-Y.NYB) and compute TFSA portfolio allocations."""
    now_t = time.time() if now_s is None else float(now_s)
    today_et = datetime.fromtimestamp(int(now_t), tz=ET_TZ).strftime("%Y-%m-%d")
    bars_by_sym = {}
    live_prices = {}
    market_state = "CLOSED"
    try:
        for sym in TFSA_SYMBOLS:
            bars, live_px, mstate = fetch_yahoo_etf_daily(sym, range_str="2y", ttl_sec=60.0, now_s=now_t)
            bars_by_sym[sym] = bars
            live_prices[sym] = live_px
            if sym == "SOXL":
                market_state = mstate
        # Fetch DX-Y.NYB macro dollar index independently with graceful fallback (never fail snapshot if DXY errors)
        dxy_bars = None
        dxy_live_px = None
        try:
            dxy_bars, dxy_live_px, _ = fetch_yahoo_etf_daily(DXY_SYMBOL, range_str="2y", ttl_sec=60.0, now_s=now_t)
        except Exception:
            dxy_bars = None
            dxy_live_px = None
        # Include provisional live bar only when today_et is a weekday and latest bar or market is active
        dt_et = datetime.fromtimestamp(int(now_t), tz=ET_TZ)
        use_live = (dt_et.weekday() < 5) and (market_state in ("REGULAR", "POST", "POSTPOST", "PRE", "PREPRE") or dt_et.hour >= 9)
        return compute_tfsa_portfolio_from_bars(
            bars_by_sym=bars_by_sym,
            live_prices=live_prices if use_live else None,
            as_of_date=today_et if use_live else None,
            seed_usd=seed_usd,
            market_state=market_state,
            dxy_bars=dxy_bars,
            dxy_live_price=dxy_live_px if use_live else None,
        )
    except Exception as exc:
        return {"available": False, "error": str(exc)}


def _alloc_line_str(profile):
    parts = []
    allocs = profile.get("allocations") or {}
    for sym in ("SOXL", "TQQQ", "GLD", "UPRO", "SGOV"):
        item = allocs.get(sym)
        if item and float(item.get("weightPct", 0.0)) > 0.0:
            parts.append(f"{sym} <b>{item['weightPct']:.0f}%</b>(${item['usd']:,.0f})")
    return " · ".join(parts) if parts else "SGOV 100%"


def format_tfsa_morning_line(snapshot=None):
    """Compact 2-line TFSA Multi-ETF summary appended to Toronto Morning Briefing."""
    snap = snapshot if snapshot is not None else get_tfsa_live_snapshot(seed_usd=1000.0)
    if not isinstance(snap, dict) or not snap.get("available"):
        return ""
    gr = snap["profiles"]["growth"]
    bal = snap["profiles"]["balanced"]
    mf = snap.get("macroFilter") or {}
    if mf.get("available"):
        dxy_tag = f"DXY긴축{int(round(mf.get('equityScalePct', 60)))}%" if mf.get("isTightening") else "DXY정상"
    else:
        dxy_tag = "v2폴백"
    return (
        f"\n• <b>🏦 TFSA 동적성장v3({dxy_tag}):</b> {_alloc_line_str(gr)} ({gr['action']['code']})"
        f"\n• <b>🛡️ TFSA 초안정(+GLD 3분할):</b> {_alloc_line_str(bal)}"
    )


def format_tfsa_telegram_report(snapshot=None, seed_usd=1000.0, header_tag="🏦 TFSA 멀티ETF 저빈도 비중"):
    """Full HTML Telegram report for /tfsa command and weekday 15:50 ET close check."""
    snap = snapshot if snapshot is not None else get_tfsa_live_snapshot(seed_usd=seed_usd)
    if not isinstance(snap, dict) or not snap.get("available"):
        err = snap.get("error", "데이터 조회 실패") if isinstance(snap, dict) else "데이터 조회 실패"
        return f"⚠️ <b>TFSA 멀티ETF 조회 실패:</b> {err}"

    now_tor = datetime.now(TORONTO_TZ)
    mode_tag = "장중 프리뷰(15:50 ET 확정 기준)" if snap.get("isProvisionalLive") else f"확정 종가 ({snap.get('asOfDate')})"
    gr = snap["profiles"]["growth"]
    bal = snap["profiles"]["balanced"]
    rot = snap["profiles"]["rotation"]
    mf = snap.get("macroFilter") or {}
    if mf.get("available") and mf.get("price") is not None and mf.get("sma") is not None:
        macro_line = (
            f"💵 <b>달러 유동성(DXY):</b> {mf['price']:.2f} vs 40일선 {mf['sma']:.2f} "
            f"({mf['distSmaPct']:+.1f}%) — {mf['label']}\n\n"
        )
    else:
        macro_line = f"💵 <b>달러 유동성(DXY):</b> {mf.get('label', '⚪ DXY 미수신 (v2 폴백 100%)')}\n\n"

    asset_lines = []
    for a in snap["assets"]:
        s40 = f"${a['sma40']:.2f}" if a["sma40"] is not None else "-"
        ev = f"{a['effVolPct']:.0f}%" if a["effVolPct"] is not None else "-"
        asset_lines.append(
            f"• <b>{a['symbol']}</b> ${a['price']:.2f} ({a['changePct']:+.1f}%) | "
            f"40일선 {s40} ({a['distSma40Pct']:+.1f}%) | 변동성 {ev} | {a['trendLabel']}"
        )

    change_note = ""
    if gr["action"]["needsRebalance"] and gr["action"]["changes"]:
        ch_items = ", ".join(
            f"{c['symbol']} {c['prevPct']:.0f}%→{c['targetPct']:.0f}%"
            for c in gr["action"]["changes"]
        )
        change_note = f"\n⚡ <b>변경 내역(성장형):</b> {ch_items}"

    return (
        f"<b>{header_tag} ({now_tor.strftime('%m/%d %H:%M %Z')})</b>\n"
        f"<i>기준: {mode_tag} · 시드 ${snap['seedUsd']:,.0f} · 15% 데드밴드</i>\n\n"
        f"{macro_line}"
        f"<b>1️⃣ {gr['name']}</b> — {gr['action']['label']}\n"
        f"→ {_alloc_line_str(gr)}{change_note}\n\n"
        f"<b>2️⃣ {bal['name']}</b> — {bal['action']['label']}\n"
        f"→ {_alloc_line_str(bal)}\n\n"
        f"<b>3️⃣ {rot['name']}</b> — {rot['action']['label']}\n"
        f"→ {_alloc_line_str(rot)}\n\n"
        f"<b>📊 종목별 SMA40 · FBVol60 상태</b>\n" + "\n".join(asset_lines) + "\n\n"
        f"<i>※ 15:50 ET 기준 확인 → 익일 시가 체결 · 불필요한 잦은 매매 차단(TFSA 친화)</i>"
    )
