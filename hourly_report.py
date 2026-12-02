#!/usr/bin/env python3
"""Rapport technique horaire XAUUSD/SPX500 - OANDA Practice.

Aucun ordre n'est envoyé. Les signaux sont des scénarios techniques à valider.
"""
from __future__ import annotations

import os
import ssl
import smtplib
import logging
from datetime import datetime, timezone
from email.message import EmailMessage
from email.utils import formatdate
from io import BytesIO
from typing import Any

import pandas as pd
import plotly.graph_objects as go
from plotly.subplots import make_subplots
import pytz
from oandapyV20 import API
import oandapyV20.endpoints.instruments as instruments

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
LOG = logging.getLogger("hourly_report")
NY = pytz.timezone("America/New_York")
INSTRUMENTS = {"XAU_USD": "XAUUSD", "SPX500_USD": "SPX500"}
TIMEFRAMES = {"M5": "M5", "M30": "M30"}


def fetch_candles(client: API, symbol: str, granularity: str, count: int = 240) -> pd.DataFrame:
    req = instruments.InstrumentsCandles(
        instrument=symbol,
        params={"count": count, "granularity": granularity, "price": "M"},
    )
    client.request(req)
    rows = []
    for candle in req.response.get("candles", []):
        mid = candle.get("mid")
        if not mid:
            continue
        rows.append({
            "time": pd.to_datetime(candle["time"], utc=True).tz_convert(NY),
            "open": float(mid["o"]), "high": float(mid["h"]),
            "low": float(mid["l"]), "close": float(mid["c"]),
            "volume": int(candle.get("volume", 0)),
            "complete": bool(candle.get("complete", False)),
        })
    frame = pd.DataFrame(rows)
    if frame.empty:
        raise RuntimeError(f"OANDA n'a retourné aucune chandelle pour {symbol} {granularity}.")
    # Les calculs se font uniquement sur les chandelles clôturées.
    frame = frame.loc[frame["complete"]].reset_index(drop=True)
    if len(frame) < 60:
        raise RuntimeError(f"Données clôturées insuffisantes pour {symbol} {granularity} ({len(frame)} chandelles).")
    return add_indicators(frame)


def add_indicators(df: pd.DataFrame) -> pd.DataFrame:
    out = df.copy()
    prev = out["close"].shift(1)
    tr = pd.concat([
        out["high"] - out["low"],
        (out["high"] - prev).abs(),
        (out["low"] - prev).abs(),
    ], axis=1).max(axis=1)
    out["ATR14"] = tr.rolling(14).mean()
    out["EMA20"] = out["close"].ewm(span=20, adjust=False).mean()
    out["EMA50"] = out["close"].ewm(span=50, adjust=False).mean()
    return out


def confirmed_swings(df: pd.DataFrame, window: int = 3) -> list[dict[str, Any]]:
    swings: list[dict[str, Any]] = []
    # Exclure les window dernières chandelles : pivot confirmé à droite.
    for i in range(window, len(df) - window):
        left, right = df.iloc[i-window:i], df.iloc[i+1:i+window+1]
        hi, lo = float(df.iloc[i].high), float(df.iloc[i].low)
        if hi > float(left.high.max()) and hi >= float(right.high.max()):
            swings.append({"i": i, "kind": "HIGH", "price": hi, "time": df.iloc[i].time})
        if lo < float(left.low.min()) and lo <= float(right.low.min()):
            swings.append({"i": i, "kind": "LOW", "price": lo, "time": df.iloc[i].time})
    swings.sort(key=lambda p: p["i"])
    compact: list[dict[str, Any]] = []
    for p in swings:
        if not compact or compact[-1]["kind"] != p["kind"]:
            compact.append(p)
        else:
            is_extreme = p["price"] > compact[-1]["price"] if p["kind"] == "HIGH" else p["price"] < compact[-1]["price"]
            if is_extreme:
                compact[-1] = p
    return compact


def latest_fibonacci(df: pd.DataFrame) -> dict[str, Any] | None:
    swings = confirmed_swings(df)
    if len(swings) < 2:
        return None
    a, b = swings[-2], swings[-1]
    if a["kind"] == b["kind"]:
        return None
    atr = float(df.iloc[-1].ATR14)
    leg = abs(b["price"] - a["price"])
    if pd.isna(atr) or atr <= 0 or leg < 1.5 * atr:
        return None
    bullish = a["kind"] == "LOW" and b["kind"] == "HIGH"
    bearish = a["kind"] == "HIGH" and b["kind"] == "LOW"
    if not (bullish or bearish):
        return None
    direction = "BULL" if bullish else "BEAR"
    if bullish:
        levels = {r: b["price"] - leg * r for r in (0.0, 0.5, 0.618, 0.786, 1.0)}
        zone = (levels[0.618], levels[0.5])
    else:
        levels = {r: b["price"] + leg * r for r in (0.0, 0.5, 0.618, 0.786, 1.0)}
        zone = (levels[0.5], levels[0.618])
    return {"direction": direction, "origin": a, "endpoint": b, "levels": levels,
            "zone_low": min(zone), "zone_high": max(zone), "atr": atr}


def recent_fvg(df: pd.DataFrame, lookback: int = 30) -> dict[str, Any] | None:
    start = max(2, len(df) - lookback)
    found = []
    for i in range(start, len(df)):
        # FVG classique 3 chandelles : vide entre mèche de la chandelle 1 et 3.
        if float(df.iloc[i].low) > float(df.iloc[i-2].high):
            found.append({"direction": "BULL", "low": float(df.iloc[i-2].high),
                          "high": float(df.iloc[i].low), "index": i, "time": df.iloc[i].time})
        if float(df.iloc[i].high) < float(df.iloc[i-2].low):
            found.append({"direction": "BEAR", "low": float(df.iloc[i].high),
                          "high": float(df.iloc[i-2].low), "index": i, "time": df.iloc[i].time})
    # Retourne le FVG le plus récent encore non entièrement comblé.
    for zone in reversed(found):
        later = df.iloc[zone["index"] + 1:]
        if zone["direction"] == "BULL":
            filled = not later.empty and float(later.low.min()) <= zone["low"]
        else:
            filled = not later.empty and float(later.high.max()) >= zone["high"]
        if not filled:
            return zone
    return None


def detect_bos(df: pd.DataFrame, swings: list[dict[str, Any]]) -> str | None:
    if len(df) < 3:
        return None
    last_close = float(df.iloc[-1].close)
    prev_close = float(df.iloc[-2].close)
    highs = [s["price"] for s in swings if s["kind"] == "HIGH" and s["i"] < len(df)-2]
    lows = [s["price"] for s in swings if s["kind"] == "LOW" and s["i"] < len(df)-2]
    if highs and prev_close <= highs[-1] < last_close:
        return "BULL"
    if lows and prev_close >= lows[-1] > last_close:
        return "BEAR"
    return None


def analyse_pair(m30: pd.DataFrame, m5: pd.DataFrame) -> dict[str, Any]:
    fib30 = latest_fibonacci(m30)
    fib5 = latest_fibonacci(m5)
    swings5 = confirmed_swings(m5)
    bos5 = detect_bos(m5, swings5)
    fvg5 = recent_fvg(m5)
    last = m5.iloc[-1]
    price = float(last.close)
    atr = float(last.ATR14) if pd.notna(last.ATR14) else 0.0

    # Contexte M30 : sens du dernier swing confirmé, complété par la position EMA.
    if fib30:
        context = "HAUSSIER" if fib30["direction"] == "BULL" else "BAISSIER"
    else:
        context = "NEUTRE / NON DÉFINI"

    state, side, reason = "AUCUN SETUP", None, "Pas de confluence suffisante à cette heure."
    plan = None
    if fib5 and atr > 0:
        direction = fib5["direction"]
        recent = m5.iloc[max(0, len(m5)-9):]
        touched = bool(((recent.low <= fib5["zone_high"]) & (recent.high >= fib5["zone_low"])).any())
        candle_bull = float(last.close) > float(last.open)
        candle_bear = float(last.close) < float(last.open)
        prev_high = float(m5.iloc[-2].high)
        prev_low = float(m5.iloc[-2].low)
        aligned_fvg = bool(fvg5 and fvg5["direction"] == direction and fvg5["index"] >= len(m5)-12)
        if direction == "BULL":
            rejection = touched and candle_bull and price > prev_high
            side = "ACHAT"
        else:
            rejection = touched and candle_bear and price < prev_low
            side = "VENTE"
        # BOS et FVG renforcent la lecture; la clôture de rejet/rupture est le minimum.
        if (rejection and bos5 == direction and aligned_fvg
                and context == ("HAUSSIER" if direction == "BULL" else "BAISSIER")):
            state = "SETUP CONFIRMÉ — À VALIDER"
            reason = "Rejet Fibonacci + BOS M5 + FVG récent non comblé dans le même sens + contexte M30 aligné."
        elif rejection and bos5 == direction and not aligned_fvg:
            state = "STRUCTURE CONFIRMÉE — FVG MANQUANT"
            reason = "Le rejet Fibonacci et le BOS sont présents, mais aucun FVG récent non comblé dans le même sens ne confirme encore le setup."
        elif touched and ((candle_bull and direction == "BULL") or (candle_bear and direction == "BEAR")):
            state = "EN FORMATION — ATTENDRE BOS / RETEST"
            reason = "La zone Fibonacci a été visitée et une réaction apparaît, mais la confirmation structurelle complète manque."
        elif touched:
            state = "ZONE TESTÉE — AUCUNE CONFIRMATION"
            reason = "Le prix a visité la zone Fibonacci; attendre une clôture de rejet et une cassure de structure."
        else:
            state = "SURVEILLANCE — ATTENDRE RETRACEMENT"
            reason = "Dernier swing M5 détecté; le prix n'a pas encore confirmé de réaction dans la zone 50–61,8 %."

        if state == "SETUP CONFIRMÉ — À VALIDER":
            buffer = 0.2 * atr
            if direction == "BULL":
                entry = price
                stop = fib5["zone_low"] - buffer
                target = float(fib5["endpoint"]["price"])
                risk = entry - stop
                reward = target - entry
            else:
                entry = price
                stop = fib5["zone_high"] + buffer
                target = float(fib5["endpoint"]["price"])
                risk = stop - entry
                reward = entry - target
            rr = reward / risk if risk > 0 else 0.0
            # Refuser les niveaux si le swing cible n'offre pas au moins 1,5R.
            if risk > 0 and reward > 0 and rr >= 1.5:
                third = reward / 3.0
                if direction == "BULL":
                    tps = [entry + third, entry + 2*third, target]
                else:
                    tps = [entry - third, entry - 2*third, target]
                plan = {"side": side, "entry": entry, "sl": stop, "tps": tps, "rr_final": rr}
            else:
                state = "CONFIRMATION TECHNIQUE — RR INSUFFISANT"
                reason += f" Le swing cible ne donne que {rr:.2f}R; aucun plan chiffré proposé."
                side = None

    return {"context": context, "state": state, "side": side, "reason": reason,
            "price": price, "fib30": fib30, "fib5": fib5, "bos5": bos5,
            "fvg5": fvg5, "plan": plan, "m30": m30, "m5": m5}


def _fmt(value: float, symbol: str) -> str:
    decimals = 2 if symbol == "SPX500" else 3
    return f"{value:,.{decimals}f}"


def make_chart(df: pd.DataFrame, symbol: str, timeframe: str, analysis: dict[str, Any]) -> bytes:
    fib = analysis["fib30"] if timeframe == "M30" else analysis["fib5"]
    view = df.tail(100).copy()
    fig = make_subplots(rows=2, cols=1, shared_xaxes=True, row_heights=[0.78, 0.22], vertical_spacing=0.035)
    fig.add_trace(go.Candlestick(x=view.time, open=view.open, high=view.high, low=view.low, close=view.close,
                                 name="Prix", increasing_line_color="#16a36a", decreasing_line_color="#e05260"), row=1, col=1)
    fig.add_trace(go.Bar(x=view.time, y=view.volume, name="Volume", marker_color="rgba(130,150,175,0.45)"), row=2, col=1)
    fig.add_trace(go.Scatter(x=view.time, y=view.EMA20, name="EMA20", line=dict(color="#e6b84a", width=1)), row=1, col=1)
    fig.add_trace(go.Scatter(x=view.time, y=view.EMA50, name="EMA50", line=dict(color="#54a6e8", width=1)), row=1, col=1)

    if fib:
        x0, x1 = fib["origin"]["time"], view.time.iloc[-1]
        for ratio, color in [(0.0, "#f0f2f5"), (0.5, "#f5c542"), (0.618, "#32c7b0"), (0.786, "#a78bfa"), (1.0, "#f0f2f5")]:
            y = fib["levels"][ratio]
            fig.add_shape(type="line", x0=x0, x1=x1, y0=y, y1=y, line=dict(color=color, width=1.6, dash="dash" if ratio in (0.0, 1.0, 0.786) else "solid"), row=1, col=1)
            fig.add_annotation(x=x1, y=y, text=f"Fib {ratio:.3g} · {_fmt(y, symbol)}", showarrow=False, xanchor="left", font=dict(color=color, size=10), bgcolor="rgba(8,15,28,0.8)", row=1, col=1)
        fig.add_hrect(y0=fib["zone_low"], y1=fib["zone_high"], fillcolor="rgba(60,130,190,0.18)", line_width=0, row=1, col=1)
        fig.add_annotation(x=view.time.iloc[-1], y=(fib["zone_low"]+fib["zone_high"])/2,
                           text="ZONE FIB 50–61,8 %", showarrow=False, font=dict(color="#c5e5ff", size=11), row=1, col=1)

    fvg = analysis.get("fvg5") if timeframe == "M5" else None
    if fvg:
        fig.add_hrect(y0=fvg["low"], y1=fvg["high"], fillcolor="rgba(80,120,240,0.24)", line_color="rgba(100,160,255,0.8)", row=1, col=1)
        fig.add_annotation(x=view.time.iloc[-1], y=(fvg["low"]+fvg["high"])/2, text=f"FVG {fvg['direction']}", showarrow=False, font=dict(color="#b9d4ff", size=10), row=1, col=1)

    if timeframe == "M5" and analysis.get("plan"):
        p = analysis["plan"]
        levels = [("ENTRÉE", p["entry"], "#e8edf5"), ("SL", p["sl"], "#ef5967"),
                  ("TP1", p["tps"][0], "#70d69b"), ("TP2", p["tps"][1], "#70d69b"), ("TP3", p["tps"][2], "#70d69b")]
        for label, y, color in levels:
            fig.add_hline(y=y, line_dash="dot", line_color=color, line_width=1.5, row=1, col=1)
            fig.add_annotation(x=view.time.iloc[-1], y=y, text=f"{label} {_fmt(y, symbol)}", showarrow=False, xanchor="left", font=dict(color=color, size=10), bgcolor="rgba(8,15,28,0.88)", row=1, col=1)

    current = analysis["price"]
    fig.add_hline(y=current, line_dash="solid", line_color="#ffffff", opacity=0.5, row=1, col=1)
    fig.update_layout(template="plotly_dark", height=760, title=f"{symbol} — {timeframe} | {analysis['state']}",
                      margin=dict(l=35, r=100, t=65, b=35), xaxis_rangeslider_visible=False,
                      legend=dict(orientation="h", y=1.02, x=0), paper_bgcolor="#07111f", plot_bgcolor="#07111f")
    fig.update_yaxes(side="right", row=1, col=1)
    fig.update_xaxes(showgrid=True, gridcolor="rgba(150,170,195,0.12)")
    out = BytesIO()
    fig.write_image(out, format="png", width=1500, height=850, scale=1)
    return out.getvalue()


def build_email_report(oanda_token: str) -> tuple[EmailMessage, dict[str, Any]]:
    client = API(access_token=oanda_token, environment="practice")
    msg = EmailMessage()
    now = datetime.now(NY)
    msg["Subject"] = f"Rapport horaire XAUUSD / SPX500 — {now.strftime('%Y-%m-%d %H:%M')} Québec"
    msg["Date"] = formatdate(localtime=True)
    msg.set_content("Votre client courriel ne prend pas en charge le format HTML. Consultez les quatre graphiques intégrés au rapport.")
    analyses: dict[str, Any] = {}
    html_parts = [f"<h2>Rapport de marché — {now.strftime('%d/%m/%Y %H:%M')} (heure de New York / Québec)</h2>",
                  "<p>Source des prix : chandelles OANDA Practice clôturées. Analyse indicative; aucun ordre n'est envoyé.</p>"]
    image_counter = 0
    inline_images: list[tuple[str, bytes, str]] = []
    for symbol, label in INSTRUMENTS.items():
        try:
            m30 = fetch_candles(client, symbol, "M30")
            m5 = fetch_candles(client, symbol, "M5")
            a = analyse_pair(m30, m5)
            analyses[label] = a
            html_parts.append(f"<hr><h2>{label} — {a['state']}</h2><p><b>Contexte M30 :</b> {a['context']}<br><b>Prix M5 :</b> {_fmt(a['price'], label)}<br><b>Lecture :</b> {a['reason']}</p>")
            if a.get("fib5"):
                f = a["fib5"]
                html_parts.append(f"<p><b>Zone Fibonacci M5 50–61,8 % :</b> {_fmt(f['zone_low'], label)} à {_fmt(f['zone_high'], label)}</p>")
            if a.get("fvg5"):
                z = a["fvg5"]
                html_parts.append(f"<p><b>Dernier FVG M5 :</b> {z['direction']} — {_fmt(z['low'], label)} à {_fmt(z['high'], label)}</p>")
            if a.get("bos5"):
                html_parts.append(f"<p><b>BOS M5 récent :</b> {a['bos5']}</p>")
            if a.get("plan"):
                p = a["plan"]
                html_parts.append(f"<p><b>Plan indicatif {p['side']}</b><br>Entrée : {_fmt(p['entry'], label)} | SL : {_fmt(p['sl'], label)}<br>TP1 : {_fmt(p['tps'][0], label)} | TP2 : {_fmt(p['tps'][1], label)} | TP3 : {_fmt(p['tps'][2], label)}<br>RR jusqu'au TP3 : 1:{p['rr_final']:.2f}</p>")
            else:
                html_parts.append("<p><b>Aucun plan chiffré :</b> attendre une configuration répondant aux critères.</p>")
            for tf, frame in (("M30", m30), ("M5", m5)):
                png = make_chart(frame, label, tf, a)
                cid = f"chart{image_counter}@trading-report"
                image_counter += 1
                html_parts.append(f'<h3>{label} — {tf}</h3><p><img src="cid:{cid}" style="max-width:100%;height:auto"></p>')
                inline_images.append((cid, png, f"{label}_{tf}.png"))
        except Exception as exc:
            LOG.exception("Échec analyse %s", label)
            html_parts.append(f"<hr><h2>{label} — DONNÉES INDISPONIBLES</h2><p>{str(exc)}</p>")
    html_parts.append("<hr><p><small>Les scénarios sont des lectures techniques, pas des recommandations d'investissement. Vérifier le spread, l'heure de marché et le risque avant toute décision. Aucun ordre n'est envoyé par ce rapport.</small></p>")
    html = "<html><body style='font-family:Arial,sans-serif;background:#f5f7fa;color:#172033;padding:18px'>" + "".join(html_parts) + "</body></html>"
    # Alternative texte/HTML, puis images CID liées à la partie HTML.
    msg.add_alternative(html, subtype="html", charset="utf-8")
    html_part = msg.get_payload()[-1]
    for cid, png, filename in inline_images:
        html_part.add_related(png, maintype="image", subtype="png", cid=f"<{cid}>", filename=filename, disposition="inline")
    return msg, analyses


def send_email(message: EmailMessage, config: dict[str, str] | None = None) -> None:
    cfg = config or os.environ
    host = cfg["SMTP_SERVER"]
    port = int(cfg.get("SMTP_PORT") or "465")
    username = cfg["SMTP_USERNAME"]
    password = cfg["SMTP_PASSWORD"]
    sender = cfg["ALERT_EMAIL_FROM"]
    recipient = cfg["ALERT_EMAIL_TO"]
    message["From"] = sender
    message["To"] = recipient
    if port == 465:
        context = ssl.create_default_context()
        with smtplib.SMTP_SSL(host, port, context=context, timeout=40) as server:
            server.login(username, password)
            server.send_message(message)
    else:
        with smtplib.SMTP(host, port, timeout=40) as server:
            server.ehlo()
            server.starttls(context=ssl.create_default_context())
            server.ehlo()
            server.login(username, password)
            server.send_message(message)


def run_report(oanda_token: str, smtp_config: dict[str, str]) -> dict[str, Any]:
    """Génère puis envoie un rapport; utilisable depuis Streamlit ou GitHub Actions."""
    message, analyses = build_email_report(oanda_token)
    send_email(message, smtp_config)
    return analyses


def main() -> int:
    required = ["OANDA_ACCESS_TOKEN", "SMTP_SERVER", "SMTP_USERNAME", "SMTP_PASSWORD", "ALERT_EMAIL_FROM", "ALERT_EMAIL_TO"]
    missing = [key for key in required if not os.environ.get(key)]
    if missing:
        raise RuntimeError("Secrets GitHub manquants : " + ", ".join(missing))
    msg, analyses = build_email_report(os.environ["OANDA_ACCESS_TOKEN"])
    send_email(msg, os.environ)
    LOG.info("Rapport envoyé. Instruments analysés : %s", ", ".join(analyses.keys()) or "aucun")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
