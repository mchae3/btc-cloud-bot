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
    aligned_open = {}
    for sym in TFSA_SYMBOLS:
        by_d = {b["date"]: float(b["close"]) for b in bars_by_sym[sym] if (as_of_date is None or b["date"] < as_of_date)}
        by_o = {b["date"]: float(b.get("open") or b["close"]) for b in bars_by_sym[sym] if (as_of_date is None or b["date"] < as_of_date)}
        arr = []
        arr_o = []
        last_v = None
        last_o = None
        for d in dates:
            v = by_d.get(d)
            vo = by_o.get(d)
            if v is not None and v > 0:
                last_v = v
            if vo is not None and vo > 0:
                last_o = vo
            arr.append(v if (v is not None and v > 0) else last_v)
            arr_o.append(vo if (vo is not None and vo > 0) else (last_o if last_o is not None else last_v))
        aligned_close[sym] = arr
        aligned_open[sym] = arr_o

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

    idx_closed = max(0, n - 2) if is_provisional else (n - 1)
    dxy_closed_tight = bool(
        dxy_aligned[idx_closed] is not None
        and dxy_sma[idx_closed] is not None
        and dxy_sma[idx_closed] > 0
        and dxy_aligned[idx_closed] > dxy_sma[idx_closed]
    )
    closed_snapshot = {
        "date": dates[idx_closed],
        "opens": {
            s: round(float(aligned_open[s][idx_closed]), 6)
            for s in TFSA_SYMBOLS
            if idx_closed < len(aligned_open[s]) and aligned_open[s][idx_closed] is not None
        },
        "closes": {
            s: round(float(aligned_close[s][idx_closed]), 6)
            for s in TFSA_SYMBOLS
            if aligned_close[s][idx_closed] is not None
        },
        "targetWeights": {s: round(float(dyn_growth_hist[idx_closed].get(s, 0.0)), 6) for s in TFSA_SYMBOLS},
        "dxyTightening": dxy_closed_tight,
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
        "closedSnapshot": closed_snapshot,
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


# ---------------------------------------------------------------------------
# Live Forward-OOS Paper Ledgers: TFSA v3 (H5_DXY40_M60) & 50:50 Unified
# ---------------------------------------------------------------------------

def _safe_num(val, default=0.0):
    try:
        v = float(val)
        return v if math.isfinite(v) else float(default)
    except (TypeError, ValueError):
        return float(default)


def _date_gap_days(prev_date_str, cur_date_str):
    try:
        d0 = datetime.strptime(str(prev_date_str)[:10], "%Y-%m-%d")
        d1 = datetime.strptime(str(cur_date_str)[:10], "%Y-%m-%d")
        return max(0, (d1 - d0).days)
    except (TypeError, ValueError):
        return 0


def _mark_tfsa_holdings(cash, shares, prices):
    total = _safe_num(cash, 0.0)
    invested = 0.0
    for sym, qty in (shares or {}).items():
        q = _safe_num(qty, 0.0)
        p = _safe_num((prices or {}).get(sym, 0.0), 0.0)
        if q > 1e-12 and p > 0.0:
            mv = q * p
            total += mv
            invested += mv
    return total, invested


def update_tfsa_oos_ledger(
    state,
    snapshot,
    seed_usd=1000.0,
    slip_rate=0.0005,
    sgov_annual_yield=0.04,
    deadband_pct=DEFAULT_DEADBAND_PCT,
):
    """
    Strictly causal, idempotent daily confirmed-close paper ledger for TFSA v3 (H5_DXY40_M60).
      - Uses ONLY snapshot['closedSnapshot'] (confirmed US closed day; never provisional preview).
      - Day 0: initializes cash=seed_usd, queues Day 0 targetWeights for Day 1 OPEN.
      - Day T > last_closed_date:
          1) Accrues SGOV idle-cash yield over calendar gap days.
          2) Executes pending_target_weights (from Day T-1 close) at Day T OPEN with 15% deadband & 0.05% slip.
          3) Marks to market at Day T CLOSE, records history & MDD, queues Day T targetWeights for Day T+1 OPEN.
    Returns True if state['tfsa_oos'] was initialized or stepped forward, False if already up-to-date.
    """
    if not isinstance(state, dict) or not isinstance(snapshot, dict) or not snapshot.get("available"):
        return False
    cs = snapshot.get("closedSnapshot")
    if not isinstance(cs, dict):
        return False
    c_date = str(cs.get("date") or "").strip()[:10]
    opens = cs.get("opens") if isinstance(cs.get("opens"), dict) else {}
    closes = cs.get("closes") if isinstance(cs.get("closes"), dict) else {}
    target_w = cs.get("targetWeights") if isinstance(cs.get("targetWeights"), dict) else {}
    dxy_tight = bool(cs.get("dxyTightening", False))
    if not c_date or not closes:
        return False

    seed = max(1.0, _safe_num(seed_usd, 1000.0))
    slip = max(0.0, _safe_num(slip_rate, 0.0005))
    sgov_y = max(0.0, _safe_num(sgov_annual_yield, 0.04))
    db = max(0.0, _safe_num(deadband_pct, DEFAULT_DEADBAND_PCT)) / 100.0

    ledger = state.get("tfsa_oos")
    if not isinstance(ledger, dict) or not ledger.get("start_date"):
        ledger = {
            "profile": "growth_v3_dxy40",
            "start_date": c_date,
            "last_closed_date": c_date,
            "initial_seed": round(seed, 2),
            "cash": round(seed, 6),
            "shares": {},
            "last_prices": {s: round(_safe_num(closes.get(s), 0.0), 6) for s in TFSA_SYMBOLS if _safe_num(closes.get(s), 0.0) > 0},
            "pending_target_weights": {s: round(_safe_num(target_w.get(s), 0.0), 6) for s in TFSA_SYMBOLS},
            "peak_equity": round(seed, 6),
            "max_drawdown_pct": 0.0,
            "rebalance_count": 0,
            "total_sgov_yield_usd": 0.0,
            "total_slippage_usd": 0.0,
            "dxy_tightening": dxy_tight,
            "trades": [],
            "history": [
                {
                    "date": c_date,
                    "equity": round(seed, 2),
                    "cash": round(seed, 2),
                    "invested_pct": 0.0,
                    "dxy_tight": dxy_tight,
                }
            ],
        }
        state["tfsa_oos"] = ledger
        return True

    last_date = str(ledger.get("last_closed_date") or "")[:10]
    if last_date and c_date <= last_date:
        return False

    cash = _safe_num(ledger.get("cash"), seed)
    shares = {
        str(k): _safe_num(v, 0.0)
        for k, v in (ledger.get("shares") or {}).items()
        if _safe_num(v, 0.0) > 1e-12
    }
    prev_prices = ledger.get("last_prices") if isinstance(ledger.get("last_prices"), dict) else {}
    pending_w = ledger.get("pending_target_weights") if isinstance(ledger.get("pending_target_weights"), dict) else {}

    # 1) Accrue SGOV idle-cash interest across calendar gap days
    gap_days = _date_gap_days(last_date, c_date) if last_date else 0
    if gap_days > 0 and cash > 0.0 and sgov_y > 0.0:
        interest = cash * ((1.0 + sgov_y) ** (gap_days / 365.25) - 1.0)
        cash += interest
        ledger["total_sgov_yield_usd"] = round(_safe_num(ledger.get("total_sgov_yield_usd"), 0.0) + interest, 6)

    # 2) Execute pending_target_weights (known at prev close) at Day T OPEN
    exec_prices = {}
    for s in TFSA_SYMBOLS:
        po = _safe_num(opens.get(s), 0.0)
        pc = _safe_num(closes.get(s), 0.0)
        pp = _safe_num(prev_prices.get(s), 0.0)
        exec_prices[s] = po if po > 0 else (pc if pc > 0 else pp)

    eq_open, _ = _mark_tfsa_holdings(cash, shares, exec_prices)
    cur_w = {}
    for s in TFSA_SYMBOLS:
        q = shares.get(s, 0.0)
        px = exec_prices.get(s, 0.0)
        cur_w[s] = (q * px / eq_open) if (eq_open > 1e-9 and px > 0) else 0.0

    # Deadband gate: full BUY/SELL always triggers; partial rebalance < deadband holds
    sells = []
    buys = []
    for s in TFSA_SYMBOLS:
        px = exec_prices.get(s, 0.0)
        if px <= 0.0:
            continue
        cw = cur_w.get(s, 0.0)
        tw = max(0.0, _safe_num(pending_w.get(s), 0.0))
        flipped = (cw <= 1e-6 and tw > 1e-6) or (cw > 1e-6 and tw <= 1e-6)
        if not flipped and abs(tw - cw) < db:
            continue
        target_val = eq_open * tw
        cur_val = shares.get(s, 0.0) * px
        delta_val = target_val - cur_val
        if delta_val < -1e-6:
            sells.append((s, px, tw, cur_val, target_val))
        elif delta_val > 1e-6:
            buys.append((s, px, tw, cur_val, target_val))

    trades = ledger.setdefault("trades", [])
    if not isinstance(trades, list):
        trades = []
        ledger["trades"] = trades
    total_slip = _safe_num(ledger.get("total_slippage_usd"), 0.0)
    did_rebal = False

    # Sells first so cash is available for buys
    for s, px, tw, cur_val, target_val in sells:
        if tw <= 1e-6:
            sell_qty = shares.get(s, 0.0)
        else:
            sell_qty = min(shares.get(s, 0.0), max(0.0, (cur_val - target_val) / px))
        if sell_qty <= 1e-12:
            continue
        fill_px = px * (1.0 - slip)
        proceeds = sell_qty * fill_px
        total_slip += sell_qty * px * slip
        cash += proceeds
        rem_qty = shares.get(s, 0.0) - sell_qty
        if rem_qty <= 1e-12 or tw <= 1e-6:
            shares.pop(s, None)
        else:
            shares[s] = rem_qty
        did_rebal = True
        trades.append({
            "date": c_date,
            "symbol": s,
            "action": "SELL_ALL" if tw <= 1e-6 else "TRIM",
            "qty": round(sell_qty, 6),
            "price": round(fill_px, 4),
            "usd": round(proceeds, 2),
            "target_pct": round(tw * 100.0, 1),
        })

    for s, px, tw, cur_val, target_val in buys:
        need_usd = max(0.0, target_val - cur_val)
        spend_usd = min(cash, need_usd)
        if spend_usd <= 1e-6:
            continue
        fill_px = px * (1.0 + slip)
        buy_qty = spend_usd / fill_px
        total_slip += buy_qty * px * slip
        cash -= spend_usd
        shares[s] = shares.get(s, 0.0) + buy_qty
        did_rebal = True
        trades.append({
            "date": c_date,
            "symbol": s,
            "action": "BUY" if cur_val <= 1e-6 else "ADD",
            "qty": round(buy_qty, 6),
            "price": round(fill_px, 4),
            "usd": round(spend_usd, 2),
            "target_pct": round(tw * 100.0, 1),
        })

    if did_rebal:
        ledger["rebalance_count"] = int(ledger.get("rebalance_count", 0) or 0) + 1
    if len(trades) > 100:
        del trades[:-100]

    # 3) Mark-to-market at Day T CLOSE
    close_prices = {}
    for s in TFSA_SYMBOLS:
        pc = _safe_num(closes.get(s), 0.0)
        close_prices[s] = pc if pc > 0 else exec_prices.get(s, 0.0)
    eq_close, inv_close = _mark_tfsa_holdings(cash, shares, close_prices)
    peak = max(_safe_num(ledger.get("peak_equity"), seed), eq_close)
    dd_pct = ((peak - eq_close) / peak * 100.0) if peak > 0 else 0.0
    mdd_pct = max(_safe_num(ledger.get("max_drawdown_pct"), 0.0), dd_pct)

    ledger["last_closed_date"] = c_date
    ledger["cash"] = round(cash, 6)
    ledger["shares"] = {k: round(v, 8) for k, v in shares.items() if v > 1e-12}
    ledger["last_prices"] = {k: round(v, 6) for k, v in close_prices.items() if v > 0}
    ledger["pending_target_weights"] = {s: round(_safe_num(target_w.get(s), 0.0), 6) for s in TFSA_SYMBOLS}
    ledger["peak_equity"] = round(peak, 6)
    ledger["max_drawdown_pct"] = round(mdd_pct, 4)
    ledger["total_slippage_usd"] = round(total_slip, 6)
    ledger["dxy_tightening"] = dxy_tight

    hist = ledger.setdefault("history", [])
    if not isinstance(hist, list):
        hist = []
        ledger["history"] = hist
    pt = {
        "date": c_date,
        "equity": round(eq_close, 2),
        "cash": round(cash, 2),
        "invested_pct": round((inv_close / eq_close * 100.0) if eq_close > 0 else 0.0, 1),
        "dxy_tight": dxy_tight,
    }
    if hist and isinstance(hist[-1], dict) and hist[-1].get("date") == c_date:
        hist[-1] = pt
    else:
        hist.append(pt)
    if len(hist) > 1500:
        del hist[:-1500]
    return True


def update_unified_oos_ledger(
    state,
    btc_equity,
    tfsa_equity,
    date_str,
    initial_seed=1000.0,
    deadband=0.10,
    transfer_fee=0.0020,
):
    """
    Strictly causal, idempotent 50:50 Unified (BTC v3 + TFSA v3) forward-OOS paper ledger.
    Applies 1-day lagged 10% drift-band rebalancing with 0.20% transfer friction.
    """
    if not isinstance(state, dict):
        return False
    be = _safe_num(btc_equity, 0.0)
    te = _safe_num(tfsa_equity, 0.0)
    d_str = str(date_str or "").strip()[:10]
    if be <= 0.0 or te <= 0.0 or not d_str:
        return False

    seed = max(1.0, _safe_num(initial_seed, 1000.0))
    db = max(0.0, _safe_num(deadband, 0.10))
    tfee = max(0.0, _safe_num(transfer_fee, 0.0020))

    u = state.get("unified_50_50_oos")
    if not isinstance(u, dict) or not u.get("start_date"):
        u = {
            "start_date": d_str,
            "last_date": d_str,
            "initial_seed": round(seed, 2),
            "btc_sleeve_usd": round(seed * 0.5, 6),
            "tfsa_sleeve_usd": round(seed * 0.5, 6),
            "prev_btc_ref_eq": round(be, 6),
            "prev_tfsa_ref_eq": round(te, 6),
            "prev_btc_weight": 0.5,
            "peak_equity": round(seed, 6),
            "max_drawdown_pct": 0.0,
            "rebalance_count": 0,
            "total_transfer_fee_usd": 0.0,
            "history": [
                {
                    "date": d_str,
                    "equity": round(seed, 2),
                    "btc_weight_pct": 50.0,
                    "btc_sleeve_usd": round(seed * 0.5, 2),
                    "tfsa_sleeve_usd": round(seed * 0.5, 2),
                }
            ],
        }
        state["unified_50_50_oos"] = u
        return True

    last_d = str(u.get("last_date") or "")[:10]
    if last_d and d_str <= last_d:
        return False

    prev_be = _safe_num(u.get("prev_btc_ref_eq"), be)
    prev_te = _safe_num(u.get("prev_tfsa_ref_eq"), te)
    val_b = _safe_num(u.get("btc_sleeve_usd"), seed * 0.5) * ((be / prev_be) if prev_be > 0 else 1.0)
    val_t = _safe_num(u.get("tfsa_sleeve_usd"), seed * 0.5) * ((te / prev_te) if prev_te > 0 else 1.0)
    tot = val_b + val_t
    cur_wb = (val_b / tot) if tot > 0 else 0.5
    prev_wb = _safe_num(u.get("prev_btc_weight"), 0.5)

    # Strictly lagged 10% drift rebalance trigger (uses prev_btc_weight from prior date)
    if tot > 0 and abs(0.5 - prev_wb) >= db:
        shift_usd = abs(0.5 - cur_wb) * tot
        fee = shift_usd * tfee
        tot_after = max(0.0, tot - fee)
        val_b = tot_after * 0.5
        val_t = tot_after * 0.5
        tot = tot_after
        cur_wb = 0.5
        u["rebalance_count"] = int(u.get("rebalance_count", 0) or 0) + 1
        u["total_transfer_fee_usd"] = round(_safe_num(u.get("total_transfer_fee_usd"), 0.0) + fee, 6)

    peak = max(_safe_num(u.get("peak_equity"), seed), tot)
    dd_pct = ((peak - tot) / peak * 100.0) if peak > 0 else 0.0
    mdd_pct = max(_safe_num(u.get("max_drawdown_pct"), 0.0), dd_pct)

    u["last_date"] = d_str
    u["btc_sleeve_usd"] = round(val_b, 6)
    u["tfsa_sleeve_usd"] = round(val_t, 6)
    u["prev_btc_ref_eq"] = round(be, 6)
    u["prev_tfsa_ref_eq"] = round(te, 6)
    u["prev_btc_weight"] = round(cur_wb, 6)
    u["peak_equity"] = round(peak, 6)
    u["max_drawdown_pct"] = round(mdd_pct, 4)

    hist = u.setdefault("history", [])
    if not isinstance(hist, list):
        hist = []
        u["history"] = hist
    pt = {
        "date": d_str,
        "equity": round(tot, 2),
        "btc_weight_pct": round(cur_wb * 100.0, 1),
        "btc_sleeve_usd": round(val_b, 2),
        "tfsa_sleeve_usd": round(val_t, 2),
    }
    if hist and isinstance(hist[-1], dict) and hist[-1].get("date") == d_str:
        hist[-1] = pt
    else:
        hist.append(pt)
    if len(hist) > 1500:
        del hist[:-1500]
    return True


def sync_tfsa_and_unified_oos_state(config, state, snapshot=None, current_btc_price=None):
    """
    Idempotently book the latest confirmed closed US trading day into state['tfsa_oos']
    and step state['unified_50_50_oos'] forward. Never raises.
    Returns (updated_bool, snapshot_or_none).
    """
    try:
        seed_val = _safe_num((config or {}).get("tfsa_seed_usd", 1000.0), 1000.0)
        snap = snapshot if snapshot is not None else get_tfsa_live_snapshot(seed_usd=seed_val)
        if not isinstance(snap, dict) or not snap.get("available"):
            return False, snap
        updated_tfsa = update_tfsa_oos_ledger(state, snap, seed_usd=seed_val)
        ledger = state.get("tfsa_oos") if isinstance(state.get("tfsa_oos"), dict) else None
        if not ledger:
            return updated_tfsa, snap

        # Compute current BTC paper account equity for 50:50 unified sleeve synchronization
        import paper_trader
        btc_p = _safe_num(current_btc_price, 0.0)
        if btc_p <= 0.0:
            hist_btc = state.get("oos_equity_history") if isinstance(state.get("oos_equity_history"), list) else []
            if hist_btc and isinstance(hist_btc[-1], dict):
                btc_p = _safe_num(hist_btc[-1].get("btc_price"), 0.0)
            if btc_p <= 0.0:
                btc_p = _safe_num(paper_trader.fetch_binance_ticker_price(), 0.0)
        btc_eq = paper_trader.compute_account_equity(state, btc_p if btc_p > 0 else None)
        tfsa_eq, _ = _mark_tfsa_holdings(ledger.get("cash", 0.0), ledger.get("shares"), ledger.get("last_prices"))
        book_date = str(ledger.get("last_closed_date") or "")[:10]
        updated_uni = update_unified_oos_ledger(state, btc_eq, tfsa_eq, book_date, initial_seed=seed_val)
        return bool(updated_tfsa or updated_uni), snap
    except Exception:
        return False, snapshot


def compute_tfsa_and_unified_oos_scorecard(config, state, snapshot=None, current_btc_price=None):
    """
    Read-only live mark-to-market scorecard for TFSA v3 and 50:50 Unified OOS paper ledgers.
    Does NOT mutate state.
    """
    out = {"tfsa_oos": None, "unified_50_50_oos": None}
    if not isinstance(state, dict):
        return out

    live_prices = {}
    if isinstance(snapshot, dict) and snapshot.get("available"):
        for a in (snapshot.get("assets") or []):
            if isinstance(a, dict) and a.get("symbol") and _safe_num(a.get("price"), 0.0) > 0:
                live_prices[a["symbol"]] = _safe_num(a["price"], 0.0)

    ledger = state.get("tfsa_oos") if isinstance(state.get("tfsa_oos"), dict) else None
    tfsa_live_eq = None
    if ledger and ledger.get("start_date"):
        seed = max(1.0, _safe_num(ledger.get("initial_seed"), 1000.0))
        cash = _safe_num(ledger.get("cash"), seed)
        shares = ledger.get("shares") if isinstance(ledger.get("shares"), dict) else {}
        saved_px = ledger.get("last_prices") if isinstance(ledger.get("last_prices"), dict) else {}
        mark_px = dict(saved_px)
        mark_px.update(live_prices)
        cur_eq, inv_val = _mark_tfsa_holdings(cash, shares, mark_px)
        tfsa_live_eq = cur_eq
        ret_pct = ((cur_eq / seed) - 1.0) * 100.0
        peak = max(_safe_num(ledger.get("peak_equity"), seed), cur_eq)
        live_dd = ((peak - cur_eq) / peak * 100.0) if peak > 0 else 0.0
        mdd_pct = max(_safe_num(ledger.get("max_drawdown_pct"), 0.0), live_dd)
        hist = ledger.get("history") if isinstance(ledger.get("history"), list) else []
        start_d = str(ledger.get("start_date"))[:10]
        today_et = datetime.now(ET_TZ).strftime("%Y-%m-%d")
        days_el = _date_gap_days(start_d, today_et)
        inv_pct = (inv_val / cur_eq * 100.0) if cur_eq > 0 else 0.0
        rebal_cnt = int(ledger.get("rebalance_count", 0) or 0)
        holdings = {}
        for s, q in shares.items():
            qf = _safe_num(q, 0.0)
            px = _safe_num(mark_px.get(s), 0.0)
            if qf > 1e-12 and px > 0 and cur_eq > 0:
                holdings[s] = {"qty": round(qf, 4), "usd": round(qf * px, 2), "weight_pct": round(qf * px / cur_eq * 100.0, 1)}
        out["tfsa_oos"] = {
            "profile": str(ledger.get("profile") or "growth_v3_dxy40"),
            "start_date": start_d,
            "last_closed_date": str(ledger.get("last_closed_date") or start_d)[:10],
            "days_elapsed": int(days_el),
            "history_days": len(hist),
            "initial_equity": round(seed, 2),
            "current_equity": round(cur_eq, 2),
            "return_pct": round(ret_pct, 2),
            "mdd_pct": round(mdd_pct, 2),
            "invested_pct": round(inv_pct, 1),
            "cash_sgov_pct": round(max(0.0, 100.0 - inv_pct), 1),
            "rebalance_count": rebal_cnt,
            "total_sgov_yield_usd": round(_safe_num(ledger.get("total_sgov_yield_usd"), 0.0), 2),
            "dxy_tightening": bool(ledger.get("dxy_tightening", False)),
            "holdings": holdings,
            "pending_target_weights": ledger.get("pending_target_weights") or {},
            "sample_status": (
                f"초기 미관측 OOS 누적 중 ({len(hist)}영업일 · {rebal_cnt}회 리밸)"
                if len(hist) < 60 else
                f"실시간 미관측 OOS 누적 중 ({len(hist)}영업일 · {rebal_cnt}회 리밸)"
            ),
        }

    u = state.get("unified_50_50_oos") if isinstance(state.get("unified_50_50_oos"), dict) else None
    if u and u.get("start_date"):
        seed_u = max(1.0, _safe_num(u.get("initial_seed"), 1000.0))
        val_b = _safe_num(u.get("btc_sleeve_usd"), seed_u * 0.5)
        val_t = _safe_num(u.get("tfsa_sleeve_usd"), seed_u * 0.5)
        prev_be = _safe_num(u.get("prev_btc_ref_eq"), 0.0)
        prev_te = _safe_num(u.get("prev_tfsa_ref_eq"), 0.0)
        try:
            import paper_trader
            btc_live_eq = paper_trader.compute_account_equity(
                state,
                _safe_num(current_btc_price, 0.0) if _safe_num(current_btc_price, 0.0) > 0 else None,
            )
            if prev_be > 0 and btc_live_eq > 0:
                val_b = val_b * (btc_live_eq / prev_be)
        except Exception:
            pass
        if prev_te > 0 and tfsa_live_eq is not None and tfsa_live_eq > 0:
            val_t = val_t * (tfsa_live_eq / prev_te)

        tot_u = val_b + val_t
        ret_u = ((tot_u / seed_u) - 1.0) * 100.0
        peak_u = max(_safe_num(u.get("peak_equity"), seed_u), tot_u)
        dd_u = ((peak_u - tot_u) / peak_u * 100.0) if peak_u > 0 else 0.0
        mdd_u = max(_safe_num(u.get("max_drawdown_pct"), 0.0), dd_u)
        wb_pct = (val_b / tot_u * 100.0) if tot_u > 0 else 50.0
        wt_pct = max(0.0, 100.0 - wb_pct)
        drift_pct = abs(wb_pct - 50.0)
        hist_u = u.get("history") if isinstance(u.get("history"), list) else []
        start_u = str(u.get("start_date"))[:10]
        today_et = datetime.now(ET_TZ).strftime("%Y-%m-%d")
        out["unified_50_50_oos"] = {
            "start_date": start_u,
            "last_date": str(u.get("last_date") or start_u)[:10],
            "days_elapsed": int(_date_gap_days(start_u, today_et)),
            "history_days": len(hist_u),
            "initial_equity": round(seed_u, 2),
            "current_equity": round(tot_u, 2),
            "return_pct": round(ret_u, 2),
            "mdd_pct": round(mdd_u, 2),
            "btc_weight_pct": round(wb_pct, 1),
            "tfsa_weight_pct": round(wt_pct, 1),
            "drift_pct": round(drift_pct, 1),
            "needs_rebalance": bool(drift_pct >= 10.0),
            "rebalance_count": int(u.get("rebalance_count", 0) or 0),
        }

    return out


def format_tfsa_unified_oos_telegram_block(config, state, snapshot=None, current_btc_price=None):
    """Compact Telegram HTML section appended to /oos command showing TFSA v3 and 50:50 Unified live OOS."""
    snap = snapshot
    if snap is None and isinstance(state, dict) and isinstance(state.get("tfsa_oos"), dict):
        try:
            snap = get_tfsa_live_snapshot(seed_usd=_safe_num((config or {}).get("tfsa_seed_usd", 1000.0), 1000.0))
        except Exception:
            snap = None
    sc = compute_tfsa_and_unified_oos_scorecard(config, state, snapshot=snap, current_btc_price=current_btc_price)
    t_oos = sc.get("tfsa_oos")
    u_oos = sc.get("unified_50_50_oos")
    if not t_oos and not u_oos:
        return "\n\n<b>🏦 [TFSA v3 · 50:50 통합 OOS]</b>\n• 미국 장마감 확정 후 자동 누적 시작 예정"

    lines = ["\n\n<b>🏦 [TFSA v3 · 50:50 통합 실시간 OOS]</b>"]
    if t_oos:
        dxy_s = "⚠️긴축60%" if t_oos["dxy_tightening"] else "🟢정상"
        lines.append(
            f"• <b>TFSA v3 ({t_oos['start_date']}~ · {t_oos['history_days']}일):</b> "
            f"<b>{t_oos['return_pct']:+.2f}%</b> (${t_oos['current_equity']:,.2f} · MDD -{t_oos['mdd_pct']:.2f}%)"
        )
        lines.append(
            f"  └ 투자 {t_oos['invested_pct']:.0f}% / SGOV {t_oos['cash_sgov_pct']:.0f}% "
            f"(이자 +${t_oos['total_sgov_yield_usd']:.2f} · 리밸 {t_oos['rebalance_count']}회 · DXY {dxy_s})"
        )
    if u_oos:
        rb_tag = "⚡리밸런싱 필요(≥10%)" if u_oos["needs_rebalance"] else "⚪밴드 이내"
        lines.append(
            f"• <b>⚖️ 50:50 통합 ({u_oos['start_date']}~):</b> "
            f"<b>{u_oos['return_pct']:+.2f}%</b> (${u_oos['current_equity']:,.2f} · MDD -{u_oos['mdd_pct']:.2f}%)"
        )
        lines.append(
            f"  └ 현재 비중 BTC {u_oos['btc_weight_pct']:.1f}% : TFSA {u_oos['tfsa_weight_pct']:.1f}% "
            f"(괴리 {u_oos['drift_pct']:.1f}%p · {rb_tag})"
        )
    return "\n".join(lines)
