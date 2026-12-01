"""Paper broker (simulation) + Kotak Neo live broker with same interface."""
import time
import uuid
from config import now_tz, get_tz


class PaperBroker:
    """Tracks short PUT/CALL legs. LTPs are NSE live-chain prints only - no model."""

    def __init__(self, lot_qty=75, lots=1):
        self.lot_qty = lot_qty
        self.lots = lots
        self.positions = []  # list of dicts
        self.realized = 0.0

    def open_short(self, opt, strike, expiry, premium, spot, tag):
        qty = -self.lot_qty * self.lots  # short
        pid = f"{tag}-{opt}-{strike}-{len(self.positions)}-{int(time.time())}"
        pos = {
            "id": pid, "symbol": f"NIFTY {expiry} {strike}{opt}",
            "opt": opt, "strike": strike, "expiry": str(expiry),
            "side": "SHORT", "qty": qty, "entry": float(premium),
            "entry_spot": round(float(spot), 2) if spot is not None else None,
            "ltp": float(premium), "pnl": 0.0, "tag": tag,
            "time": now_tz().strftime("%H:%M:%S"),
            "entry_time": now_tz().strftime("%H:%M:%S"),
            "live_ltp": True,  # entry print is live
        }
        self.positions.append(pos)
        return pos

    def update_mtm(self, spot=None):
        # Recompute P/L from stored (live) LTPs only. Live refresh happens in engine.
        mtm = self.realized
        for p in self.positions:
            p["pnl"] = round((p["entry"] - p["ltp"]) * abs(p["qty"]), 2)
            mtm += p["pnl"]
        return mtm

    def close(self, pid, ltp=None, reason=""):
        for i, p in enumerate(self.positions):
            if p["id"] == pid:
                exit_px = ltp if ltp is not None else p["ltp"]
                pnl = (p["entry"] - exit_px) * abs(p["qty"])
                self.realized += pnl
                shut = self.positions.pop(i) | {"exit": round(exit_px, 2),
                                                "exit_time": now_tz().strftime("%H:%M:%S"),
                                                "realized": round(pnl, 2),
                                                "exit_reason": reason}
                return shut
        return None

    def close_all(self):
        closed = []
        for p in list(self.positions):
            closed.append(self.close(p["id"]))
        return closed

    def check_sl(self, pos, sl_points=None, sl_pct=None):
        """True if SL breached for a SHORT leg."""
        if sl_points:
            if pos["ltp"] >= pos["entry"] + sl_points:
                return True
        if sl_pct:
            if pos["ltp"] >= pos["entry"] * (1 + sl_pct / 100.0):
                return True
        return False


class KotakBroker:
    """Thin wrapper over kotak-neo-api-v2. Falls back gracefully when not logged in."""

    def __init__(self, cfg):
        self.cfg = cfg
        self.client = None
        self.logged_in = False
        self.login_error = ""
        self.sl_orders = {}  # trading_symbol -> order_id
        self._token_cache = {}  # (strike, opt, expiry_str) -> numeric token
        self.paper = PaperBroker(
            lot_qty=int(float(cfg.get("NIFTY_LOT_QTY", 75))),
            lots=int(float(cfg.get("LOTS", 1))),
        )

    def _make_client(self, consumer_key: str):
        from neo_api_client import NeoAPI
        import httpx
        transport = httpx.HTTPTransport(
            local_address="0.0.0.0",
            http2=True,
            limits=httpx.Limits(max_connections=20, max_keepalive_connections=10),
        )
        return NeoAPI(
            environment=self.cfg.get("KOTAK_ENVIRONMENT", "prod"),
            consumer_key=consumer_key,
            transport=transport,
        )

    def ensure_data_client(self):
        """Initialize a read-only NeoAPI client (consumer_key only, no 2FA required)."""
        if self.client is not None:
            return self.client
        ck = str(self.cfg.get("KOTAK_CONSUMER_KEY", "")).strip()
        if not ck:
            return None
        try:
            self.client = self._make_client(ck)
            return self.client
        except Exception:
            return None

    def login(self, totp_code: str = ""):
        try:
            from neo_api_client import NeoAPI  # noqa: F401
        except ImportError:
            self.login_error = "kotakneoapi not installed. pip install git+https://github.com/Kotak-Neo/kotak-neo-api-v2.git@v2.0.2#egg=neo_api_client"
            return False, self.login_error
        try:
            import pyotp
            ck = self.cfg.get("KOTAK_CONSUMER_KEY", "")
            mob = self.cfg.get("KOTAK_MOBILE_NUMBER", "")
            ucc = self.cfg.get("KOTAK_UCC", "")
            mpin = self.cfg.get("KOTAK_MPIN", "")
            secret = self.cfg.get("KOTAK_TOTP_SECRET", "")
            if not (ck and mob and ucc and mpin):
                raise RuntimeError("Fill ConsumerKey / Mobile / UCC / MPIN on web page first.")
            if not totp_code and secret:
                totp_code = pyotp.TOTP(secret).now()
            if not totp_code:
                raise RuntimeError("TOTP required: enter current authenticator code on web page.")
            self.client = self._make_client(ck)
            r1 = self.client.totp_login(mobile_number=mob, ucc=ucc, totp=totp_code)
            if not isinstance(r1, dict) or r1.get("stat") == "Not_Ok" or "error" in r1 or "Error" in r1 or not isinstance(r1.get("data"), dict):
                raise RuntimeError(f"totp_login failed: {r1}")
            r2 = self.client.totp_validate(mpin=mpin)
            if not isinstance(r2, dict) or r2.get("stat") == "Not_Ok" or "error" in r2 or "Error" in r2 or not isinstance(r2.get("data"), dict):
                raise RuntimeError(f"totp_validate failed: {r2}")
            self.logged_in = True
            return True, "Kotak login OK"
        except Exception as e:
            self.login_error = str(e)
            self.logged_in = False
            return False, self.login_error

    # ---- live helpers (best-effort; paper-simulated MTM still shown) ----
    def _search_option_row(self, strike, opt, expiry_date):
        """Return matching NIFTY option row dict from Kotak scrip master, or None."""
        try:
            client = self.ensure_data_client()
            if not client:
                return None
            exp_fmt = expiry_date.strftime("%d%b%Y").upper()
            res = client.search_scrip(exchange_segment="nse_fo", symbol="NIFTY",
                                      expiry=exp_fmt, option_type="CE" if opt == "CE" else "PE",
                                      strike_price=str(strike))
            data = res if isinstance(res, list) else res.get("data", []) if isinstance(res, dict) else []
            if isinstance(data, list) and data:
                # search_scrip uses substring match on pSymbolName; prefer exact NIFTY match
                exact = [r for r in data if str(r.get("pSymbolName", "")).strip().upper() == "NIFTY"]
                return (exact or data)[0]
        except Exception:
            pass
        return None

    def find_option_symbol(self, strike, opt, expiry_date):
        """Search scrip master for NIFTY option trading symbol. Returns string symbol or None."""
        row = self._search_option_row(strike, opt, expiry_date)
        if not row:
            return None
        ts = (row.get("pTrdSymbol") or row.get("trading_symbol")
              or row.get("symbol") or row.get("tsym") or row.get("pSymbol"))
        if ts is not None:
            ts = str(ts).strip()
            # numeric value is an instrument token, not a real symbol string
            if ts and not ts.isdigit():
                return ts
        return None

    def find_option_token(self, strike, opt, expiry_date):
        """Return numeric instrument token (pSymbol) for NIFTY option, or None."""
        ckey = (int(strike), opt, str(expiry_date))
        if ckey in self._token_cache:
            return self._token_cache[ckey]
        row = self._search_option_row(strike, opt, expiry_date)
        if not row:
            return None
        tok = row.get("pSymbol") or row.get("instrument_token") or row.get("token")
        if tok is not None:
            tok = str(tok).strip()
            if tok.isdigit():
                self._token_cache[ckey] = tok
                return tok
        return None

    @staticmethod
    def _parse_quotes_ltps(res) -> dict:
        """Extract {str(token): float(ltp)} from Kotak Neo quotes() response."""
        rows = res if isinstance(res, list) else res.get("data", []) if isinstance(res, dict) else []
        out = {}
        if not isinstance(rows, list):
            return out
        for row in rows:
            if not isinstance(row, dict):
                continue
            tok = row.get("exchange_token") or row.get("instrument_token") or row.get("tk")
            ltp = row.get("ltp") or row.get("last_traded_price") or row.get("lp")
            if tok is not None and ltp is not None:
                try:
                    val = float(ltp)
                    if val > 0:
                        out[str(tok).strip()] = val
                except Exception:
                    pass
        return out

    def fetch_ltps_for_keys(self, items) -> dict:
        """Fetch live LTPs via Kotak quotes() for [(strike, opt, expiry_date), ...].
        Returns {(strike, opt): ltp}."""
        client = self.ensure_data_client()
        if not client or not items:
            return {}
        tok_map = {}
        tokens = []
        for strike, opt, exp_dt in items:
            tok = self.find_option_token(strike, opt, exp_dt)
            if tok:
                tok_map[str(tok)] = (strike, opt)
                tokens.append({"exchange_segment": "nse_fo", "instrument_token": str(tok)})
        if not tokens:
            return {}
        try:
            res = client.quotes(instrument_tokens=tokens[:50], quote_type="ltp")
            by_tok = self._parse_quotes_ltps(res)
            return {tok_map[t]: px for t, px in by_tok.items() if t in tok_map}
        except Exception:
            return {}

    def fetch_chain_ltps(self, opt: str, expiry_date, spot: float) -> dict:
        """Fallback live option LTPs via Kotak search_scrip + quotes() when NSE blocks with 403.
        Returns {(strike, opt): ltp} across OTM/near-ATM strikes around spot."""
        client = self.ensure_data_client()
        if not client:
            return {}
        try:
            from expiry_utils import round_strike
            exp_fmt = expiry_date.strftime("%d%b%Y").upper()
            res = client.search_scrip(
                exchange_segment="nse_fo",
                symbol="NIFTY",
                expiry=exp_fmt,
                option_type="CE" if opt == "CE" else "PE",
            )
            data = res if isinstance(res, list) else res.get("data", []) if isinstance(res, dict) else []
            if not isinstance(data, list) or not data:
                return {}
            atm = round_strike(spot, 50)
            lo = atm - 1300 if opt == "PE" else atm - 150
            hi = atm + 150 if opt == "PE" else atm + 1300
            tok_map = {}
            tokens = []
            for row in data:
                if str(row.get("pSymbolName", "")).strip().upper() != "NIFTY":
                    continue
                raw_k = row.get("dStrikePrice;") or row.get("dStrikePrice")
                tok = row.get("pSymbol")
                if raw_k is None or tok is None:
                    continue
                try:
                    k_val = int(round(float(raw_k) / 100.0))
                except Exception:
                    continue
                if lo <= k_val <= hi and str(tok).strip().isdigit():
                    t_str = str(tok).strip()
                    self._token_cache[(k_val, opt, str(expiry_date))] = t_str
                    tok_map[t_str] = (k_val, opt)
                    tokens.append({"exchange_segment": "nse_fo", "instrument_token": t_str})
            if not tokens:
                return {}
            # Sort closest to ATM first in case > 50 strikes
            tokens.sort(key=lambda x: abs(tok_map[x["instrument_token"]][0] - atm))
            q_res = client.quotes(instrument_tokens=tokens[:50], quote_type="ltp")
            by_tok = self._parse_quotes_ltps(q_res)
            return {tok_map[t]: px for t, px in by_tok.items() if t in tok_map}
        except Exception:
            return {}

    def fetch_option_candles(self, strike, opt, expiry_date, session_date, interval="5m", tz_name="Asia/Kolkata"):
        """Fetch today's/session's intraday OHLC option candles via Kotak Neo historical_data().
        Returns { 'HH:MM': {'open': float, 'high': float, 'low': float, 'close': float} }."""
        iv_map = {
            "1m": "1min", "3m": "3min", "5m": "5min", "10m": "10min",
            "15m": "15min", "30m": "30min", "60m": "60min", "1h": "60min", "1d": "D",
        }
        k_iv = iv_map.get(str(interval or "5m").strip().lower())
        if not k_iv:
            return {}
        client = self.ensure_data_client()
        tok = self.find_option_token(strike, opt, expiry_date)
        if not (client and tok):
            return {}
        try:
            d_str = session_date.strftime("%Y-%m-%d")
            res = client.historical_data(
                neosymbol=f"nse_fo|{tok}",
                interval=k_iv,
                from_date=d_str,
                to_date=d_str,
            )
        except Exception:
            return {}

        raw_candles = []
        if isinstance(res, dict):
            data = res.get("data")
            if isinstance(data, dict) and isinstance(data.get("candles"), list):
                raw_candles = data["candles"]
            elif isinstance(data, list):
                raw_candles = data
            elif isinstance(res.get("candles"), list):
                raw_candles = res["candles"]
        elif isinstance(res, list):
            raw_candles = res

        if not raw_candles:
            return {}

        import pandas as pd
        tz = get_tz(tz_name)
        out = {}
        for c in raw_candles:
            try:
                if isinstance(c, (list, tuple)) and len(c) >= 5:
                    ts_raw, o, h, l, cl = c[0], c[1], c[2], c[3], c[4]
                elif isinstance(c, dict):
                    ts_raw = c.get("time") or c.get("timestamp") or c.get("date")
                    o, h, l, cl = c.get("open"), c.get("high"), c.get("low"), c.get("close")
                else:
                    continue
                ts = pd.to_datetime(ts_raw, unit="s" if isinstance(ts_raw, (int, float)) else None)
                ts = ts.tz_localize(tz) if ts.tzinfo is None else ts.tz_convert(tz)
                if ts.date() != session_date and k_iv != "D":
                    continue
                out[ts.strftime("%H:%M")] = {
                    "open": float(o), "high": float(h), "low": float(l), "close": float(cl),
                }
            except Exception:
                continue
        return out

    @staticmethod
    def _tick(px):
        """Round price to valid NSE F&O 0.05 tick (>= 0.05)."""
        return round(round(max(float(px), 0.05) / 0.05) * 0.05, 2)

    @staticmethod
    def _unique_tag(kind: str = "") -> str:
        """Unique alphanumeric GuiOrdId (`ig`) per order so Kotak OMS doesn't reject duplicates."""
        return f"20SMA{kind}{uuid.uuid4().hex[:10].upper()}"

    def place_short(self, trading_symbol, qty, product="MIS", limit_price=None):
        """Limit sell (Kotak blocks MKT on stock options). limit defaults to 0.05 if unset."""
        px = self._tick(limit_price or 0.05)
        return self.client.place_order(
            exchange_segment="nse_fo", product=product, price=str(px),
            order_type="L", quantity=str(abs(qty)), validity="DAY",
            trading_symbol=trading_symbol, transaction_type="S",
            amo="NO", disclosed_quantity="0",
            trigger_price="0", tag=self._unique_tag("S"),
        )

    def place_cover(self, trading_symbol, qty, product="MIS", limit_price=None):
        """Limit buy to cover. Buffer handled by caller."""
        px = self._tick(limit_price or 0.05)
        return self.client.place_order(
            exchange_segment="nse_fo", product=product, price=str(px),
            order_type="L", quantity=str(abs(qty)), validity="DAY",
            trading_symbol=trading_symbol, transaction_type="B",
            amo="NO", disclosed_quantity="0",
            trigger_price="0", tag=self._unique_tag("X"),
        )

    def place_sl_for_short(self, trading_symbol, qty, entry_px, product="MIS",
                           sl_points=None, sl_pct=None):
        """Native broker SL-BUY resting in open orders from entry time.
        trigger = entry + points (LEG1) or entry*(1+pct) (LEG2). Limit = trigger + buffer."""
        entry = float(entry_px)
        if sl_points:
            trigger = entry + float(sl_points)
        elif sl_pct:
            trigger = entry * (1 + float(sl_pct) / 100.0)
        else:
            raise ValueError("sl_points or sl_pct required")
        trigger = self._tick(trigger)
        limit = self._tick(trigger * 1.02 + 0.5)  # buffer so SL-L doesn't miss in spike
        res = self.client.place_order(
            exchange_segment="nse_fo", product=product, price=str(limit),
            order_type="SL", quantity=str(abs(qty)), validity="DAY",
            trading_symbol=trading_symbol, transaction_type="B",
            amo="NO", disclosed_quantity="0",
            trigger_price=str(trigger), tag=self._unique_tag("SL"),
        )
        try:
            if isinstance(res, dict) and res.get("stat") != "Not_Ok":
                oid = res.get("nOrdNo") or res.get("orderId") or res.get("order_id")
                if oid:
                    self.sl_orders[trading_symbol] = str(oid)
        except Exception:
            pass
        return {"trigger": trigger, "limit": limit, "resp": res}

    def cancel_sl(self, trading_symbol):
        oid = self.sl_orders.pop(trading_symbol, None)
        if not oid:
            return {"skipped": "no SL tracked"}
        try:
            return self.client.cancel_order(order_id=str(oid))
        except Exception as e:
            return {"error": str(e)}

    def cancel_all_sls(self):
        out = {}
        for sym, oid in list(self.sl_orders.items()):
            try:
                out[sym] = self.client.cancel_order(order_id=str(oid))
            except Exception as e:
                out[sym] = str(e)
            self.sl_orders.pop(sym, None)
        return out
