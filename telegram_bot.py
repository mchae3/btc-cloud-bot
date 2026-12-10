"""
Telegram Bot Daemon for BTC Quant Lab Paper Trading (Model C: 40/40 Hybrid)
Runs in background, handles commands, reliably triggers daily close evaluation after UTC 00:00:10
with catch-up recovery, and checks real-time 40d/200d SMA touch alerts every 30 seconds.
"""
import json
import signal
import time
import urllib.request
from datetime import datetime, timezone
from pathlib import Path
from zoneinfo import ZoneInfo

from paper_trader import (
    CONFIG_PATH,
    STATE_PATH,
    _get_ssl_context,
    _pick_positive_price,
    _required_daily_limit,
    _safe_float,
    _safe_int,
    _strategy_display_name,
    apply_strategy_preset,
    check_dip_alert,
    check_sma_touch_alert,
    compute_live_signal_snapshot,
    describe_position_action,
    evaluate_signal_and_step,
    fetch_binance_24h_ticker,
    fetch_binance_daily_candles,
    fetch_binance_ticker_price,
    get_current_status_text,
    get_dip_status_text,
    get_oos_status_text,
    get_touch_status_text,
    load_config,
    load_state,
    partition_daily_candles,
    save_state,
    send_telegram_message,
    summarize_dip_ledger,
    sync_state_from_cloud,
)

BASE_DIR = Path(__file__).resolve().parent
TORONTO_TZ = ZoneInfo("America/Toronto")


def get_telegram_updates(token, offset=None):
    if not token:
        return []
    url = f"https://api.telegram.org/bot{token}/getUpdates?timeout=10"
    if offset is not None:
        url += f"&offset={offset}"
    req = urllib.request.Request(url, headers={"User-Agent": "Mozilla/5.0"})
    ctx = _get_ssl_context()
    try:
        with urllib.request.urlopen(req, timeout=15, context=ctx) as resp:
            data = json.loads(resp.read().decode("utf-8"))
            if data.get("ok"):
                return data.get("result", [])
    except Exception:
        pass
    return []


def should_run_daily_evaluation(now_utc, last_evaluated_candle_ms, buffer_sec=10):
    """Return True if yesterday's UTC daily candle has closed (+buffer) and hasn't been evaluated yet."""
    if now_utc.tzinfo is None:
        now_utc = now_utc.replace(tzinfo=timezone.utc)
    day_start = datetime(now_utc.year, now_utc.month, now_utc.day, tzinfo=timezone.utc)
    elapsed_sec = (now_utc - day_start).total_seconds()
    expected_closed_ms = int(day_start.timestamp() * 1000) - 86_400_000
    return elapsed_sec >= buffer_sec and int(last_evaluated_candle_ms or 0) < expected_closed_ms


def parse_bot_command(text):
    """Parse Telegram command token, stripping optional @BotName suffix cleanly."""
    parts = (text or "").strip().split()
    if not parts:
        return "", []
    raw_cmd = parts[0]
    if raw_cmd.startswith("/"):
        cmd = raw_cmd.split("@", 1)[0].lower()
    else:
        cmd = raw_cmd
    return cmd, parts[1:]


def format_trades_report_text(config, state):
    """Render both Model C daily trades and 2h short-dip mock ledger for /trades."""
    trades = state.get("trades", []) or []
    dip_trades = state.get("dip_trades", []) or []
    open_dip = state.get("open_dip")
    sections = []

    if not trades:
        sections.append("<b>📜 [모델 C 일봉 추세 내역]</b>\n• 아직 체결된 모의 매매 내역이 없습니다.")
    else:
        lines = ["<b>📜 [모델 C 일봉 추세 내역 (최신순)]</b>"]
        for t in reversed(trades[-5:]):
            if not isinstance(t, dict):
                continue
            raw_pnl = t.get("pnl_pct")
            pnl_str = f" | PnL {_safe_float(raw_pnl, 0.0):+.2f}%" if raw_pnl is not None and raw_pnl != "" else ""
            price_val = _safe_float(t.get("price", 0.0), 0.0)
            lines.append(
                f"• {t.get('time', '-')}: <b>{t.get('action', '-')}</b> @ ${price_val:,.2f}{pnl_str} ({t.get('reason', '')})"
            )
        sections.append("\n".join(lines))

    summary = summarize_dip_ledger(config, state)
    hold_h = max(1, _safe_int(config.get("dip_alert_hold_bars", 24), 24)) * 5 / 60.0
    dip_lines = [f"<b>⚡ [{hold_h:g}시간 단타 모의 원장]</b>"]
    if isinstance(open_dip, dict):
        entry_ref = _pick_positive_price(open_dip.get("entry_ref_price"), open_dip.get("entry_fill"))
        ex_ms = _safe_int(open_dip.get("exit_open_ms", 0), 0)
        ex_str = datetime.fromtimestamp(ex_ms / 1000.0, tz=timezone.utc).strftime('%H:%M UTC') if ex_ms > 0 else "시간 미정"
        dip_lines.append(f"• ⏳ <b>진행 중:</b> 진입 기준가 ${entry_ref:,.2f} (예정 청산 {ex_str})")
    if not dip_trades and not isinstance(open_dip, dict):
        dip_lines.append(f"• 아직 체결된 {hold_h:g}시간 단타 기록이 없습니다.")
    else:
        dip_lines.append(
            f"• 누적: {summary['closed_count']}회 청산 ({summary['wins']}승 {summary['losses']}패 · "
            f"승률 {summary['win_rate_pct']:.1f}%) · 승계 {summary['promoted_count']}회 · "
            f"수익률 <b>{summary['total_ret_pct']:+.2f}%</b>"
        )
        for d in reversed(dip_trades[-5:]):
            if not isinstance(d, dict):
                continue
            pnl_v = _safe_float(d.get("pnl", 0.0), 0.0)
            pnl_p = _safe_float(d.get("pnl_pct", 0.0), 0.0)
            en_p = _safe_float(d.get("entry_ref_price", d.get("entry_price", 0.0)), 0.0)
            ex_p = _safe_float(d.get("exit_ref_price", d.get("exit_price", 0.0)), 0.0)
            tag = "🔁 승계" if d.get("status") == "PROMOTED_TO_TREND" else ("🟢 익절" if pnl_v > 0 else "🔴 손절/청산")
            dip_lines.append(
                f"• {d.get('exit_time', d.get('entry_time', ''))}: {tag} "
                f"<b>{pnl_p:+.2f}%</b> "
                f"(${en_p:,.0f} → ${ex_p:,.0f})"
            )
    sections.append("\n".join(dip_lines))
    return "\n\n".join(sections)


def format_toronto_morning_preview(config, state):
    now_toronto = datetime.now(TORONTO_TZ)
    candles = fetch_binance_daily_candles(limit=_required_daily_limit(config))
    closed, forming = partition_daily_candles(candles)
    if not closed:
        return "⚠️ 바이낸스 시세 조회 실패"

    prev_pos = state.get("position", "CASH")
    try:
        snap = compute_live_signal_snapshot(closed, config, prev_pos=prev_pos, prev_state=state)
    except ValueError as e:
        return f"⚠️ {e}"

    ticker = fetch_binance_24h_ticker()
    cur_p = _pick_positive_price(
        ticker.get("price") if isinstance(ticker, dict) else None,
        fetch_binance_ticker_price(),
        forming[-1].get("close") if forming else None,
        snap["last_close"],
    )
    chg_24h = _safe_float(ticker.get("change_24h_pct", 0.0), 0.0) if isinstance(ticker, dict) else 0.0

    sma = snap["active_sma"]
    sma_len = snap["active_sma_len"]
    diff_active = (cur_p / sma - 1.0) * 100.0
    badge, action_guide, cur_equity, total_ret, vol_mark = describe_position_action(state, snap, cur_p)

    tfsa_block = ""
    if bool(config.get("tfsa_alert_enabled", False)):
        try:
            import tfsa_portfolio
            tfsa_block = tfsa_portfolio.format_tfsa_morning_line(
                state=state, config=config, current_btc_price=cur_p
            )
        except Exception:
            tfsa_block = ""

    return f"""<b>{badge} 아침 브리핑 ({now_toronto.strftime('%m/%d %H:%M %Z')})</b>
• <b>행동:</b> {action_guide}
• <b>현재가:</b> ${cur_p:,.0f} (24h <b>{chg_24h:+.2f}%</b> · {sma_len}일선 <b>{diff_active:+.2f}%</b>)
• <b>거래량/장세:</b> {vol_mark} {snap['vol_ratio']:.2f}배(기준 {snap['vol_mult']}배) · {snap['regime_label']}
• <b>잔고:</b> ${cur_equity:,.0f} (<b>{total_ret:+.2f}%</b>){tfsa_block}"""


def dispatch_command(text, config, state, state_path=STATE_PATH, config_path=CONFIG_PATH):
    """Handle one Telegram user command safely and return (reply_text_or_None, state)."""
    cmd, args = parse_bot_command(text)
    if not cmd:
        return None, state

    try:
        if cmd in ("/start", "/help", "도움말"):
            lb_h = _safe_int(config.get("dip_alert_lookback_bars", 24), 24) * 5 / 60.0
            dp = _safe_float(config.get("dip_alert_drop_pct", 4.5), 4.5)
            vm = _safe_float(config.get("dip_alert_vol_mult", 2.5), 2.5)
            bear_note = "·약세전용" if bool(config.get("dip_alert_bear_only", False)) else ""
            return (
                f"<b>👋 안녕하세요! BTC Quant Lab 봇입니다. (토론토 EST/EDT 기준)</b>\n\n"
                f"<b>🔥 활성 전략: {_strategy_display_name(config)}</b>\n"
                f"<b>⚡ 급락 단타 기준: {lb_h:g}h -{dp:g}% · 거래량 {vm:g}x{bear_note}</b>\n\n"
                "<b>📌 사용 가능한 명령어:</b>\n"
                "• <code>/status</code> 또는 <code>/상태</code>: 실시간 시세, 40일/200일선, 거래량 배수, 모의잔고 조회\n"
                "• <code>/tfsa</code> 또는 <code>/etf</code>: 🏦 TFSA 멀티ETF(SOXL·TQQQ·GLD·SGOV) 실시간 권장 비중 조회\n"
                "• <code>/touch</code> 또는 <code>/터치</code>: 40일선 / 200일선까지 남은 거리 및 감시 현황\n"
                "• <code>/dip</code> 또는 <code>/급락</code>: ⚡ 현금대기 전용 급락 감시 현황 조회\n"
                "• <code>/briefing</code> 또는 <code>/아침</code>: 🌅 토론토 모닝 브리핑 즉시 미리보기\n"
                "• <code>/mode dip</code> / <code>/mode touch</code> / <code>/mode all</code>: 알림 모드 전환\n"
                "• <code>/v3</code> / <code>/v3_airbag</code> / <code>/v2</code> / <code>/v2_2h</code> / <code>/v1</code>: 전략 프리셋 전환 (v3 듀얼커널 권장 / v3 에어백 / v2 / v1)\n"
                "• <code>/check</code>: 바이낸스 일봉 즉시 재계산 및 신호 확인\n"
                "• <code>/trades</code>: 최근 체결 내역 조회\n"
                "• <code>/oos</code> 또는 <code>/성과</code>: 🧪 실시간 미관측 OOS 점수판 (BTC 보유 대비 알파)\n"
                "• <code>/help</code>: 도움말"
            ), state

        if cmd in ("/tfsa", "/etf", "/포트폴리오", "tfsa", "포트폴리오"):
            import tfsa_portfolio
            seed_val = _safe_float(args[0], 1000.0) if args else _safe_float(config.get("tfsa_seed_usd", 1000.0), 1000.0)
            if seed_val <= 0:
                seed_val = 1000.0
            return tfsa_portfolio.format_tfsa_telegram_report(seed_usd=seed_val, state=state, config=config), state

        if cmd in ("/v3", "/v3_airbag", "/v2", "/v2_2h", "/v1"):
            preset_key = cmd.lstrip("/")
            label = apply_strategy_preset(config, preset_key)
            save_state(config, state_path=config_path)
            return (
                f"<b>✅ [전략 프리셋 전환 완료]</b>\n"
                f"• <b>적용 프리셋:</b> {label}\n"
                f"• <b>활성 전략:</b> {_strategy_display_name(config)}"
            ), state

        if cmd in ("/briefing", "/아침", "브리핑", "아침"):
            return format_toronto_morning_preview(config, state), state

        if cmd in ("/status", "/상태", "상태"):
            return get_current_status_text(config, state), state

        if cmd in ("/touch", "/터치", "터치"):
            return get_touch_status_text(config), state

        if cmd in ("/dip", "/급락", "급락"):
            return get_dip_status_text(config, state), state

        if cmd in ("/mode", "/모드"):
            sub = args[0].lower() if args else ""
            cloud_note = (
                "\n\n<i>※ 참고: 현재 클라우드 봇 주력(cloud_bot_primary=true) 상태이므로 이 설정은 로컬 데몬에만 적용됩니다.</i>"
                if bool(config.get("cloud_bot_primary", True)) else ""
            )
            if sub in ("dip", "급락"):
                config["enable_daily_report"] = False
                config["touch_alert_enabled"] = False
                config["dip_alert_enabled"] = True
                config["dip_alert_cash_only"] = True
                save_state(config, state_path=config_path)
                return (
                    "<b>⚡ [설정 완료] 현금대기 중 급락 알림 전용 모드</b>\n\n"
                    "모델 C 일일 브리핑·이평선 터치 알림은 끄고, <b>현금(CASH) 대기 상태일 때 2시간 -4.5%(거래량 2.5배) 급락 반등 조건이 뜨면 즉시 알림</b>을 보냅니다!"
                    + cloud_note
                ), state
            if sub in ("touch", "터치"):
                config["enable_daily_report"] = False
                config["touch_alert_enabled"] = True
                config["dip_alert_enabled"] = True
                config["dip_alert_cash_only"] = True
                save_state(config, state_path=config_path)
                return (
                    "<b>🔕 [설정 완료] 닿을 때만 알림 모드</b>\n\n"
                    "정기 브리핑은 끄고, <b>40/200일선 터치 및 현금대기 2시간 -4.5%(거래량 2.5배) 급락 시에만</b> 즉시 알림을 발송합니다!"
                    + cloud_note
                ), state
            if sub in ("all", "전체"):
                config["enable_daily_report"] = True
                config["touch_alert_enabled"] = True
                config["dip_alert_enabled"] = True
                config["dip_alert_cash_only"] = True
                save_state(config, state_path=config_path)
                return (
                    "<b>🔔 [설정 완료] 전체 알림 모드</b>\n\n"
                    "일봉 마감 브리핑, <b>40/200일선 실시간 터치</b>, 그리고 <b>현금대기 2시간 -4.5%(거래량 2.5배) 급락 알림</b>을 모두 받습니다."
                    + cloud_note
                ), state
            if not config.get("enable_daily_report", True) and not config.get("touch_alert_enabled", True) and config.get("dip_alert_enabled", True):
                mode_cur = "현금대기 급락 알림 전용"
            elif not config.get("enable_daily_report", True):
                mode_cur = "닿을 때만 알림 (+현금대기 급락)"
            else:
                mode_cur = "전체 알림(브리핑 포함)"
            return (
                f"현재 모드: <b>{mode_cur}</b>\n"
                "• <code>/mode dip</code>: 현금대기 2시간 -4.5%(거래량 2.5x) 급락 알림 전용\n"
                "• <code>/mode touch</code>: 이평선 터치 + 급락 알림\n"
                "• <code>/mode all</code>: 전체 알림(브리핑 포함)"
            ), state

        if cmd in ("/check", "/확인", "확인"):
            state, _ = evaluate_signal_and_step(config, state, manual_check=True, state_path=state_path)
            return "<b>✅ 신호 계산 완료:</b>\n" + get_current_status_text(config, state), state

        if cmd in ("/trades", "/내역"):
            return format_trades_report_text(config, state), state

        if cmd in ("/oos", "/성과", "성과"):
            return get_oos_status_text(config, state), state

        return None, state
    except Exception as e:
        print(f"Command dispatch error ({cmd}): {e}")
        return "⚠️ 명령 처리 중 일시적인 오류가 발생했습니다. 잠시 후 다시 시도해 주세요.", state


def check_scheduled_reports(config, state, now_tor=None, state_path=STATE_PATH):
    """
    Autonomous 24/7 scheduled push reports (active ONLY when cloud_bot_primary is False, e.g. on GCP VM):
      1) Daily 09:00 America/Toronto Morning Briefing (BTC v3 + TFSA v3 2-line summary)
      2) Weekday 15:50 America/Toronto TFSA Multi-ETF v3 close check alert
    Uses the same idempotency state keys as cloud_bot.py so reports never duplicate across restarts.
    """
    result = {"morning_sent": False, "tfsa_sent": False}
    if bool(config.get("cloud_bot_primary", True)):
        return result

    token = str(config.get("bot_token", "")).strip()
    chat_id = str(config.get("chat_id", "")).strip()
    if not token or not chat_id:
        return result

    dt_tor = now_tor if now_tor is not None else datetime.now(TORONTO_TZ)
    today_str = dt_tor.strftime("%Y-%m-%d")

    # 1. Daily 09:00 America/Toronto Morning Briefing
    if bool(config.get("enable_daily_report", True)) and dt_tor.hour >= 9:
        if state.get("last_morning_report_date") != today_str:
            try:
                msg = format_toronto_morning_preview(config, state)
                if send_telegram_message(token, chat_id, msg):
                    state["last_morning_report_date"] = today_str
                    save_state(state, state_path)
                    result["morning_sent"] = True
                    print(f"[{dt_tor.strftime('%Y-%m-%d %H:%M:%S %Z')}] Sent Toronto Morning Briefing ({today_str}).")
            except Exception as exc:
                print(f"Scheduled morning briefing error: {exc}")

    # 2. Weekday 15:50 America/Toronto TFSA Multi-ETF close check alert
    is_weekday = dt_tor.weekday() < 5
    is_tfsa_time = (dt_tor.hour > 15) or (dt_tor.hour == 15 and dt_tor.minute >= 50)
    if bool(config.get("tfsa_alert_enabled", False)) and is_weekday and is_tfsa_time:
        if state.get("last_tfsa_report_date") != today_str:
            try:
                import tfsa_portfolio
                seed_val = _safe_float(config.get("tfsa_seed_usd", 1000.0), 1000.0)
                msg = tfsa_portfolio.format_tfsa_telegram_report(
                    seed_usd=seed_val,
                    header_tag="🏦 TFSA 멀티ETF 15:50 ET 장마감 점검",
                    state=state,
                    config=config,
                )
                if send_telegram_message(token, chat_id, msg):
                    state["last_tfsa_report_date"] = today_str
                    save_state(state, state_path)
                    result["tfsa_sent"] = True
                    print(f"[{dt_tor.strftime('%Y-%m-%d %H:%M:%S %Z')}] Sent 15:50 ET TFSA report ({today_str}).")
            except Exception as exc:
                print(f"Scheduled TFSA report error: {exc}")

    return result


def sync_tfsa_oos_scheduled(config, state, now_tor=None, state_path=STATE_PATH, snapshot=None):
    """
    Autonomous daily confirmed-close OOS paper-ledger booking for TFSA v3 + 50:50 Unified.
    Active when cloud_bot_primary is False (GCP 24/7 Master). Idempotent per confirmed US trading day:
      - Initializes on first run if state['tfsa_oos'] is absent.
      - Books new confirmed closed US trading day automatically (e.g. after 16:15 ET or next morning).
    """
    if bool(config.get("cloud_bot_primary", True)):
        return False
    dt_tor = now_tor if now_tor is not None else datetime.now(TORONTO_TZ)
    has_ledger = isinstance(state.get("tfsa_oos"), dict) and bool(state["tfsa_oos"].get("start_date"))
    is_weekday = dt_tor.weekday() < 5
    after_close = (dt_tor.hour > 16) or (dt_tor.hour == 16 and dt_tor.minute >= 15)
    # Run immediately on first init, after US close (16:15+ ET), or morning catch-up (08:00~10:00 ET)
    should_sync = (not has_ledger) or (is_weekday and after_close) or (8 <= dt_tor.hour <= 10)
    if not should_sync:
        return False
    try:
        import tfsa_portfolio
        updated, _ = tfsa_portfolio.sync_tfsa_and_unified_oos_state(config, state, snapshot=snapshot)
        if updated:
            save_state(state, state_path)
            t_d = (state.get("tfsa_oos") or {}).get("last_closed_date", "")
            u_eq = (state.get("unified_50_50_oos") or {}).get("history", [{}])[-1].get("equity", 0.0)
            print(f"[{dt_tor.strftime('%Y-%m-%d %H:%M:%S %Z')}] Booked TFSA v3 + 50:50 OOS ledger ({t_d} · 50:50=${u_eq:,.2f}).")
        return bool(updated)
    except Exception as exc:
        print(f"Scheduled TFSA OOS ledger sync error: {exc}")
        return False


def main():
    stop_flag = {"stop": False}

    def _handle_stop(signum, _frame):
        stop_flag["stop"] = True
        print(f"\nReceived signal {signum}; shutting down cleanly...")

    for _sig in (signal.SIGTERM, signal.SIGINT):
        try:
            signal.signal(_sig, _handle_stop)
        except Exception:
            pass

    print("=" * 60)
    print("🚀 Starting BTC Quant Lab Telegram Bot Daemon (Model C 40/40 Hybrid)...")
    config = load_config()
    token = str(config.get("bot_token", "")).strip()
    chat_id = str(config.get("chat_id", "")).strip()

    if not token or not chat_id:
        print("\n⚠️ 봇 토큰 또는 Chat ID가 설정되지 않았습니다.")
        return

    print(f"✅ Target Chat ID: {chat_id}")
    print(f"✅ Active Strategy: {_strategy_display_name(config)}")
    print(f"✅ Mode: {'Cloud-Synced Secondary' if bool(config.get('cloud_bot_primary', True)) else '24/7 Autonomous Master'}")

    offset = None
    last_touch_check_ts = 0.0
    last_daily_attempt_ts = 0.0
    last_cloud_sync_ts = 0.0
    last_sched_check_ts = 0.0
    last_tfsa_oos_sync_ts = 0.0

    while not stop_flag["stop"]:
        try:
            config = load_config()
            state = load_state(config)
            now_ts = time.time()
            now_utc = datetime.now(timezone.utc)
            cloud_primary = bool(config.get("cloud_bot_primary", True))

            # Periodically sync state from GitHub Cloud Bot only when running as secondary to GitHub Actions
            if cloud_primary and (now_ts - last_cloud_sync_ts >= 30):
                last_cloud_sync_ts = now_ts
                sync_state_from_cloud(state)

            # 1. Catch-up safe daily evaluation FIRST (ensures daily Model C BUY promotes spanning open_dip before 2h dip exit)
            # Waits until 00:25 UTC (configurable) when cloud_primary is True so GitHub Actions :00 cron + CDN sync finishes first.
            fallback_min = max(12, _safe_int(config.get("cloud_daily_fallback_minute", 25), 25))
            daily_ready = (not cloud_primary) or (now_utc.hour > 0 or now_utc.minute >= fallback_min)
            if daily_ready and should_run_daily_evaluation(now_utc, state.get("last_evaluated_candle_ms", 0)):
                if now_ts - last_daily_attempt_ts >= 60:
                    last_daily_attempt_ts = now_ts
                    if cloud_primary:
                        sync_state_from_cloud(state)
                    if should_run_daily_evaluation(now_utc, state.get("last_evaluated_candle_ms", 0)):
                        print(f"[{now_utc.isoformat()}] Closed UTC daily candle detected. Evaluating Model C signal...")
                        state, info = evaluate_signal_and_step(config, state, manual_check=False)

            # 2. Real-time SMA Touch & Idle-Cash 2h Dip Check + Autonomous Scheduled Reports (09:00 & 15:50 ET)
            # When cloud_bot_primary is True, GitHub Actions handles scheduled push alerts;
            # daemon runs autonomous push checks when cloud_bot_primary is False (e.g. GCP 24/7 Master).
            if not cloud_primary and (now_ts - last_touch_check_ts >= 30):
                last_touch_check_ts = now_ts
                check_sma_touch_alert(config, state)
                check_dip_alert(config, state, scan_bars=6)

            if not cloud_primary and (now_ts - last_sched_check_ts >= 60):
                last_sched_check_ts = now_ts
                check_scheduled_reports(config, state)
                if now_ts - last_tfsa_oos_sync_ts >= 900 or not isinstance(state.get("tfsa_oos"), dict):
                    last_tfsa_oos_sync_ts = now_ts
                    sync_tfsa_oos_scheduled(config, state)

            # 3. Poll for incoming user commands
            updates = get_telegram_updates(token, offset)
            if updates and cloud_primary:
                sync_state_from_cloud(state)
            for upd in updates:
                offset = upd["update_id"] + 1
                msg = upd.get("message")
                if not msg:
                    continue
                sender_chat_id = str(msg.get("chat", {}).get("id"))
                text = (msg.get("text") or "").strip()

                if chat_id and sender_chat_id != chat_id:
                    print(f"Ignored message from unauthorized chat_id: {sender_chat_id}")
                    continue

                print(f"Received command: '{text}' from {sender_chat_id}")
                reply, state = dispatch_command(text, config, state)
                if reply:
                    send_telegram_message(token, sender_chat_id, reply)

            if not stop_flag["stop"]:
                time.sleep(2)
        except KeyboardInterrupt:
            print("\nBot stopped by user.")
            break
        except Exception as e:
            print(f"Error in bot loop: {e}")
            time.sleep(5)


if __name__ == "__main__":
    main()
