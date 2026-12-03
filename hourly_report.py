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
CHART_VERSION = "PLAN VISUEL V2"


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
            # Ne pas proposer un plan si le prix a déjà trop quitté la zone.
            entry_low = float(fib5["zone_low"])
            entry_high = float(fib5["zone_high"])
            max_extension = 0.25 * atr
            too_late = (
                (direction == "BULL" and price > entry_high + max_extension)
                or (direction == "BEAR" and price < entry_low - max_extension)
            )
            if too_late:
                state = "CONFIRMATION TROP TARDIVE — ATTENDRE UN RETEST"
                reason += " Le prix est déjà trop éloigné de la zone d'entrée; aucun prix à poursuivre."
            else:
                buffer = 0.25 * atr

                if direction == "BULL":
                    stop = entry_low - buffer
                    risk = entry_high - stop  # risque conservateur depuis le bord haut de la zone
                    candidates = [
                        float(s["price"]) for s in confirmed_swings(m30) + confirmed_swings(m5)
                        if s["kind"] == "HIGH" and float(s["price"]) > entry_high
                    ]
                    endpoint = float(fib5["endpoint"]["price"])
                    if endpoint > entry_high:
                        candidates.append(endpoint)
                    candidates = sorted(set(candidates))
                    fallback = [entry_high + risk * r for r in (1.5, 2.0, 3.0)]
                else:
                    stop = entry_high + buffer
                    risk = stop - entry_low
                    candidates = [
                        float(s["price"]) for s in confirmed_swings(m30) + confirmed_swings(m5)
                        if s["kind"] == "LOW" and float(s["price"]) < entry_low
                    ]
                    endpoint = float(fib5["endpoint"]["price"])
                    if endpoint < entry_low:
                        candidates.append(endpoint)
                    candidates = sorted(set(candidates), reverse=True)
                    fallback = [entry_low - risk * r for r in (1.5, 2.0, 3.0)]

                # Les niveaux structurels sont prioritaires; les objectifs R complètent
                # uniquement les niveaux manquants pour conserver TP1 / TP2 / TP3.
                tps = []
                for target_level in candidates:
                    if not tps or abs(target_level - tps[-1]) > atr * 0.20:
                        tps.append(target_level)
                    if len(tps) == 3:
                        break
                for target_level in fallback:
                    if len(tps) >= 3:
                        break
                    if not tps or all(abs(target_level - existing) > atr * 0.20 for existing in tps):
                        tps.append(target_level)

                if direction == "BULL":
                    rr_final = (tps[-1] - entry_high) / risk if risk > 0 else 0.0
                else:
                    rr_final = (entry_low - tps[-1]) / risk if risk > 0 else 0.0

                if risk > 0 and len(tps) == 3 and rr_final >= 1.5:
                    plan = {
                        "side": side, "entry_low": entry_low, "entry_high": entry_high,
                        "sl": stop, "tps": tps, "rr_final": rr_final,
                        "risk_per_unit": risk,
                    }
                    reason += " Zone d'entrée = retracement Fibonacci 50–61,8 %; objectifs prioritaires sur les swings confirmés."
                else:
                    state = "CONFIRMATION TECHNIQUE — PLAN INCOMPLET"
                    reason += " Les niveaux structurels ne permettent pas de construire trois objectifs avec un RR final d'au moins 1,5; aucun plan complet proposé."
                    side = None

    return {"context": context, "state": state, "side": side, "reason": reason,
            "price": price, "fib30": fib30, "fib5": fib5, "bos5": bos5,
            "fvg5": fvg5, "plan": plan, "m30": m30, "m5": m5}


def _fmt(value: float, symbol: str) -> str:
    decimals = 2 if symbol == "SPX500" else 3
    return f"{value:,.{decimals}f}"


def _nearby_swing_zones(df: pd.DataFrame, symbol: str) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    """Construit des zones S/R à partir de swings confirmés récents, sans niveaux arbitraires."""
    swings = confirmed_swings(df)
    atr = float(df.iloc[-1].ATR14) if pd.notna(df.iloc[-1].ATR14) else 0.0
    if atr <= 0:
        return [], []

    recent = [s for s in swings if s["i"] >= max(0, len(df) - 120)]
    price = float(df.iloc[-1].close)
    tolerance = atr * 0.30

    def cluster(kind: str, above: bool) -> list[dict[str, Any]]:
        candidates = [
            s for s in recent
            if s["kind"] == kind and ((s["price"] > price) if above else (s["price"] < price))
        ]
        candidates.sort(key=lambda s: abs(s["price"] - price))
        groups: list[list[dict[str, Any]]] = []
        for swing in candidates:
            match = next((g for g in groups if abs(
                swing["price"] - sum(x["price"] for x in g) / len(g)
            ) <= tolerance), None)
            if match is None:
                groups.append([swing])
            else:
                match.append(swing)
        zones = []
        for group in groups[:2]:
            center = sum(x["price"] for x in group) / len(group)
            zones.append({
                "low": center - tolerance * 0.35,
                "high": center + tolerance * 0.35,
                "center": center,
                "touches": len(group),
                "kind": kind,
            })
        return zones

    return cluster("LOW", False), cluster("HIGH", True)


def _add_chart_label(fig: go.Figure, x: Any, y: float, text: str, color: str,
                     row: int = 1, col: int = 1, size: int = 11) -> None:
    fig.add_annotation(
        x=x, y=y, text=text, showarrow=False, xanchor="left",
        font=dict(color=color, size=size, family="Arial"),
        bgcolor="rgba(7,17,31,0.88)", bordercolor=color,
        borderwidth=1, borderpad=4, row=row, col=col,
    )


def make_chart(df: pd.DataFrame, symbol: str, timeframe: str, analysis: dict[str, Any]) -> bytes:
    """Graphique de plan de trading : zones, swings, niveaux et scénarios lisibles."""
    fib = analysis["fib30"] if timeframe == "M30" else analysis["fib5"]
    view = df.tail(90).copy()
    support_zones, resistance_zones = _nearby_swing_zones(df, symbol)
    current = float(analysis["price"])
    last = view.iloc[-1]
    fvg = analysis.get("fvg5") if timeframe == "M5" else None

    fig = make_subplots(
        rows=2, cols=1, shared_xaxes=True,
        row_heights=[0.84, 0.16], vertical_spacing=0.025,
    )

    fig.add_trace(
        go.Candlestick(
            x=view.time, open=view.open, high=view.high, low=view.low, close=view.close,
            name="Chandelles OANDA",
            increasing_line_color="#159b62", decreasing_line_color="#e34f5f",
            increasing_fillcolor="#159b62", decreasing_fillcolor="#e34f5f",
            whiskerwidth=0.55,
        ), row=1, col=1,
    )
    fig.add_trace(
        go.Bar(x=view.time, y=view.volume, name="Volume",
               marker_color="rgba(125,153,185,0.42)"),
        row=2, col=1,
    )

    # Moyennes mobiles discrètes : elles restent secondaires au plan de prix.
    fig.add_trace(go.Scatter(
        x=view.time, y=view.EMA20, name="EMA20",
        line=dict(color="#d7ad48", width=1.1), opacity=0.75,
    ), row=1, col=1)
    fig.add_trace(go.Scatter(
        x=view.time, y=view.EMA50, name="EMA50",
        line=dict(color="#4c9ed9", width=1.1), opacity=0.65,
    ), row=1, col=1)

    # Zones support/demande et résistance/offre dérivées des swings confirmés.
    for zone in support_zones:
        fig.add_hrect(
            y0=zone["low"], y1=zone["high"],
            fillcolor="rgba(44,132,219,0.22)",
            line=dict(color="rgba(75,157,238,0.70)", width=1),
            row=1, col=1,
        )
        _add_chart_label(
            fig, view.time.iloc[-1], zone["center"],
            "SUPPORT / DEMANDE", "#a9d6ff", size=10,
        )
    for zone in resistance_zones:
        fig.add_hrect(
            y0=zone["low"], y1=zone["high"],
            fillcolor="rgba(225,76,91,0.17)",
            line=dict(color="rgba(236,105,116,0.72)", width=1),
            row=1, col=1,
        )
        _add_chart_label(
            fig, view.time.iloc[-1], zone["center"],
            "RÉSISTANCE / OFFRE", "#ffb6bd", size=10,
        )

    # Dernier Fibonacci valide uniquement, avec niveaux essentiels 0 / 50 / 61,8 / 100.
    if fib:
        x0 = fib["origin"]["time"]
        x1 = view.time.iloc[-1]
        colors = {0.0: "#e7edf5", 0.5: "#f1c75b", 0.618: "#49c6b0", 1.0: "#e7edf5"}
        for ratio in (0.0, 0.5, 0.618, 1.0):
            y = float(fib["levels"][ratio])
            fig.add_shape(
                type="line", x0=x0, x1=x1, y0=y, y1=y,
                line=dict(color=colors[ratio], width=1.5,
                          dash="dash" if ratio in (0.0, 1.0) else "solid"),
                row=1, col=1,
            )
            _add_chart_label(
                fig, x1, y, f"{ratio:g}  ·  {_fmt(y, symbol)}",
                colors[ratio], size=10,
            )
        fig.add_hrect(
            y0=fib["zone_low"], y1=fib["zone_high"],
            fillcolor="rgba(48,128,205,0.24)",
            line=dict(color="rgba(70,153,226,0.85)", width=1.2),
            row=1, col=1,
        )
        zone_mid = (fib["zone_low"] + fib["zone_high"]) / 2
        _add_chart_label(
            fig, x1, zone_mid,
            "ZONE FIBONACCI 50–61,8 %", "#c5e5ff", size=11,
        )
        fig.add_annotation(
            x=fib["endpoint"]["time"], y=float(fib["endpoint"]["price"]),
            text="Sommet récent" if fib["direction"] == "BULL" else "Creux récent",
            showarrow=True, arrowhead=2, arrowsize=1, arrowwidth=1.5,
            arrowcolor="#65a9ed", ax=0, ay=-42,
            font=dict(color="#ffffff", size=11),
            bgcolor="rgba(18,67,120,0.95)", bordercolor="#65a9ed",
            borderwidth=1, borderpad=5, row=1, col=1,
        )

    if fvg:
        fig.add_hrect(
            y0=fvg["low"], y1=fvg["high"],
            fillcolor="rgba(108,105,220,0.18)",
            line=dict(color="rgba(148,143,255,0.8)", width=1, dash="dot"),
            row=1, col=1,
        )
        _add_chart_label(
            fig, view.time.iloc[-1], (fvg["low"] + fvg["high"]) / 2,
            f"FVG {fvg['direction']}", "#c9c5ff", size=10,
        )

    # Plan chiffré uniquement lorsque l'analyse a confirmé un setup avec RR suffisant.
    plan = analysis.get("plan") if timeframe == "M5" else None
    if plan:
        fig.add_hrect(
            y0=plan["entry_low"], y1=plan["entry_high"],
            fillcolor="rgba(244,177,55,0.28)",
            line=dict(color="rgba(230,157,36,0.95)", width=1.6),
            row=1, col=1,
        )
        _add_chart_label(
            fig, view.time.iloc[-1], (plan["entry_low"] + plan["entry_high"]) / 2,
            f"ZONE D'ENTRÉE  {_fmt(plan['entry_low'], symbol)} – {_fmt(plan['entry_high'], symbol)}",
            "#ffd37b", size=11,
        )
        plan_levels = [
            ("STOP-LOSS", plan["sl"], "#f06470"),
            ("TP1", plan["tps"][0], "#70d69b"),
            ("TP2", plan["tps"][1], "#70d69b"),
            ("TP3", plan["tps"][2], "#70d69b"),
        ]
        for label, level, color in plan_levels:
            fig.add_hline(y=level, line_dash="dash", line_color=color,
                          line_width=1.6, row=1, col=1)
            _add_chart_label(
                fig, view.time.iloc[-1], level,
                f"{label}  {_fmt(level, symbol)}", color, size=10,
            )

    # Prix courant : ligne discrète, sans bandeau vert intrusif.
    fig.add_hline(
        y=current, line_dash="dot", line_color="#dce6f2",
        opacity=0.55, line_width=1, row=1, col=1,
    )

    # Panneaux de scénario à droite, inspirés du visuel fourni.
    bullish_context = analysis["context"] == "HAUSSIER"
    bearish_context = analysis["context"] == "BAISSIER"
    if plan and plan["side"] == "ACHAT":
        bull_text = "✓ Contexte M30 haussier<br>✓ Rejet + BOS + FVG confirmés<br>✓ Entrée conditionnelle chiffrée<br>✓ SL et objectifs affichés"
    elif bullish_context:
        bull_text = "✓ Biais M30 haussier<br>• Attendre le retour en zone bleue<br>• Exiger rejet + BOS M5<br>• FVG dans le même sens requis"
    else:
        bull_text = "• Pas de contexte haussier confirmé<br>• Attendre une structure claire<br>• Aucune entrée d'achat proposée"

    if plan and plan["side"] == "VENTE":
        bear_text = "✓ Contexte M30 baissier<br>✓ Rejet + BOS + FVG confirmés<br>✓ Entrée conditionnelle chiffrée<br>✓ SL et objectifs affichés"
    elif bearish_context:
        bear_text = "✓ Biais M30 baissier<br>• Attendre le retour en zone<br>• Exiger rejet + BOS M5<br>• FVG dans le même sens requis"
    else:
        bear_text = "• Pas de contexte baissier confirmé<br>• Attendre une structure claire<br>• Aucune entrée de vente proposée"

    no_entry = not plan
    panel_x = 1.015
    fig.add_annotation(
        x=panel_x, y=0.94, xref="paper", yref="paper",
        text=f"<b>SCÉNARIO HAUSSIER</b><br>{bull_text}",
        showarrow=False, xanchor="left", align="left",
        font=dict(size=11, color="#155b39"),
        bgcolor="rgba(224,247,233,0.98)", bordercolor="#159b62",
        borderwidth=2, borderpad=9,
    )
    fig.add_annotation(
        x=panel_x, y=0.62, xref="paper", yref="paper",
        text=f"<b>SCÉNARIO BAISSIER</b><br>{bear_text}",
        showarrow=False, xanchor="left", align="left",
        font=dict(size=11, color="#8d2631"),
        bgcolor="rgba(255,231,233,0.98)", bordercolor="#df5966",
        borderwidth=2, borderpad=9,
    )
    if no_entry:
        warning = "PAS D’ENTRÉE ICI<br>Attendre les confirmations M5.<br>Aucun plan chiffré valide pour le moment."
    else:
        warning = "PLAN CONDITIONNEL<br>Valider le prix, le spread<br>et la confirmation avant toute décision."
    fig.add_annotation(
        x=panel_x, y=0.38, xref="paper", yref="paper",
        text=f"<b>{warning}</b>", showarrow=False, xanchor="left",
        align="left", font=dict(size=11, color="#85520a"),
        bgcolor="rgba(255,243,211,0.98)", bordercolor="#e6a52c",
        borderwidth=2, borderpad=9,
    )

    fig.update_layout(
        template="plotly_white",
        height=900, width=1900,
        title=dict(
            text=f"<b>{symbol} — {timeframe}</b>　|　{analysis['state']}　|　Prix : {_fmt(current, symbol)}",
            x=0.02, xanchor="left",
            font=dict(size=20, color="#17263a"),
        ),
        margin=dict(l=45, r=390, t=85, b=45),
        xaxis_rangeslider_visible=False,
        legend=dict(orientation="h", y=1.02, x=0.01, font=dict(size=10)),
        paper_bgcolor="#f7f9fc", plot_bgcolor="#ffffff",
        font=dict(family="Arial", color="#17263a"),
        hovermode="x unified",
    )
    fig.update_yaxes(
        side="right", gridcolor="rgba(80,105,135,0.13)",
        zeroline=False, row=1, col=1,
    )
    fig.update_yaxes(
        gridcolor="rgba(80,105,135,0.10)", row=2, col=1,
        title_text="Volume", title_font=dict(size=9),
    )
    fig.update_xaxes(
        showgrid=True, gridcolor="rgba(80,105,135,0.10)",
        rangeslider_visible=False,
    )

    out = BytesIO()
    fig.write_image(out, format="png", width=1900, height=900, scale=1)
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
                html_parts.append(f"<p><b>Plan conditionnel {p['side']}</b><br>Zone d'entrée : {_fmt(p['entry_low'], label)} à {_fmt(p['entry_high'], label)}<br>SL : {_fmt(p['sl'], label)}<br>TP1 : {_fmt(p['tps'][0], label)} | TP2 : {_fmt(p['tps'][1], label)} | TP3 : {_fmt(p['tps'][2], label)}<br>RR estimé jusqu'au TP3 : 1:{p['rr_final']:.2f}</p>")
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
