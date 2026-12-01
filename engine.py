"""Background trading engine: 20-SMA signal + paper/live order handling + 15-min telegram."""
import math
import threading
import time
from datetime import datetime, time as dtime
import pandas as pd

from config import get_config, as_float, as_int, as_bool, now_tz, today_tz, get_tz
from strategy import sma_signal
from expiry_utils import resolve_expiry
from brokers import PaperBroker, KotakBroker
from telegram_utils import send_telegram, positions_text


class Engine:
    _rev = 9

    def __init__(self):
        self.running = False
        self.thread = None
        self.lock = threading.Lock()
        self.state = {
            "running": False, "mode": "paper", "signal": "FLAT",
            "prev_signal": "FLAT", "spot": 0.0, "sma": 0.0,
            "positions": [], "closed": [], "day_pnl": 0.0, "realized": 0.0,
            "note": "idle", "logs": [], "last_telegram": "-",
            "expiry": "-", "kotak_logged_in": False, "kotak_msg": "",
            "funds": {}, "funds_summary": "-",
        }
        self.paper = PaperBroker()
        self.kotak = None
        self._data_kb = None
        self._last_tg = 0.0
        self._last_cycle = ""
        self._ohlc_cache = None  # (key, timestamp, df)

    def log(self, msg):
        ts = now_tz().strftime("%H:%M:%S")
        with self.lock:
            self.state["logs"] = (self.state["logs"] + [f"[{ts}] {msg}"])[-80:]

    def record_closed(self, items, reason=""):
        with self.lock:
            for it in items or []:
                if not it:
                    continue
                it = dict(it)
                if reason and not it.get("exit_reason"):
                    it["exit_reason"] = reason
                self.state["closed"] = ([it] + self.state.get("closed", []))[:50]

    # ---------- data ----------
    @staticmethod
    def _resolve_tf_period(timeframe: str = "5m", min_candles: int = 20):
        """Normalize TIMEFRAME (e.g. '5m', '5min', '15m', '1h') and choose a yfinance period
        large enough to hold at least min_candles bars."""
        raw = str(timeframe or "5m").strip().lower()
        if raw.endswith("min"):
            raw = raw[:-3] + "m"
        elif raw.isdigit():
            raw = raw + "m"
        aliases = {"60m": "1h", "1hour": "1h", "1hr": "1h", "d": "1d", "day": "1d"}
        iv = aliases.get(raw, raw)
        valid = {"1m", "2m", "5m", "15m", "30m", "60m", "90m", "1h", "1d"}
        if iv not in valid:
            iv = "5m"
        if iv == "1m":
            period = "5d"
        elif iv in ("2m", "5m", "15m"):
            period = "5d" if min_candles <= 100 else "1mo"
        elif iv in ("30m", "60m", "90m", "1h"):
            period = "1mo"
        else:
            period = "6mo"
        return iv, period

    @staticmethod
    def _col_1d(df, col_name: str):
        s = df[col_name]
        if hasattr(s, "iloc") and getattr(s, "ndim", 1) == 2:
            s = s.iloc[:, 0]
        return [float(x) for x in s.values]

    def fetch_spot_df(self, timeframe: str = "5m", min_candles: int = 20, tz_name: str = ""):
        """NIFTY OHLCV via yfinance (^NSEI) on configured timeframe. Returns (None, None) when down -
        caller must skip the cycle. NEVER fabricate candles: fake spot would trade real money."""
        try:
            import yfinance as yf
            iv, yf_period = self._resolve_tf_period(timeframe, min_candles)
            df = yf.download("^NSEI", period=yf_period, interval=iv,
                             progress=False, auto_adjust=True)
            if df is None or len(df) < max(int(min_candles), 5):
                raise RuntimeError(f"not enough {iv} candles ({0 if df is None else len(df)}<{min_candles})")

            idx = pd.to_datetime(df.index)
            tz = get_tz(tz_name)
            if idx.tz is None:
                # Daily bars or naive index: localize directly to market timezone
                idx = idx.tz_localize(tz)
            else:
                idx = idx.tz_convert(tz)

            out = pd.DataFrame({
                "time": idx,
                "open": self._col_1d(df, "Open"),
                "high": self._col_1d(df, "High"),
                "low": self._col_1d(df, "Low"),
                "close": self._col_1d(df, "Close"),
            }).dropna(subset=["open", "high", "low", "close"]).reset_index(drop=True)
            if len(out) < max(int(min_candles), 5):
                raise RuntimeError(f"not enough valid {iv} candles ({len(out)}<{min_candles})")
            spot = float(out["close"].iloc[-1])
            self._ohlc_cache = ((iv, yf_period, str(tz)), time.time(), out)
            return out, spot
        except Exception as e:
            self.log(f"spot feed down, cycle skipped: {e}")
            return None, None

    @staticmethod
    def is_market_live_window(cfg=None) -> bool:
        """True during live NSE market window (Mon-Fri 09:15 to 15:45 in configured timezone)."""
        cfg = cfg or get_config()
        now = now_tz(str(cfg.get("TIMEZONE", "Asia/Kolkata") or "Asia/Kolkata"))
        if now.weekday() >= 5:
            return False
        return dtime(9, 15) <= now.time() <= dtime(15, 45)

    @staticmethod
    def _build_trade_markers(candles, open_pos, closed_pos):
        """Map open/closed trade entry & exit events onto candle timestamps."""
        if not candles:
            return []

        def _snap_candle(hhmmss: str):
            if not hhmmss or hhmmss == "-":
                return None
            try:
                parts = [int(x) for x in str(hhmmss).split(":")]
                t_sec = parts[0] * 3600 + parts[1] * 60 + (parts[2] if len(parts) > 2 else 0)
            except Exception:
                return None
            earlier = [c for c in candles if c["sec"] <= t_sec]
            return earlier[-1] if earlier else min(candles, key=lambda c: abs(c["sec"] - t_sec))

        y_vals = [c["high"] for c in candles] + [c["low"] for c in candles]
        y_span = max(max(y_vals) - min(y_vals), 10.0)
        step = y_span * 0.04
        stack_counts = {}
        trades = []

        def _add_marker(kind, pos, time_str, px_val, reason=""):
            c = _snap_candle(time_str)
            if not c:
                return
            opt = pos.get("opt", "")
            strike = pos.get("strike", "")
            above = (kind == "ENTRY" and opt == "CE") or (kind == "EXIT" and opt == "PE")
            key = (c["time"], above)
            idx_stack = stack_counts.get(key, 0)
            stack_counts[key] = idx_stack + 1
            base_y = c["high"] if above else c["low"]
            y_pos = round(base_y + (idx_stack + 1) * step * (1 if above else -1), 2)
            if kind == "ENTRY":
                label = f"{strike}{opt} SHORT {px_val}"
                color = "#16a34a" if opt == "PE" else "#dc2626"
                shape = "triangle-up" if opt == "PE" else "triangle-down"
            else:
                r_txt = f" ({reason})" if reason else ""
                label = f"{strike}{opt} EXIT {px_val}{r_txt}"
                color = "#c026d3"
                shape = "triangle-down" if opt == "PE" else "triangle-up"
            trades.append({
                "kind": kind,
                "time": c["time"],
                "hhmm": str(time_str),
                "y": y_pos,
                "spot": pos.get("entry_spot") if kind == "ENTRY" else c["close"],
                "opt": opt,
                "strike": strike,
                "symbol": pos.get("symbol", ""),
                "price": px_val,
                "pnl": pos.get("pnl") if kind == "ENTRY" else pos.get("realized"),
                "reason": reason,
                "label": label,
                "color": color,
                "shape": shape,
                "above": above,
            })

        for p in open_pos + closed_pos:
            _add_marker("ENTRY", p, p.get("entry_time") or p.get("time"), p.get("entry"))
        for p in closed_pos:
            _add_marker("EXIT", p, p.get("exit_time"), p.get("exit"), p.get("exit_reason", ""))
        return trades

    @staticmethod
    def _bsm_price(spot: float, strike: float, t_years: float, iv: float, opt: str, r: float = 0.065) -> float:
        """Black-Scholes European option price rounded to NSE 0.05 tick."""
        t = max(float(t_years), 1.0 / (365.0 * 24.0))
        s = max(float(spot), 1.0)
        k = max(float(strike), 1.0)
        vol = max(float(iv), 0.02)
        sqrt_t = math.sqrt(t)
        d1 = (math.log(s / k) + (r + 0.5 * vol * vol) * t) / (vol * sqrt_t)
        d2 = d1 - vol * sqrt_t
        cdf = lambda x: 0.5 * (1.0 + math.erf(x / math.sqrt(2.0)))
        disc = math.exp(-r * t)
        if opt == "CE":
            px = s * cdf(d1) - k * disc * cdf(d2)
        else:
            px = k * disc * cdf(-d2) - s * cdf(-d1)
        return max(round(round(px / 0.05) * 0.05, 2), 0.05)

    def _estimate_iv_from_chain(self, expiry, spot_ref: float, sess_date) -> float:
        """Best-effort ATM IV calibration from live NSE snapshot; falls back to 0.14 if unreachable."""
        try:
            from option_chain import fetch_chain_v3, ltps_for
            from expiry_utils import round_strike
            ch, _ = fetch_chain_v3("NIFTY", expiry)
            ltps = ltps_for(ch)
            atm = round_strike(spot_ref, 50)
            px = ltps.get((atm, "CE")) or ltps.get((atm, "PE"))
            if px and px > 1:
                dte = max((expiry - sess_date).days, 1)
                t_yrs = dte / 365.0
                # Brenner-Subrahmanyam ATM approx: C ~= 0.4 * S * sigma * sqrt(T)
                iv = px / (0.3989 * spot_ref * math.sqrt(t_yrs))
                if 0.05 <= iv <= 0.60:
                    return round(iv, 4)
        except Exception:
            pass
        return 0.14

    def get_chart_data(self, cfg=None, custom_open=None, custom_closed=None):
        """Return today's (or latest session's) OHLC + SMA/bands + open/closed trade markers."""
        cfg = cfg or get_config()
        timeframe = str(cfg.get("TIMEFRAME", "5m") or "5m").strip()
        period = as_int(cfg.get("SMA_PERIOD", 20), 20)
        thr = as_float(cfg.get("SMA_THRESHOLD_PCT", 0.1), 0.1)
        tz_name = str(cfg.get("TIMEZONE", "Asia/Kolkata") or "Asia/Kolkata").strip()
        iv, yf_period = self._resolve_tf_period(timeframe, period)
        cache_key = (iv, yf_period, str(get_tz(tz_name)))

        df = None
        if self._ohlc_cache and self._ohlc_cache[0] == cache_key and (time.time() - self._ohlc_cache[1] < 30):
            df = self._ohlc_cache[2]
        if df is None:
            df, _ = self.fetch_spot_df(timeframe=timeframe, min_candles=period, tz_name=tz_name)
        if df is None or len(df) == 0:
            return {
                "candles": [], "trades": [], "timeframe": iv,
                "sma_period": period, "threshold_pct": thr,
                "session_date": str(today_tz(tz_name)), "is_today": True,
                "error": "No NIFTY candle data available",
            }

        ind = df.copy()
        ind["sma"] = ind["close"].rolling(period).mean()
        band = ind["sma"] * float(thr) / 100.0
        ind["upper"] = ind["sma"] + band
        ind["lower"] = ind["sma"] - band
        ind["_date"] = pd.to_datetime(ind["time"]).dt.date
        today_d = today_tz(tz_name)

        if iv == "1d":
            sess = ind.tail(60).copy()
            session_date = str(sess["_date"].iloc[-1])
            is_today = (sess["_date"].iloc[-1] == today_d)
        else:
            today_df = ind[ind["_date"] == today_d]
            if len(today_df) > 0:
                sess = today_df.copy()
                session_date = str(today_d)
                is_today = True
            else:
                latest_d = ind["_date"].iloc[-1]
                sess = ind[ind["_date"] == latest_d].copy()
                session_date = str(latest_d)
                is_today = False

        candles = []
        for _, row in sess.iterrows():
            ts = row["time"]
            candles.append({
                "time": ts.strftime("%Y-%m-%d %H:%M") if iv != "1d" else ts.strftime("%Y-%m-%d"),
                "hhmm": ts.strftime("%H:%M"),
                "sec": ts.hour * 3600 + ts.minute * 60 + ts.second,
                "open": round(float(row["open"]), 2),
                "high": round(float(row["high"]), 2),
                "low": round(float(row["low"]), 2),
                "close": round(float(row["close"]), 2),
                "sma": round(float(row["sma"]), 2) if pd.notna(row["sma"]) else None,
                "upper": round(float(row["upper"]), 2) if pd.notna(row["upper"]) else None,
                "lower": round(float(row["lower"]), 2) if pd.notna(row["lower"]) else None,
            })

        if custom_open is not None or custom_closed is not None:
            open_pos = [dict(p) for p in (custom_open or [])]
            closed_pos = [dict(c) for c in (custom_closed or [])]
        else:
            with self.lock:
                open_pos = [dict(p) for p in self.state.get("positions", [])]
                closed_pos = [dict(c) for c in self.state.get("closed", [])]

        trades = self._build_trade_markers(candles, open_pos, closed_pos)
        return {
            "candles": candles,
            "trades": trades,
            "timeframe": iv,
            "sma_period": period,
            "threshold_pct": thr,
            "session_date": session_date,
            "is_today": is_today,
            "error": None,
        }

    def run_today_backtest(self, cfg=None):
        """Simulate today's (or latest session's) trades on real NIFTY candles using .env rules.
        Refuses to run during live NSE hours (Mon-Fri 09:15-15:45)."""
        cfg = cfg or get_config()
        if self.is_market_live_window(cfg):
            return {
                "ok": False,
                "error": "Backtest is disabled during live market hours (09:15–15:45).",
                "trades": [],
                "markers": [],
            }

        chart = self.get_chart_data(cfg, custom_open=[], custom_closed=[])
        candles = chart.get("candles") or []
        if not candles:
            return {
                "ok": False,
                "error": chart.get("error") or "No NIFTY candles available to backtest.",
                "trades": [],
                "markers": [],
            }

        from datetime import date as _date
        sess_date = datetime.strptime(chart["session_date"], "%Y-%m-%d").date()
        try:
            entry_t = datetime.strptime(cfg.get("ENTRY_TIME", "09:16"), "%H:%M").time()
            exit_t = datetime.strptime(cfg.get("EXIT_TIME", "15:10"), "%H:%M").time()
        except Exception:
            entry_t = dtime(9, 16)
            exit_t = dtime(15, 10)

        prem1 = as_float(cfg.get("SHORT_PREMIUM_1", 50), 50)
        prem2 = as_float(cfg.get("SHORT_PREMIUM_2", 30), 30)
        sl1 = as_float(cfg.get("SL_POINTS_1", 15), 15)
        sl2 = as_float(cfg.get("SL_PCT_2", 25), 25)
        qty = as_int(cfg.get("NIFTY_LOT_QTY", 75), 75) * as_int(cfg.get("LOTS", 1), 1)
        wd = as_int(cfg.get("EXPIRY_WEEKDAY", 1), 1)
        nxt = as_bool(cfg.get("USE_NEXT_WEEKLY", True))
        active = str(cfg.get("ACTIVE_LEGS", "BOTH") or "BOTH").strip().upper()
        if active in ("1", "LEG1"):
            use1, use2 = True, False
        elif active in ("2", "LEG2"):
            use1, use2 = False, True
        else:
            use1, use2 = True, True
        if prem1 <= 0:
            use1 = False
        if prem2 <= 0:
            use2 = False

        expiry = None
        if chart["is_today"]:
            try:
                from option_chain import resolve_live_expiry
                expiry = resolve_live_expiry(nxt, today=sess_date)
            except Exception:
                expiry = None
        expiry = expiry or resolve_expiry(sess_date, wd, nxt)
        tz_name = str(cfg.get("TIMEZONE", "Asia/Kolkata") or "Asia/Kolkata").strip()
        sigma = self._estimate_iv_from_chain(expiry, candles[0]["close"], sess_date)

        kb = self.kotak if (self.kotak and self.kotak.client) else KotakBroker(cfg)
        opt_cache = {}  # (strike, opt) -> {hhmm: {open, high, low, close}}

        def _get_opt_candles(k_st: int, opt: str):
            if not hasattr(kb, "fetch_option_candles"):
                return {}
            key = (int(k_st), opt)
            if key not in opt_cache:
                opt_cache[key] = kb.fetch_option_candles(
                    int(k_st), opt, expiry, sess_date,
                    interval=chart["timeframe"], tz_name=tz_name,
                )
            return opt_cache[key]

        def _opt_px(k_st: int, opt: str, bar_hhmm: str, spot_px: float, t_yrs: float, field: str = "close"):
            candles_map = _get_opt_candles(k_st, opt)
            oc = candles_map.get(bar_hhmm)
            if oc and oc.get(field) and oc[field] > 0:
                return round(float(oc[field]), 2), True
            # If this 5-min bar had 0 prints, carry forward prior Kotak close for MTM/exit (not for SL high)
            if field == "close" and candles_map:
                prior = [t for t in sorted(candles_map) if t <= bar_hhmm]
                if prior:
                    last_c = candles_map[prior[-1]].get("close")
                    if last_c and last_c > 0:
                        return round(float(last_c), 2), True
            return self._bsm_price(spot_px, k_st, t_yrs, sigma, opt), False

        def _t_years(sec_of_day: int) -> float:
            dte_days = max((expiry - sess_date).days, 0)
            rem_day = max((15 * 3600 + 30 * 60 - sec_of_day) / (6.25 * 3600), 0.05)
            return max((dte_days + rem_day) / 365.0, 1.0 / (365.0 * 24.0))

        def _kotak_print(k_st: int, opt: str, bar_hhmm: str, field: str = "open"):
            candles_map = _get_opt_candles(k_st, opt)
            oc = candles_map.get(bar_hhmm)
            if oc and oc.get(field) and oc[field] > 0:
                return round(float(oc[field]), 2)
            if candles_map:
                prior = [t for t in sorted(candles_map) if t <= bar_hhmm]
                if prior:
                    cl = candles_map[prior[-1]].get("close")
                    if cl and cl > 0:
                        return round(float(cl), 2)
            return None

        def _pick_strike(spot_px: float, t_yrs: float, opt: str, target_prem: float, bar_hhmm: str):
            from expiry_utils import round_strike
            atm = round_strike(spot_px, 50)
            best_bsm = None
            for k in range(atm - 2000, atm + 2050, 50):
                px = self._bsm_price(spot_px, k, t_yrs, sigma, opt)
                if 0 < px <= target_prem:
                    if best_bsm is None or px > best_bsm[1]:
                        best_bsm = (k, px)
            if not best_bsm:
                return None, False

            # If Kotak historical candles are available, walk from liquid near-ATM strike
            # to find the highest real open print <= target_prem (matching live pick_strikes).
            toward_atm = 50 if opt == "PE" else -50
            toward_otm = -toward_atm
            k_start = atm - 100 if opt == "PE" else atm + 100
            p_start = _kotak_print(k_start, opt, bar_hhmm, field="open")
            if p_start is None:
                p_atm = _kotak_print(atm, opt, bar_hhmm, field="open")
                if p_atm is None:
                    return best_bsm, False
                k_start, p_start = atm, p_atm

            if p_start <= target_prem:
                best_k = (k_start, p_start)
                cur = k_start
                for _ in range(12):
                    nxt_k = cur + toward_atm
                    pn = _kotak_print(nxt_k, opt, bar_hhmm, field="open")
                    if pn is not None and pn <= target_prem:
                        best_k = (nxt_k, pn)
                        cur = nxt_k
                    else:
                        break
                return best_k, True

            # p_start > target_prem: step OTM by 100 until <= target_prem, then check the 50-pt inner neighbor
            cur = k_start
            for _ in range(20):
                nxt_k = cur + 2 * toward_otm
                pn = _kotak_print(nxt_k, opt, bar_hhmm, field="open")
                if pn is None:
                    # Try 50-pt step in case 100-pt step skipped into illiquid strike
                    mid_k = cur + toward_otm
                    pm = _kotak_print(mid_k, opt, bar_hhmm, field="open")
                    if pm is not None and 0 < pm <= target_prem:
                        return (mid_k, pm), True
                    break
                if pn <= target_prem:
                    mid_k = nxt_k + toward_atm
                    pm = _kotak_print(mid_k, opt, bar_hhmm, field="open")
                    if pm is not None and 0 < pm <= target_prem:
                        return (mid_k, pm), True
                    return (nxt_k, pn), True
                cur = nxt_k
            return best_bsm, False

        def _bar_time(c):
            return dtime(c["sec"] // 3600, (c["sec"] % 3600) // 60, c["sec"] % 60)

        signal = "FLAT"
        open_legs = []
        closed_legs = []
        kotak_hits = 0
        bsm_hits = 0

        def _close_leg(leg, exit_px: float, ex_kotak: bool, bar, reason: str, exit_spot: float = None):
            nonlocal kotak_hits, bsm_hits
            if ex_kotak:
                kotak_hits += 1
            else:
                bsm_hits += 1
            in_k = leg.get("in_kotak", False)
            src = "Kotak" if (in_k and ex_kotak) else ("BSM" if (not in_k and not ex_kotak) else "Mixed")
            pnl = round((leg["entry"] - exit_px) * qty, 2)
            closed_legs.append({
                "symbol": leg["symbol"],
                "tag": leg["tag"],
                "signal": leg["signal"],
                "opt": leg["opt"],
                "strike": leg["strike"],
                "qty": -qty,
                "entry": leg["entry"],
                "exit": round(exit_px, 2),
                "entry_time": leg["entry_time"],
                "exit_time": f"{bar['hhmm']}:00",
                "entry_spot": leg["entry_spot"],
                "exit_spot": round(float(exit_spot if exit_spot is not None else bar["open"]), 2),
                "realized": pnl,
                "exit_reason": reason,
                "source": src,
            })

        for idx_bar, bar in enumerate(candles):
            bt = _bar_time(bar)
            t_yrs = _t_years(bar["sec"])
            sma, upper, lower = bar.get("sma"), bar.get("upper"), bar.get("lower")
            if sma is not None and upper is not None and lower is not None:
                if bar["close"] > upper:
                    raw = "LONG"
                elif bar["close"] < lower:
                    raw = "SHORT"
                else:
                    raw = "HOLD"
            else:
                raw = "HOLD"

            new_sig = raw if raw != "HOLD" else signal

            # Time exit (at exact exit_t candle open) or final bar close
            is_last_bar = (idx_bar == len(candles) - 1)
            if (bt >= exit_t or is_last_bar) and open_legs:
                is_time_exit = (bt >= exit_t)
                reason = "time" if is_time_exit else "session-end"
                ex_field = "open" if is_time_exit else "close"
                ex_spot = bar["open"] if is_time_exit else bar["close"]
                for leg in open_legs:
                    ex_px, ex_k = _opt_px(leg["strike"], leg["opt"], bar["hhmm"], ex_spot, t_yrs, field=ex_field)
                    _close_leg(leg, ex_px, ex_k, bar, reason, exit_spot=ex_spot)
                open_legs = []
                signal = "FLAT"
                continue

            if not (entry_t <= bt < exit_t):
                continue

            # Intra-bar worst-case SL check for open short legs (real option candle high if Kotak available)
            surviving = []
            for leg in open_legs:
                worst_spot = bar["low"] if leg["opt"] == "PE" else bar["high"]
                worst_px, sl_k = _opt_px(leg["strike"], leg["opt"], bar["hhmm"], worst_spot, t_yrs, field="high")
                if leg["tag"] == "LEG1":
                    sl_trig = round(leg["entry"] + sl1, 2)
                else:
                    sl_trig = round(leg["entry"] * (1.0 + sl2 / 100.0), 2)
                if worst_px >= sl_trig:
                    _close_leg(leg, sl_trig, sl_k, bar, "SL", exit_spot=worst_spot)
                else:
                    surviving.append(leg)
            open_legs = surviving

            # Reversal / initial entry at candle open
            if new_sig in ("LONG", "SHORT") and new_sig != signal:
                if open_legs:
                    for leg in open_legs:
                        ex_px, ex_k = _opt_px(leg["strike"], leg["opt"], bar["hhmm"], bar["open"], t_yrs, field="open")
                        _close_leg(leg, ex_px, ex_k, bar, "reversal", exit_spot=bar["open"])
                    open_legs = []
                opt = "PE" if new_sig == "LONG" else "CE"
                leg_specs = []
                if use1:
                    leg_specs.append(("LEG1", prem1))
                if use2:
                    leg_specs.append(("LEG2", prem2))
                for ltag, lprem in leg_specs:
                    picked, in_k = _pick_strike(bar["open"], t_yrs, opt, lprem, bar["hhmm"])
                    if picked:
                        if in_k:
                            kotak_hits += 1
                        else:
                            bsm_hits += 1
                        k_st, px_in = picked
                        open_legs.append({
                            "symbol": f"NIFTY {expiry} {k_st}{opt}",
                            "tag": ltag,
                            "signal": new_sig,
                            "opt": opt,
                            "strike": k_st,
                            "entry": px_in,
                            "in_kotak": in_k,
                            "entry_time": f"{bar['hhmm']}:00",
                            "entry_spot": bar["open"],
                        })
            signal = new_sig

        if kotak_hits and not bsm_hits:
            price_source = "Kotak Historical"
        elif kotak_hits and bsm_hits:
            price_source = "Mixed (Kotak + BSM)"
        else:
            price_source = "Black-Scholes (fallback)"

        total_pnl = round(sum(t["realized"] for t in closed_legs), 2)
        wins = sum(1 for t in closed_legs if t["realized"] > 0)
        losses = sum(1 for t in closed_legs if t["realized"] < 0)
        markers = self._build_trade_markers(candles, [], closed_legs)

        return {
            "ok": True,
            "error": None,
            "session_date": chart["session_date"],
            "is_today": chart["is_today"],
            "timeframe": chart["timeframe"],
            "sma_period": chart["sma_period"],
            "threshold_pct": chart["threshold_pct"],
            "expiry": str(expiry),
            "iv_pct": round(sigma * 100, 1),
            "price_source": price_source,
            "total_pnl": total_pnl,
            "wins": wins,
            "losses": losses,
            "trades": closed_legs,
            "markers": markers,
        }

    # ---------- control ----------
    def start(self, cfg):
        self.paper = PaperBroker(lot_qty=as_int(cfg.get("NIFTY_LOT_QTY", 75), 75),
                                 lots=as_int(cfg.get("LOTS", 1), 1))
        self.state["realized"] = 0.0
        self.state["closed"] = []
        self.state["positions"] = []
        self._last_ltp = 0.0
        self._last_tg = 0.0  # heartbeat immediately on start
        self.auto_login_if_live(cfg)
        if not self.running:
            self.running = True
            self.state["running"] = True
            self.thread = threading.Thread(target=self._loop, daemon=True)
            self.thread.start()
            self.log(f"started in {cfg.get('MODE','paper')} mode")
        else:
            self.log("already running")

    def stop(self):
        self.running = False
        self.state["running"] = False
        self.log("stopped")

    def kotak_login(self, totp_code=""):
        cfg = get_config()
        self.kotak = KotakBroker(cfg)
        ok, msg = self.kotak.login(totp_code)
        self.state["kotak_logged_in"] = ok
        self.state["kotak_msg"] = msg
        self.state["funds"] = {}
        self.log(f"Kotak login: {msg}")
        if ok:
            try:
                limits = self.kotak.client.limits()
                self.state["funds"] = limits if isinstance(limits, dict) else {"raw": str(limits)}
                avail = (
                    (limits.get("Net") if isinstance(limits, dict) else None)
                    or (limits.get("availableMargin") if isinstance(limits, dict) else None)
                    or (limits.get("MarginAvailable") if isinstance(limits, dict) else None)
                    or (limits.get("cash") if isinstance(limits, dict) else None)
                    or str(limits)[:120]
                )
                self.state["funds_summary"] = str(avail)
                tg = (f"<b>Kotak Neo LOGIN OK</b>\n"
                      f"Mode: {cfg.get('MODE','paper').upper()}\n"
                      f"Available margin/cash: {avail}\n"
                      f"{now_tz().strftime('%d %b %H:%M:%S')}")
                res = send_telegram(cfg.get("TELEGRAM_BOT_TOKEN",""),
                                    cfg.get("TELEGRAM_CHAT_ID",""), tg)
                self.log(f"Kotak login OK | funds fetched | telegram {'OK' if res.get('ok') else res.get('error','skipped')}")
            except Exception as e:
                self.log(f"Kotak login OK but funds fetch failed: {e}")
        else:
            self.log(f"Kotak login FAILED: {msg}")
        return ok, msg

    def auto_login_if_live(self, cfg=None):
        """Auto-login to Kotak Neo when MODE=live and .env credentials + TOTP secret are present."""
        cfg = cfg or get_config()
        if str(cfg.get("MODE", "paper")).strip().lower() != "live":
            return False, "not live mode"
        if self.kotak and self.kotak.logged_in:
            return True, "already logged in"
        req = (
            "KOTAK_CONSUMER_KEY",
            "KOTAK_MOBILE_NUMBER",
            "KOTAK_UCC",
            "KOTAK_MPIN",
            "KOTAK_TOTP_SECRET",
        )
        missing = [k for k in req if not str(cfg.get(k, "")).strip()]
        if missing:
            msg = f"auto-login skipped (missing {', '.join(missing)} in .env)"
            self.log(msg)
            return False, msg
        return self.kotak_login()

    # ---------- main loop ----------
    def _loop(self):
        while self.running:
            try:
                self._cycle()
            except Exception as e:
                self.log(f"cycle error: {e}")
            time.sleep(30)
        self.state["running"] = False

    def _cycle(self):
        cfg = get_config()
        mode = str(cfg.get("MODE", "paper")).lower()
        with self.lock:
            self.state["mode"] = mode
        try:
            entry_t = datetime.strptime(cfg.get("ENTRY_TIME", "09:16"), "%H:%M").time()
            exit_t = datetime.strptime(cfg.get("EXIT_TIME", "15:10"), "%H:%M").time()
        except Exception:
            entry_t = datetime.strptime("09:16", "%H:%M").time()
            exit_t = datetime.strptime("15:10", "%H:%M").time()
            self.log("invalid ENTRY_TIME/EXIT_TIME in config - using 09:16/15:10")
        now_t = now_tz(cfg.get("TIMEZONE", "")).time()
        timeframe = str(cfg.get("TIMEFRAME", "5m") or "5m").strip()
        period = as_int(cfg.get("SMA_PERIOD", 20), 20)
        thr = as_float(cfg.get("SMA_THRESHOLD_PCT", 0.1), 0.1)

        df, spot = self.fetch_spot_df(
            timeframe=timeframe,
            min_candles=period,
            tz_name=cfg.get("TIMEZONE", ""),
        )
        if df is None:
            with self.lock:
                self.state["note"] = "spot feed down, waiting"
            return
        sma = float(df["close"].rolling(period).mean().iloc[-1]) if len(df) >= period else 0.0
        raw = sma_signal(df, period, thr)

        with self.lock:
            self.state["spot"] = spot
            self.state["sma"] = round(sma, 2)
            self.state["mode"] = mode
            self.state["timeframe"] = timeframe

        # resolve signal (HOLD keeps previous)
        if raw != "HOLD":
            new_signal = raw
        else:
            new_signal = self.state.get("signal", "FLAT")
            if new_signal not in ("LONG", "SHORT"):
                new_signal = self.state.get("prev_signal", "FLAT")

        in_session = (entry_t <= now_t <= exit_t)

        # time exit
        if now_t >= exit_t and self.paper.positions:
            ok = self._refresh_live_ltps(max_age_s=0)
            closed = self.paper.close_all()
            for s in closed:
                if s:
                    s["exit_reason"] = "time·LIVE" if ok else "time·LAST"
            self.record_closed(closed)
            if mode == "live" and self.kotak and self.kotak.logged_in:
                self._live_cover_all(cfg, closed, "exit-time")
            self.state["realized"] = self.paper.realized
            mtm = self.paper.realized
            self.state["day_pnl"] = mtm
            self.state["positions"] = []
            self.log(f"EXIT-TIME square-off {len(closed)} legs. P/L {mtm:.1f}")
            self._telegram(cfg, force=True, note="Exit-time square-off")
            with self.lock:
                self.state["signal"] = "FLAT"
            return

        if not in_session:
            with self.lock:
                self.state["note"] = f"outside {cfg.get('ENTRY_TIME')}-{cfg.get('EXIT_TIME')}"
                if not self.paper.positions and now_t >= exit_t:
                    # flat after close: reset so next morning's signal re-arms entry
                    self.state["signal"] = "FLAT"
                    self.state["prev_signal"] = "FLAT"
                else:
                    self.state["signal"] = new_signal if self.state.get("signal") in ("LONG","SHORT") else "FLAT"
            if self.paper.positions:
                self._maybe_telegram(cfg)
            return

        # Live-only MTM: LTPs come from NSE chain prints, never a model.
        # Refresh at most once per 45s (NSE throttles faster polling).
        mtm = self.paper.update_mtm(spot)
        if self.paper.positions:
            self._refresh_live_ltps()
            mtm = self.paper.realized + sum(p.get("pnl", 0) for p in self.paper.positions)
        sl1 = as_float(cfg.get("SL_POINTS_1", 15), 15)
        sl2 = as_float(cfg.get("SL_PCT_2", 25), 25)
        for p in list(self.paper.positions):
            tag = p.get("tag", "")
            if "LEG1" in tag:
                hit = self.paper.check_sl(p, sl_points=sl1)
            else:
                hit = self.paper.check_sl(p, sl_pct=sl2)
            if hit:
                # Confirm on a fresh live print (NSE first, Kotak quotes fallback).
                # Hold position if both feeds are unavailable.
                exit_src = "LAST"
                try:
                    from datetime import datetime as _dt
                    _exp = _dt.strptime(p["expiry"], "%Y-%m-%d").date()
                    _ltps, _src_tag = self._live_ltps_for([(p.get("strike"), p.get("opt"), _exp)], _exp, cfg)
                    _live = _ltps.get((p.get("strike"), p.get("opt")))
                    if _live:
                        p["ltp"] = _live
                        p["pnl"] = round((p["entry"] - _live) * abs(p["qty"]), 2)
                        exit_src = _src_tag
                        # re-check breach on live print before closing
                        hit = self.paper.check_sl(p, sl_points=sl1 if "LEG1" in tag else None,
                                                  sl_pct=None if "LEG1" in tag else sl2)
                        if not hit:
                            self.log(f"SL unconfirmed by live ({p['symbol']} live {_live}), holding")
                            continue
                    else:
                        self.log(f"SL unconfirmed, no live print for {p['symbol']}, holding")
                        continue
                except Exception as e:
                    self.log(f"SL unconfirmed, chain blocked ({str(e)[:80]}), holding")
                    continue
                shut = self.paper.close(p["id"], reason=f"SL·{exit_src}")
                self.record_closed([shut], f"SL·{exit_src}")
                self.log(f"SL hit, exited {p['symbol']} @ {p['ltp']:.1f} [{exit_src}]")
                if mode == "live" and self.kotak and self.kotak.logged_in:
                    # Broker SL-BUY placed at entry should have covered this leg.
                    # Cancel only THIS leg's tracked SL (never the surviving leg's),
                    # and do NOT fire a duplicate cover that could flip net long.
                    try:
                        sym = p.get("broker_sym") or self._broker_sym_for(p, expiry_days=p.get("expiry"))
                        res = self.kotak.cancel_sl(sym) if sym else {"skipped": "no symbol"}
                        self.log(f"live: leg SL {res}; broker fill should match - VERIFY in Neo")
                    except Exception as e:
                        self.log(f"live SL cleanup failed: {e}")

        # reversal entry
        prev = self.state.get("signal", "FLAT")
        entered = True
        if new_signal in ("LONG", "SHORT") and new_signal != prev:
            # exit opposite
            if self.paper.positions:
                self._refresh_live_ltps(max_age_s=0)
                shut = self.paper.close_all()
                for s in shut:
                    if s:
                        s["exit_reason"] = "reversal"
                self.record_closed(shut, "reversal")
                self.log(f"reversal {prev}->{new_signal}: old legs closed")
                if mode == "live":
                    self._live_cover_all(cfg, shut, "reversal")
            entered = self._enter_legs(new_signal, spot, cfg)

        resolved_sig = new_signal if (entered or self.paper.positions) else "FLAT"
        with self.lock:
            self.state["prev_signal"] = prev
            self.state["signal"] = resolved_sig
            self.state["positions"] = [dict(p) for p in self.paper.positions]
            self.state["realized"] = self.paper.realized
            self.state["day_pnl"] = self.paper.update_mtm(spot)
            self.state["note"] = f"in session, {timeframe} SMA {sma:.1f}"
        self._maybe_telegram(cfg)

    def _data_kotak(self, cfg=None):
        """Return active KotakBroker or read-only data client using KOTAK_CONSUMER_KEY."""
        if self.kotak and self.kotak.client:
            return self.kotak
        cfg = cfg or get_config()
        ck = str(cfg.get("KOTAK_CONSUMER_KEY", "")).strip()
        if not ck:
            return None
        if self._data_kb is None or self._data_kb.cfg.get("KOTAK_CONSUMER_KEY") != ck:
            self._data_kb = KotakBroker(cfg)
        return self._data_kb

    def _live_ltps_for(self, items, exp_obj, cfg=None):
        """Fetch live LTPs from NSE option chain, falling back to Kotak quotes() on 403/failure.
        Returns ({(strike, opt): ltp}, source_tag)."""
        nse_err = None
        try:
            from option_chain import fetch_chain_v3, ltps_for
            ch, _ = fetch_chain_v3("NIFTY", exp_obj)
            ltps = ltps_for(ch)
            if ltps:
                return ltps, "LIVE"
        except Exception as e:
            nse_err = e

        kb = self._data_kotak(cfg)
        if kb and hasattr(kb, "fetch_ltps_for_keys"):
            k_ltps = kb.fetch_ltps_for_keys(items)
            if k_ltps:
                return k_ltps, "KOTAK"

        if nse_err:
            raise nse_err
        return {}, "LAST"

    def _refresh_live_ltps(self, max_age_s=None):
        """Overwrite open-leg LTPs with NSE chain prints (or Kotak quotes fallback). Returns True if refreshed."""
        if not self.paper.positions:
            return False
        if max_age_s is None:
            try:
                max_age_s = max(int(float(get_config().get("LTP_REFRESH_SEC", 45))), 15)
            except Exception:
                max_age_s = 45
        if max_age_s and time.time() - getattr(self, "_last_ltp", 0) < max_age_s:
            return True  # recent enough
        try:
            from datetime import datetime as _dt
            exp_obj = _dt.strptime(self.paper.positions[0]["expiry"], "%Y-%m-%d").date()
            items = [
                (p.get("strike"), p.get("opt"), _dt.strptime(p["expiry"], "%Y-%m-%d").date())
                for p in self.paper.positions
            ]
            ltps, src_tag = self._live_ltps_for(items, exp_obj)
            n = 0
            for p in self.paper.positions:
                key = (p.get("strike"), p.get("opt"))
                if key in ltps:
                    p["ltp"] = ltps[key]
                    p["pnl"] = round((p["entry"] - p["ltp"]) * abs(p["qty"]), 2)
                    p["live_ltp"] = True
                    n += 1
            self._last_ltp = time.time()
            if n:
                with self.lock:
                    self.state["ltp_time"] = now_tz().strftime("%H:%M:%S")
                via = " [Kotak]" if src_tag == "KOTAK" else ""
                self.log(f"LTP refresh{via}: " + ", ".join(
                    f"{p['strike']}{p['opt']}={p['ltp']}" for p in self.paper.positions))
            return n > 0
        except Exception as e:
            self.log(f"LTP refresh failed, last prints kept: {str(e)[:100]}")
            for p in self.paper.positions:
                p["live_ltp"] = False
            return False

    def _broker_sym_for(self, pos, expiry_days=None):
        """Resolve Kotak trading symbol for a paper leg. Stored broker_sym wins."""
        if pos.get("broker_sym"):
            return pos["broker_sym"]
        try:
            from datetime import datetime as _dt
            exp = _dt.strptime(pos["expiry"], "%Y-%m-%d").date()
            return self.kotak.find_option_symbol(pos["strike"], pos["opt"], exp)
        except Exception:
            return None

    def _live_cover_all(self, cfg, shut_positions, why):
        """Buy back every leg with limit covers using real broker symbols, then cancel SLs."""
        if not (self.kotak and self.kotak.logged_in):
            self.log(f"live {why}: not logged in, covers NOT placed - square off manually in Neo")
            return
        prod = cfg.get("PRODUCT", "MIS")
        for s in shut_positions or []:
            if not s:
                continue
            try:
                sym = self._broker_sym_for(s)
                if not sym or " " in str(sym):
                    self.log(f"live {why}: BAD symbol for {s.get('symbol')} - cover MANUALLY in Neo")
                    # Re-add to paper tracking so it's not lost
                    self.paper.positions.append(s)
                    continue
                lim = round(float(s.get("exit", s.get("ltp", 0))) * 1.02 + 0.5, 1)
                self.kotak.place_cover(sym, abs(s["qty"]), prod, limit_price=lim)
                self.log(f"live {why}: cover BUY {sym} qty {abs(s['qty'])} L {lim}")
            except Exception as e:
                self.log(f"live {why} cover failed for {s.get('symbol')}: {e} - do it manually")
                # Re-add to paper tracking so it's not lost
                self.paper.positions.append(s)
        try:
            self.log(f"live {why}: SL cancels {self.kotak.cancel_all_sls()}")
        except Exception as e:
            self.log(f"live {why} SL cancel failed: {e}")

    def _extract_order_id(self, res):
        if not isinstance(res, dict):
            return None
        if res.get("stat") == "Not_Ok" or any(k in res for k in ("Error", "Error Message", "error")):
            return None
        for key in ("nOrdNo", "orderId", "order_id", "orderid", "data"):
            v = res.get(key)
            if v:
                if isinstance(v, dict):
                    return v.get("nOrdNo") or v.get("orderId") or v.get("order_id") or str(v)
                return str(v)
        return None

    def _enter_legs(self, signal, spot, cfg):
        mode = str(cfg.get("MODE", "paper")).lower()
        prem1 = as_float(cfg.get("SHORT_PREMIUM_1", 50), 50)
        prem2 = as_float(cfg.get("SHORT_PREMIUM_2", 30), 30)
        sl1 = as_float(cfg.get("SL_POINTS_1", 15), 15)
        sl2 = as_float(cfg.get("SL_PCT_2", 25), 25)
        active = str(cfg.get("ACTIVE_LEGS", "BOTH") or "BOTH").strip().upper()
        if active in ("1", "LEG1"):
            use_leg1, use_leg2 = True, False
        elif active in ("2", "LEG2"):
            use_leg1, use_leg2 = False, True
        else:
            use_leg1, use_leg2 = True, True
        if prem1 <= 0:
            use_leg1 = False
        if prem2 <= 0:
            use_leg2 = False
        if not (use_leg1 or use_leg2):
            self.log("no active legs configured (ACTIVE_LEGS / SHORT_PREMIUM <= 0), entry skipped")
            return False

        targets = []
        if use_leg1:
            targets.append(("LEG1", prem1, sl1, 0))
        if use_leg2:
            targets.append(("LEG2", prem2, 0, sl2))

        wd = as_int(cfg.get("EXPIRY_WEEKDAY", 1), 1)
        nxt = as_bool(cfg.get("USE_NEXT_WEEKLY", True))
        # Live NSE calendar first (holiday-adjusted: 19-Oct, 27-Oct...).
        # Weekday math fallback only if chain unreachable.
        try:
            from option_chain import resolve_live_expiry
            expiry = resolve_live_expiry(nxt) or resolve_expiry(today_tz(), wd, nxt)
        except Exception:
            expiry = resolve_expiry(today_tz(), wd, nxt)
        opt = "PE" if signal == "LONG" else "CE"  # long->sell PUT, short->sell CALL
        # LIVE-ONLY entries: strikes + premiums from NSE chain prints (or Kotak quotes fallback).
        picked = []
        chain_src = "LIVE-CHAIN"
        nse_err = None
        try:
            from option_chain import fetch_chain_v3, pick_strikes
            ch, _ = fetch_chain_v3("NIFTY", expiry)
            for tag, prem, sl_pts, sl_pct in targets:
                picks = pick_strikes(ch, prem)
                c = picks["CE"] if opt == "CE" else picks["PE"]
                if not c:
                    self.log(f"chain {expiry}: no strike <={prem} for {tag}, entry skipped")
                    return False
                picked.append((tag, c[0], c[1], sl_pts, sl_pct))
        except Exception as e:
            nse_err = e

        if not picked:
            kb = self._data_kotak(cfg)
            k_ltps = kb.fetch_chain_ltps(opt, expiry, spot) if (kb and hasattr(kb, "fetch_chain_ltps")) else {}
            if k_ltps:
                chain_src = "KOTAK-QUOTES"
                for tag, prem, sl_pts, sl_pct in targets:
                    cands = [(k, px) for (k, o), px in k_ltps.items() if o == opt and 0 < px <= prem]
                    if not cands:
                        self.log(f"Kotak chain {expiry}: no strike <={prem} for {tag}, entry skipped")
                        return False
                    k_best, px_best = max(cands, key=lambda x: x[1])
                    picked.append((tag, k_best, px_best, sl_pts, sl_pct))
            else:
                self.log(f"chain fetch failed, entry skipped: {str(nse_err)[:120]}")
                return False

        paper_legs = []
        for tag, kk, pxx, sl_pts, sl_pct in picked:
            leg = self.paper.open_short(opt, kk, expiry, pxx, spot, tag)
            paper_legs.append((leg, kk, pxx, sl_pts, sl_pct))

        self._last_ltp = time.time()  # entry prints are fresh
        with self.lock:
            self.state["ltp_time"] = now_tz().strftime("%H:%M:%S")
        legs_desc = " / ".join(f"{kk}@{pxx}" for _, kk, pxx, _, _ in paper_legs)
        targets_desc = "/".join(str(p) for _, p, _, _ in targets)
        self.log(f"{signal}: SHORT {opt} {legs_desc} "
                 f"(active={active}, target <={targets_desc}) spot {spot:.0f} expiry {expiry} [{chain_src}]")
        with self.lock:
            self.state["expiry"] = str(expiry)
        if mode == "live":
            if self.kotak and self.kotak.logged_in:
                try:
                    qty = self.paper.lot_qty * self.paper.lots
                    prod = cfg.get("PRODUCT", "MIS")
                    live_legs = []  # paper legs with live orders successfully placed
                    for paper_leg, kk, pxx, sl_pts, sl_pct in paper_legs:
                        sym = self.kotak.find_option_symbol(kk, opt, expiry)
                        if not sym:
                            self.log(f"WARNING: no broker symbol for {kk}{opt} - removing phantom paper leg")
                            self.paper.close(paper_leg["id"], reason="no-broker-symbol")
                            continue
                        if " " in str(sym):
                            self.log(f"WARNING scrip search fell back to '{sym}' - "
                                     f"live SELL skipped for {kk}{opt}, removing phantom leg")
                            self.paper.close(paper_leg["id"], reason="bad-symbol")
                            continue
                        paper_leg["broker_sym"] = sym
                        # limit sell at LTP minus 0.5 concession for instant fill
                        sell_res = self.kotak.place_short(sym, qty, prod,
                                                          limit_price=max(round(pxx - 0.5, 1), 0.5))
                        sell_oid = self._extract_order_id(sell_res)
                        if sell_oid is None:
                            self.log(f"LIVE SELL {sym} rejected by broker ({sell_res}) - removing phantom leg")
                            self.paper.close(paper_leg["id"], reason="broker-reject")
                            continue
                        # broker-native SL buy the moment entry fills
                        sl_res = self.kotak.place_sl_for_short(sym, qty, pxx, prod,
                                                               sl_points=sl_pts or None,
                                                               sl_pct=sl_pct or None)
                        sl_oid = self._extract_order_id(sl_res.get("resp") if isinstance(sl_res, dict) else None)
                        paper_leg["broker_order_id"] = sell_oid
                        paper_leg["sl_order_id"] = sl_oid
                        if sl_oid:
                            self.kotak.sl_orders[sym] = sl_oid
                        live_legs.append(paper_leg)
                        self.log(f"LIVE SELL {sym} qty {qty} @ {pxx-0.5:.1f} order_id={sell_oid} "
                                 f"| SL trigger={sl_res['trigger']} limit={sl_res['limit']} order_id={sl_oid}")
                    # CRITICAL: if 2 legs were planned and only 1 succeeded, cover the successful leg
                    # to avoid an unintended one-sided short at the broker
                    if 0 < len(live_legs) < len(paper_legs):
                        self.log("LIVE: partial leg placement - covering successful leg to avoid one-sided short")
                        shut = [live_legs[0]]
                        self.paper.close(live_legs[0]["id"], reason="leg-failed")
                        self.record_closed(shut, "leg-failed")
                        self._live_cover_all(cfg, shut, "single-leg-fail")
                        return False
                    elif len(live_legs) == 0:
                        self.log("LIVE: order placement failed - no positions opened")
                        return False
                except Exception as e:
                    self.log(f"live sell failed: {e} - removing all paper legs for this entry")
                    for p, *_ in paper_legs:
                        try:
                            self.paper.close(p["id"], reason="live-error")
                        except Exception:
                            pass
                    return False
            else:
                self.log("live mode but Kotak not logged in - paper legs only, login first")
        return True

    def _maybe_telegram(self, cfg, force=False, note=""):
        now = time.time()
        if force or (now - self._last_tg >= 15*60):
            self._last_tg = now
            with self.lock:
                snap = dict(self.state)
                snap["note"] = note or snap.get("note","")
            txt = positions_text(snap)
            res = send_telegram(cfg.get("TELEGRAM_BOT_TOKEN",""),
                                cfg.get("TELEGRAM_CHAT_ID",""), txt)
            with self.lock:
                self.state["last_telegram"] = now_tz().strftime("%H:%M:%S") + (" OK" if res.get("ok") else f" ({res.get('error','fail')})")
            if res.get("ok"):
                self.log("telegram 15-min update sent")

    def _telegram(self, cfg, force=False, note=""):
        return self._maybe_telegram(cfg, force=force, note=note)


ENGINE = Engine()
