"""Streamlit web dashboard for 20-SMA intraday option-selling (Kotak Neo live + paper).

Run with:
    streamlit run streamlit_app.py
"""
import altair as alt
import pandas as pd
import streamlit as st

from app import publish_ip
from config import CRED_KEYS, STRATEGY_KEYS, ensure_env, get_config, now_tz, save_config
from engine import ENGINE


st.set_page_config(
    page_title="20 SMA Intraday Option Selling",
    layout="wide",
)


@st.cache_resource
def init_runtime():
    """Initialize .env, publish IP, and auto-login once per Streamlit server process."""
    ensure_env()
    cfg = get_config()
    publish_ip("program started (streamlit)")
    if str(cfg.get("MODE", "paper")).strip().lower() == "live":
        ok, msg = ENGINE.auto_login_if_live(cfg)
        ENGINE.log(f"startup auto-login: {'OK' if ok else 'FAILED'} - {msg}")
    return ENGINE


def _snapshot():
    with ENGINE.lock:
        st_copy = dict(ENGINE.state)
        st_copy["positions"] = [dict(p) for p in st_copy.get("positions", [])]
        st_copy["closed"] = [dict(c) for c in st_copy.get("closed", [])]
        st_copy["logs"] = list(st_copy.get("logs", []))
    open_pnl = round(sum(p.get("pnl", 0) for p in st_copy["positions"]), 2)
    realised = round(ENGINE.paper.realized, 2)
    credit = sum(p.get("entry", 0) * abs(p.get("qty", 0)) for p in st_copy["positions"])
    credit += sum(c.get("entry", 0) * abs(c.get("qty", 0)) for c in st_copy["closed"])
    debit = sum(c.get("exit", 0) * abs(c.get("qty", 0)) for c in st_copy["closed"])
    summary = {
        "unrealised": open_pnl,
        "realised": realised,
        "net": round(realised + open_pnl, 2),
        "traded_value": round(credit - debit, 2),
    }
    return st_copy, summary


def _square_off():
    cfg = get_config()
    n = len(ENGINE.paper.positions)
    ENGINE._refresh_live_ltps(max_age_s=0)
    shut = ENGINE.paper.close_all()
    for s in shut:
        if s:
            s["exit_reason"] = "manual"
    ENGINE.record_closed(shut, "manual")
    if str(cfg.get("MODE", "paper")).strip().lower() == "live":
        ENGINE._live_cover_all(cfg, shut, "manual")
    with ENGINE.lock:
        ENGINE.state["positions"] = []
        ENGINE.state["day_pnl"] = ENGINE.paper.realized
    ENGINE.log(f"manual square-off {n} legs")


def build_nifty_chart(chart_data: dict):
    """Build an Altair candlestick + SMA + threshold-band + entry/exit marker chart."""
    candles = chart_data.get("candles") or []
    if not candles:
        return None
    cdf = pd.DataFrame(candles)
    cdf["color"] = cdf.apply(lambda r: "#16a34a" if r["close"] >= r["open"] else "#dc2626", axis=1)

    trades = chart_data.get("trades") or []
    y_vals = list(cdf["high"]) + list(cdf["low"])
    for col in ("upper", "lower"):
        y_vals.extend([v for v in cdf[col].dropna()])
    if trades:
        y_vals.extend([t["y"] for t in trades])
    y_min_raw, y_max_raw = min(y_vals), max(y_vals)
    pad = max((y_max_raw - y_min_raw) * 0.08, 10.0)
    y_domain = [round(y_min_raw - pad, 2), round(y_max_raw + pad, 2)]

    x_enc = alt.X(
        "time:N",
        sort=None,
        axis=alt.Axis(title=None, labelAngle=-40, labelOverlap=True),
    )
    y_scale = alt.Scale(domain=y_domain, zero=False)
    bar_w = max(3, min(12, int(650 / max(len(cdf), 1))))

    wick = alt.Chart(cdf).mark_rule(strokeWidth=1.2).encode(
        x=x_enc,
        y=alt.Y("low:Q", scale=y_scale, title="NIFTY 50"),
        y2="high:Q",
        color=alt.Color("color:N", scale=None, legend=None),
    )
    body = alt.Chart(cdf).mark_bar(size=bar_w).encode(
        x=x_enc,
        y=alt.Y("open:Q", scale=y_scale),
        y2="close:Q",
        color=alt.Color("color:N", scale=None, legend=None),
        tooltip=[
            alt.Tooltip("time:N", title="Time"),
            alt.Tooltip("open:Q", title="Open", format=".2f"),
            alt.Tooltip("high:Q", title="High", format=".2f"),
            alt.Tooltip("low:Q", title="Low", format=".2f"),
            alt.Tooltip("close:Q", title="Close", format=".2f"),
            alt.Tooltip("sma:Q", title="SMA", format=".2f"),
            alt.Tooltip("upper:Q", title="Upper Band", format=".2f"),
            alt.Tooltip("lower:Q", title="Lower Band", format=".2f"),
        ],
    )
    layers = [wick, body]

    sdf = cdf.dropna(subset=["sma", "upper", "lower"])
    if len(sdf) > 0:
        band_area = alt.Chart(sdf).mark_area(opacity=0.08, color="#3b82f6").encode(
            x=x_enc,
            y=alt.Y("lower:Q", scale=y_scale),
            y2="upper:Q",
        )
        upper_line = alt.Chart(sdf).mark_line(color="#3b82f6", strokeWidth=1.2).encode(
            x=x_enc,
            y=alt.Y("upper:Q", scale=y_scale),
        )
        lower_line = alt.Chart(sdf).mark_line(color="#3b82f6", strokeWidth=1.2).encode(
            x=x_enc,
            y=alt.Y("lower:Q", scale=y_scale),
        )
        sma_line = alt.Chart(sdf).mark_line(color="#f59e0b", strokeWidth=2.0).encode(
            x=x_enc,
            y=alt.Y("sma:Q", scale=y_scale),
        )
        layers = [band_area, upper_line, lower_line, sma_line] + layers

    if trades:
        tdf = pd.DataFrame(trades)
        pts = alt.Chart(tdf).mark_point(filled=True, size=150, opacity=1.0).encode(
            x=x_enc,
            y=alt.Y("y:Q", scale=y_scale),
            shape=alt.Shape("shape:N", scale=None, legend=None),
            color=alt.Color("color:N", scale=None, legend=None),
            tooltip=[
                alt.Tooltip("kind:N", title="Action"),
                alt.Tooltip("symbol:N", title="Contract"),
                alt.Tooltip("price:Q", title="Option Price", format=".2f"),
                alt.Tooltip("hhmm:N", title="Time"),
                alt.Tooltip("reason:N", title="Reason"),
                alt.Tooltip("pnl:Q", title="P/L", format=".2f"),
            ],
        )
        layers.append(pts)
        for is_above, dy in ((True, -12), (False, 14)):
            sub = tdf[tdf["above"] == is_above]
            if len(sub) > 0:
                txt = alt.Chart(sub).mark_text(
                    fontSize=10,
                    fontWeight="bold",
                    dy=dy,
                ).encode(
                    x=x_enc,
                    y=alt.Y("y:Q", scale=y_scale),
                    text="label:N",
                    color=alt.Color("color:N", scale=None, legend=None),
                )
                layers.append(txt)

    return alt.layer(*layers).properties(height=380).interactive(bind_y=False)


def _live_decorator(fn):
    if hasattr(st, "fragment"):
        return st.fragment(run_every=2)(fn)
    return fn


@_live_decorator
def render_live_dashboard():
    snap, summary = _snapshot()
    running_txt = "RUNNING" if snap.get("running") else "STOPPED"
    sig = snap.get("signal", "FLAT")
    ip_txt = (snap.get("ip_public") or "-") + (
        f" / {snap['ip_local']}" if snap.get("ip_local") else ""
    )

    c1, c2, c3, c4, c5, c6 = st.columns(6)
    c1.metric("Engine", running_txt, delta=str(snap.get("mode", "paper")).upper())
    c2.metric("Signal", sig, delta=snap.get("timeframe", "-"))
    c3.metric("NIFTY Spot", f"{snap.get('spot', 0.0):.2f}")
    c4.metric("SMA", f"{snap.get('sma', 0.0):.2f}")
    c5.metric("Expiry", snap.get("expiry") or "-")
    c6.metric("Funds", snap.get("funds_summary") or "-")

    st.caption(
        f"Note: {snap.get('note') or '-'}  |  IP: `{ip_txt}`  |  "
        f"Kotak: {'LOGGED-IN' if snap.get('kotak_logged_in') else 'NOT LOGGED IN'} "
        f"({snap.get('kotak_msg') or '-'})"
    )

    p1, p2, p3, p4 = st.columns(4)
    p1.metric("Profit / Loss", f"{summary['net']:+.2f}")
    p2.metric("Unrealised P/L", f"{summary['unrealised']:+.2f}")
    p3.metric("Realised P/L", f"{summary['realised']:+.2f}")
    p4.metric("Net traded value", f"{summary['traded_value']:.2f}")

    if not hasattr(ENGINE, "get_chart_data"):
        if not getattr(ENGINE, "running", False):
            import importlib
            import config as _cfg_mod
            import strategy as _strategy_mod
            import engine as _engine_mod
            importlib.reload(_cfg_mod)
            importlib.reload(_strategy_mod)
            importlib.reload(_engine_mod)
            st.cache_resource.clear()
            st.rerun()
        st.warning("Code updated while engine is running — stop engine & press 'C' (Clear cache) or Reboot app to load chart.")
    else:
        chart_data = ENGINE.get_chart_data(get_config())
        sess_lbl = "Today" if chart_data.get("is_today") else f"Latest session ({chart_data.get('session_date')})"
        st.subheader(
            f"NIFTY 50 Index ({chart_data.get('timeframe')}) · "
            f"SMA({chart_data.get('sma_period')}) ± {chart_data.get('threshold_pct')}% · {sess_lbl}"
        )
        chart_obj = build_nifty_chart(chart_data)
        if chart_obj is not None:
            st.altair_chart(chart_obj, use_container_width=True)
        else:
            st.info(chart_data.get("error") or "Waiting for NIFTY chart data...")

    st.subheader("Today's Positions (Open + Closed)")
    rows = []
    for p in snap["positions"]:
        oid = f" oid:{p['broker_order_id']}" if p.get("broker_order_id") else ""
        sloid = f" sl:{p['sl_order_id']}" if p.get("sl_order_id") else ""
        ltp_str = f"{p.get('ltp', '-')}{'' if p.get('live_ltp', True) else ' *'}"
        rows.append(
            {
                "Name": p.get("symbol", "-"),
                "Type": f"OPEN {p.get('tag', '')}{oid}{sloid}".strip(),
                "Qty": p.get("qty", 0),
                "Avg.cost": p.get("entry", 0),
                "LTP": ltp_str,
                "Entry time": p.get("entry_time") or p.get("time") or "-",
                "Exit time": "-",
                "Profit/loss": round(float(p.get("pnl", 0)), 2),
            }
        )
    for c in snap["closed"]:
        rows.append(
            {
                "Name": c.get("symbol", "-"),
                "Type": f"CLOSED {c.get('exit_reason', '')}".strip(),
                "Qty": 0,
                "Avg.cost": c.get("entry", 0),
                "LTP": c.get("exit", "-"),
                "Entry time": c.get("entry_time") or c.get("time") or "-",
                "Exit time": c.get("exit_time") or "-",
                "Profit/loss": round(float(c.get("realized", 0)), 2),
            }
        )
    if rows:
        st.dataframe(rows, use_container_width=True, hide_index=True)
    else:
        st.info("No trades today.")

    st.caption(
        f"LTP as of {snap.get('ltp_time', '-')}  |  "
        f"Telegram last: {snap.get('last_telegram', '-')} (auto every 15 min)  |  "
        f"UI refreshed: {now_tz().strftime('%H:%M:%S')}"
    )

    st.subheader("Engine Logs")
    logs = "\n".join(snap["logs"]) if snap["logs"] else "(no logs yet)"
    st.code(logs, language="text")


def main():
    init_runtime()
    st.title("20 SMA Intraday Option Selling")
    st.caption("NIFTY spot SMA | Kotak Neo Live + Paper | Streamlit Dashboard")

    b1, b2, b3, b4 = st.columns([1, 1, 1, 3])
    if b1.button("▶ Start", type="primary", use_container_width=True):
        publish_ip("strategy started (streamlit)")
        ENGINE.start(get_config())
        st.rerun()
    if b2.button("⏹ Stop", use_container_width=True):
        ENGINE.stop()
        st.rerun()
    if b3.button("Square-off", use_container_width=True):
        _square_off()
        st.rerun()
    if not hasattr(st, "fragment") and b4.button("🔄 Refresh"):
        st.rerun()

    render_live_dashboard()

    cfg = get_config()
    with st.expander("Strategy & Session Settings (.env)", expanded=False):
        with st.form("strategy_form"):
            col1, col2, col3 = st.columns(3)
            edited = {}
            tf_opts = ["1m", "2m", "5m", "15m", "30m", "1h", "1d"]
            cur_tf = cfg.get("TIMEFRAME", "5m")
            if cur_tf not in tf_opts:
                tf_opts = [cur_tf] + tf_opts

            with col1:
                edited["MODE"] = st.selectbox("MODE", ["paper", "live"], index=0 if cfg.get("MODE", "paper") == "paper" else 1)
                edited["TIMEZONE"] = st.text_input("TIMEZONE", cfg.get("TIMEZONE", "Asia/Kolkata"))
                edited["ENTRY_TIME"] = st.text_input("ENTRY_TIME", cfg.get("ENTRY_TIME", "09:16"))
                edited["EXIT_TIME"] = st.text_input("EXIT_TIME", cfg.get("EXIT_TIME", "15:10"))
                edited["TIMEFRAME"] = st.selectbox("TIMEFRAME", tf_opts, index=tf_opts.index(cur_tf))
                edited["SMA_PERIOD"] = st.text_input("SMA_PERIOD", cfg.get("SMA_PERIOD", "20"))
                edited["SMA_THRESHOLD_PCT"] = st.text_input("SMA_THRESHOLD_PCT", cfg.get("SMA_THRESHOLD_PCT", "0.1"))
            with col2:
                leg_opts = ["BOTH", "LEG1", "LEG2"]
                cur_leg = str(cfg.get("ACTIVE_LEGS", "BOTH")).strip().upper()
                if cur_leg not in leg_opts:
                    cur_leg = "BOTH"
                edited["ACTIVE_LEGS"] = st.selectbox("ACTIVE_LEGS", leg_opts, index=leg_opts.index(cur_leg))
                edited["PRODUCT"] = st.selectbox("PRODUCT", ["MIS", "NRML"], index=0 if cfg.get("PRODUCT", "MIS") == "MIS" else 1)
                edited["SHORT_PREMIUM_1"] = st.text_input("SHORT_PREMIUM_1 (LEG1)", cfg.get("SHORT_PREMIUM_1", "50"))
                edited["SL_POINTS_1"] = st.text_input("SL_POINTS_1 (LEG1)", cfg.get("SL_POINTS_1", "15"))
                edited["SHORT_PREMIUM_2"] = st.text_input("SHORT_PREMIUM_2 (LEG2)", cfg.get("SHORT_PREMIUM_2", "30"))
                edited["SL_PCT_2"] = st.text_input("SL_PCT_2 (LEG2)", cfg.get("SL_PCT_2", "25"))
            with col3:
                edited["LOTS"] = st.text_input("LOTS", cfg.get("LOTS", "1"))
                edited["NIFTY_LOT_QTY"] = st.text_input("NIFTY_LOT_QTY", cfg.get("NIFTY_LOT_QTY", "75"))
                edited["EXPIRY_WEEKDAY"] = st.text_input("EXPIRY_WEEKDAY (1=Tue, 3=Thu)", cfg.get("EXPIRY_WEEKDAY", "1"))
                nw = str(cfg.get("USE_NEXT_WEEKLY", "True")).lower() in ("1", "true", "yes")
                edited["USE_NEXT_WEEKLY"] = st.selectbox("USE_NEXT_WEEKLY", ["True", "False"], index=0 if nw else 1)
                edited["LTP_REFRESH_SEC"] = st.text_input("LTP_REFRESH_SEC", cfg.get("LTP_REFRESH_SEC", "45"))
                co = str(cfg.get("CONSOLE_ONLY", "False")).lower() in ("1", "true", "yes")
                edited["CONSOLE_ONLY"] = st.selectbox("CONSOLE_ONLY", ["False", "True"], index=1 if co else 0)

            if st.form_submit_button("💾 Save Strategy Settings"):
                save_config({k: edited[k] for k in STRATEGY_KEYS if k in edited})
                ENGINE.log("strategy settings saved from streamlit")
                st.success("Saved strategy settings to .env")

    with st.expander("Kotak Neo & Telegram Credentials (.env)", expanded=False):
        with st.form("creds_form"):
            c1, c2, c3 = st.columns(3)
            creds = {}
            secret_keys = {
                "KOTAK_CONSUMER_KEY",
                "KOTAK_CONSUMER_SECRET",
                "KOTAK_MPIN",
                "KOTAK_TOTP_SECRET",
                "TELEGRAM_BOT_TOKEN",
            }
            cols = [c1, c2, c3]
            for idx, key in enumerate(CRED_KEYS):
                with cols[idx % 3]:
                    creds[key] = st.text_input(
                        key,
                        value=cfg.get(key, ""),
                        type="password" if key in secret_keys else "default",
                    )
            manual_totp = st.text_input("Manual 6-digit TOTP (optional if KOTAK_TOTP_SECRET set)", value="")
            b_save, b_login = st.columns(2)
            save_clicked = b_save.form_submit_button("💾 Save Credentials")
            login_clicked = b_login.form_submit_button("🔐 Save & Kotak Login")

            if save_clicked or login_clicked:
                save_config(creds)
                ENGINE.log("credentials saved from streamlit")
                if save_clicked and not login_clicked:
                    st.success("Saved credentials to .env")
            if login_clicked:
                ok, msg = ENGINE.kotak_login(manual_totp.strip())
                if ok:
                    st.success(f"{msg} | Funds: {ENGINE.state.get('funds_summary', '-')}")
                else:
                    st.error(f"Kotak login failed: {msg}")


if __name__ == "__main__":
    main()
