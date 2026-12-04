#!/usr/bin/env python3
"""Rapport horaire d'analyse IA XAUUSD/SPX500 — OANDA Practice.

Récupère les chandelles OANDA, demande une lecture discrétionnaire à l'API
OpenAI, génère quatre graphiques annotés et envoie le rapport par courriel.
Aucun ordre n'est envoyé.
"""
from __future__ import annotations

import json
import logging
import os
import ssl
import smtplib
from datetime import datetime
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
from openai import OpenAI

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
LOG = logging.getLogger("hourly_report_ai")
NY = pytz.timezone("America/New_York")
INSTRUMENTS = {"XAU_USD": "XAUUSD", "SPX500_USD": "SPX500"}
TIMEFRAMES = ("M30", "M5")
MODEL = os.getenv("OPENAI_MODEL", "gpt-6.2-sol")


def fetch_candles(client: API, symbol: str, granularity: str, count: int = 180) -> pd.DataFrame:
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
            "open": float(mid["o"]),
            "high": float(mid["h"]),
            "low": float(mid["l"]),
            "close": float(mid["c"]),
            "volume": int(candle.get("volume", 0)),
            "complete": bool(candle.get("complete", False)),
        })
    frame = pd.DataFrame(rows)
    if frame.empty:
        raise RuntimeError(f"OANDA n'a retourné aucune chandelle pour {symbol} {granularity}.")
    frame = frame.loc[frame["complete"]].reset_index(drop=True)
    if len(frame) < 50:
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


def _price(value: Any, symbol: str) -> str:
    decimals = 2 if symbol == "SPX500" else 3
    try:
        return f"{float(value):,.{decimals}f}"
    except (TypeError, ValueError):
        return "—"


def _market_payload(df: pd.DataFrame, symbol: str, timeframe: str) -> dict[str, Any]:
    # Séries compactes, clôturées uniquement; l'IA voit les chandelles récentes,
    # les moyennes et l'ATR sans recevoir un historique inutilement volumineux.
    tail = df.tail(70).copy()
    candles = []
    for row in tail.itertuples(index=False):
        candles.append({
            "time": row.time.strftime("%Y-%m-%d %H:%M"),
            "o": round(float(row.open), 5),
            "h": round(float(row.high), 5),
            "l": round(float(row.low), 5),
            "c": round(float(row.close), 5),
            "v": int(row.volume),
            "ema20": round(float(row.EMA20), 5) if pd.notna(row.EMA20) else None,
            "ema50": round(float(row.EMA50), 5) if pd.notna(row.EMA50) else None,
            "atr14": round(float(row.ATR14), 5) if pd.notna(row.ATR14) else None,
        })
    return {
        "instrument": symbol,
        "timeframe": timeframe,
        "timezone": "America/Toronto (heure Québec)",
        "last_closed_candle": candles[-1],
        "candles_oldest_to_newest": candles,
    }


ANALYSIS_SCHEMA = {
    "type": "object",
    "properties": {
        "bias": {"type": "string", "enum": ["HAUSSIER", "BAISSIER", "NEUTRE"]},
        "market_state": {"type": "string"},
        "summary": {"type": "string"},
        "structure": {"type": "string"},
        "momentum": {"type": "string"},
        "bullish": {
            "type": "object",
            "properties": {
                "valid": {"type": "boolean"},
                "trigger": {"type": "string"},
                "entry_low": {"type": ["number", "null"]},
                "entry_high": {"type": ["number", "null"]},
                "stop": {"type": ["number", "null"]},
                "targets": {"type": "array", "items": {"type": "number"}},
                "invalidation": {"type": "string"},
            },
            "required": ["valid", "trigger", "entry_low", "entry_high", "stop", "targets", "invalidation"],
            "additionalProperties": False,
        },
        "bearish": {
            "type": "object",
            "properties": {
                "valid": {"type": "boolean"},
                "trigger": {"type": "string"},
                "entry_low": {"type": ["number", "null"]},
                "entry_high": {"type": ["number", "null"]},
                "stop": {"type": ["number", "null"]},
                "targets": {"type": "array", "items": {"type": "number"}},
                "invalidation": {"type": "string"},
            },
            "required": ["valid", "trigger", "entry_low", "entry_high", "stop", "targets", "invalidation"],
            "additionalProperties": False,
        },
        "supports": {"type": "array", "items": {
            "type": "object",
            "properties": {"low": {"type": "number"}, "high": {"type": "number"}, "label": {"type": "string"}},
            "required": ["low", "high", "label"], "additionalProperties": False}},
        "resistances": {"type": "array", "items": {
            "type": "object",
            "properties": {"low": {"type": "number"}, "high": {"type": "number"}, "label": {"type": "string"}},
            "required": ["low", "high", "label"], "additionalProperties": False}},
        "watch_for": {"type": "string"},
    },
    "required": ["bias", "market_state", "summary", "structure", "momentum",
                 "bullish", "bearish", "supports", "resistances", "watch_for"],
    "additionalProperties": False,
}


def analyze_with_ai(client: OpenAI, symbol: str, m30: pd.DataFrame, m5: pd.DataFrame) -> dict[str, Any]:
    payload = {
        "instrument": symbol,
        "current_time_quebec": datetime.now(NY).strftime("%Y-%m-%d %H:%M %Z"),
        "M30": _market_payload(m30, symbol, "M30"),
        "M5": _market_payload(m5, symbol, "M5"),
    }
    instructions = """
Tu es un analyste technique discrétionnaire. Analyse les données OHLC réelles à la dernière
chandelle clôturée. M30 donne le contexte; M5 affine le timing. Utilise ton jugement sur la
structure, tendance, momentum, supports/résistances et zones d'offre/demande. N'impose aucune
règle fixe Fibonacci, BOS ou FVG; mentionne ces éléments seulement s'ils sont réellement utiles.

RAPPORT TRÈS CONCIS :
- summary : 1 phrase, maximum 22 mots.
- structure : 1 phrase, maximum 18 mots.
- momentum : 1 phrase, maximum 18 mots.
- watch_for : 1 phrase, maximum 22 mots.
- market_state : courte étiquette, 2 à 5 mots.
- trigger et invalidation de chaque scénario : maximum 22 mots chacun.
Évite les répétitions entre ces champs. Ne répète pas les prix dans le texte s'ils figurent déjà
comme niveaux chiffrés. Va droit au but.

OBLIGATION D'AIDE À LA DÉCISION :
Pour CHAQUE instrument, construis un scénario haussier ET un scénario baissier.
Pour chaque scénario exploitable, fournis obligatoirement une zone d'entrée chiffrée,
un SL chiffré, TP1 et TP2 chiffrés (exactement deux objectifs), tous ancrés sur les
plus récents swings, supports/résistances ou zones réellement visibles dans les OHLC.
Le plan est CONDITIONNEL : décris précisément la confirmation attendue (clôture/rejet/retest)
avant l'entrée. Ne présente jamais le prix courant comme une entrée automatique.

RÈGLES DE COHÉRENCE :
- HAUSSIER : SL sous la zone d'entrée; TP1 au-dessus de l'entrée; TP2 au-dessus de TP1.
- BAISSIER : SL au-dessus de la zone d'entrée; TP1 sous l'entrée; TP2 sous TP1.
- Choisis des niveaux réalistes et proches des structures récentes; pas de niveaux arbitraires.
- Si les données ne permettent réellement pas de justifier un plan, valid=false et explique
  la condition précise à attendre dans trigger. Ne fabrique surtout pas de chiffres.
- valid=true signifie que TOUS les niveaux (entrée, SL, TP1, TP2) sont présents et cohérents.
- Présente supports et résistances utiles, maximum 3 de chaque.

Le graphique et le courriel doivent permettre de voir immédiatement : biais, zone d'entrée,
SL, TP1, TP2, déclencheur et invalidation. Si aucun scénario n'est prêt, le dire explicitement :
PAS D'ENTRÉE ICI — ATTENDRE LA CONFIRMATION.

RAPPORT TRÈS CONCIS :
- summary : 1 phrase, maximum 22 mots.
- structure : 1 phrase, maximum 18 mots.
- momentum : 1 phrase, maximum 18 mots.
- watch_for : 1 phrase, maximum 22 mots.
- market_state : courte étiquette, 2 à 5 mots.
- trigger et invalidation de chaque scénario : maximum 22 mots chacun.
Évite les répétitions. N'invente aucun prix ni indicateur. Les chandelles sont de la plus
ancienne à la plus récente; la dernière est clôturée. Réponds uniquement avec le JSON en français.
"""
    try:
        response = client.responses.create(
            model=MODEL,
            instructions=instructions,
            input=json.dumps(payload, ensure_ascii=False),
            text={"format": {"type": "json_schema", "name": "market_analysis", "strict": True, "schema": ANALYSIS_SCHEMA}},
        )
        result = json.loads(response.output_text)
        usage = getattr(response, "usage", None)
        if usage is not None:
            LOG.info("Tokens OpenAI %s | entrée=%s | sortie=%s | total=%s",
                     symbol, getattr(usage, "input_tokens", "?"),
                     getattr(usage, "output_tokens", "?"),
                     getattr(usage, "total_tokens", "?"))
        _validate_analysis(result, symbol)
        return result
    except Exception as exc:
        LOG.exception("ERREUR OPENAI pour %s | modèle=%s | type=%s | détails=%s",
                      symbol, MODEL, type(exc).__name__, str(exc))
        if hasattr(exc, "status_code"):
            LOG.error("OpenAI HTTP status : %s", getattr(exc, "status_code", None))
        if hasattr(exc, "code"):
            LOG.error("OpenAI code : %s", getattr(exc, "code", None))
        if hasattr(exc, "param"):
            LOG.error("OpenAI paramètre : %s", getattr(exc, "param", None))
        raise


def _validate_analysis(a: dict[str, Any], symbol: str) -> None:
    """Écarte les plans incomplets ou dont la géométrie risque est incohérente."""
    current = float(a.get("_current_price", 0) or 0)
    for side in ("bullish", "bearish"):
        scenario = a[side]
        if not scenario["valid"]:
            continue
        lo, hi, stop = scenario["entry_low"], scenario["entry_high"], scenario["stop"]
        targets = scenario["targets"]
        if lo is None or hi is None or stop is None or lo > hi or len(targets) < 2:
            scenario["valid"] = False
            continue
        targets = [float(x) for x in targets[:2]]
        scenario["targets"] = targets
        if side == "bullish":
            coherent = stop < lo and targets[0] > hi and targets[1] > targets[0]
        else:
            coherent = stop > hi and targets[0] < lo and targets[1] < targets[0]
        if not coherent:
            LOG.warning("Plan %s %s écarté : SL/TP incohérents avec le sens du scénario.", symbol, side)
            scenario["valid"] = False
            continue
        if current and any(abs(float(x) - current) / current > 0.15 for x in [lo, hi, stop, *targets]):
            LOG.warning("Plan %s %s écarté : niveau trop éloigné du prix actuel.", symbol, side)
            scenario["valid"] = False


def make_chart(df: pd.DataFrame, symbol: str, timeframe: str,
               analysis: dict[str, Any], current_price: float) -> bytes:
    view = df.tail(100).copy()
    fig = make_subplots(rows=2, cols=1, shared_xaxes=True,
                        row_heights=[0.84, 0.16], vertical_spacing=0.025)
    fig.add_trace(go.Candlestick(
        x=view.time, open=view.open, high=view.high, low=view.low, close=view.close,
        name="Chandelles OANDA",
        increasing_line_color="#159b62", decreasing_line_color="#e34f5f",
        increasing_fillcolor="#159b62", decreasing_fillcolor="#e34f5f",
    ), row=1, col=1)
    fig.add_trace(go.Scatter(x=view.time, y=view.EMA20, name="EMA20",
                             line=dict(color="#d7ad48", width=1.2)), row=1, col=1)
    fig.add_trace(go.Scatter(x=view.time, y=view.EMA50, name="EMA50",
                             line=dict(color="#4c9ed9", width=1.2)), row=1, col=1)
    fig.add_trace(go.Bar(x=view.time, y=view.volume, name="Volume",
                         marker_color="rgba(125,153,185,0.42)"), row=2, col=1)

    for zone in analysis.get("supports", [])[:3]:
        fig.add_hrect(y0=zone["low"], y1=zone["high"], fillcolor="rgba(44,132,219,0.20)",
                      line=dict(color="rgba(75,157,238,0.8)", width=1), row=1, col=1)
        fig.add_annotation(x=view.time.iloc[-1], y=(zone["low"] + zone["high"]) / 2,
                           text=zone["label"] or "SUPPORT", showarrow=False, xanchor="left",
                           font=dict(color="#17609a", size=10), bgcolor="rgba(225,241,255,0.9)",
                           row=1, col=1)
    for zone in analysis.get("resistances", [])[:3]:
        fig.add_hrect(y0=zone["low"], y1=zone["high"], fillcolor="rgba(225,76,91,0.16)",
                      line=dict(color="rgba(236,105,116,0.8)", width=1), row=1, col=1)
        fig.add_annotation(x=view.time.iloc[-1], y=(zone["low"] + zone["high"]) / 2,
                           text=zone["label"] or "RÉSISTANCE", showarrow=False, xanchor="left",
                           font=dict(color="#9b2834", size=10), bgcolor="rgba(255,232,234,0.92)",
                           row=1, col=1)

    # Les scénarios chiffrés sont visibles sur M30 ET M5, pas seulement dans le courriel.
    # Les plans restent conditionnels : les niveaux ne signifient jamais une entrée immédiate.
    sidebar = []
    for key, label, color, fill in (
        ("bullish", "ACHAT", "#118653", "rgba(21,155,98,0.14)"),
        ("bearish", "VENTE", "#d94b5b", "rgba(227,79,95,0.13)"),
    ):
        scenario = analysis[key]
        if not scenario["valid"]:
            sidebar.append(f"{label} : EN ATTENTE\n{scenario['trigger']}\nInvalidation : {scenario['invalidation']}")
            continue
        lo, hi = float(scenario["entry_low"]), float(scenario["entry_high"])
        stop = float(scenario["stop"])
        targets = [float(v) for v in scenario["targets"][:2]]
        fig.add_hrect(y0=lo, y1=hi, fillcolor=fill,
                      line=dict(color=color, width=1.8), row=1, col=1)
        # Niveaux horizontaux distincts pour l'entrée, le stop et les deux objectifs.
        levels = [("SL", stop, "#df4054", "dash"),
                  ("TP1", targets[0], "#159b62", "dash"),
                  ("TP2", targets[1], "#087443", "dot")]
        for name, value, level_color, dash in levels:
            fig.add_hline(y=value, line_dash=dash, line_color=level_color,
                          line_width=1.7, row=1, col=1)
            fig.add_annotation(x=view.time.iloc[-1], y=value,
                               text=f"{label} {name} {_price(value, symbol)}",
                               showarrow=False, xanchor="left",
                               font=dict(color=level_color, size=10),
                               bgcolor="rgba(255,255,255,0.94)", row=1, col=1)
        fig.add_annotation(x=view.time.iloc[-1], y=(lo + hi) / 2,
                           text=f"{label} CONDITIONNEL {_price(lo, symbol)} – {_price(hi, symbol)}",
                           showarrow=False, xanchor="left",
                           font=dict(color=color, size=10),
                           bgcolor="rgba(255,255,255,0.96)", row=1, col=1)
        sidebar.append(
            f"{label} CONDITIONNEL\nEntrée : {_price(lo, symbol)} – {_price(hi, symbol)}\n"
            f"SL : {_price(stop, symbol)}\nTP1 : {_price(targets[0], symbol)}\n"
            f"TP2 : {_price(targets[1], symbol)}\nDéclencheur : {scenario['trigger']}\n"
            f"Invalidation : {scenario['invalidation']}"
        )

    has_valid_plan = any(analysis[k]["valid"] for k in ("bullish", "bearish"))
    decision_header = ("PLANS CONDITIONNELS — AUCUNE ENTRÉE AU MARCHÉ" if has_valid_plan
                       else "PAS D'ENTRÉE ICI — ATTENDRE LA CONFIRMATION")
    decision_text = decision_header + "\n\n" + "\n\n".join(sidebar)
    fig.add_annotation(
        x=1.025, y=0.98, xref="paper", yref="paper", xanchor="left", yanchor="top",
        text=decision_text, showarrow=False, align="left",
        font=dict(family="Arial", size=11, color="#17263a"),
        bgcolor="rgba(248,250,253,0.98)", bordercolor="#9aaabd", borderwidth=1,
        borderpad=9,
    )

    fig.add_hline(y=current_price, line_dash="dot", line_color="#26384d",
                  opacity=0.65, line_width=1, row=1, col=1)
    fig.update_layout(
        template="plotly_white", height=900, width=1700,
        title=dict(text=f"<b>{symbol} — {timeframe}</b> | Biais IA : {analysis['bias']} | Prix : {_price(current_price, symbol)}",
                   x=0.02, xanchor="left", font=dict(size=19, color="#17263a")),
        margin=dict(l=45, r=430, t=80, b=45), xaxis_rangeslider_visible=False,
        legend=dict(orientation="h", y=1.02, x=0.01, font=dict(size=10)),
        paper_bgcolor="#f7f9fc", plot_bgcolor="#ffffff",
        font=dict(family="Arial", color="#17263a"), hovermode="x unified",
    )
    fig.update_yaxes(side="right", gridcolor="rgba(80,105,135,0.13)", zeroline=False, row=1, col=1)
    fig.update_yaxes(gridcolor="rgba(80,105,135,0.10)", row=2, col=1, title_text="Volume")
    fig.update_xaxes(showgrid=True, gridcolor="rgba(80,105,135,0.10)", rangeslider_visible=False)
    out = BytesIO()
    fig.write_image(out, format="png", width=1700, height=900, scale=1)
    return out.getvalue()


def _scenario_html(label: str, scenario: dict[str, Any], symbol: str) -> str:
    if not scenario["valid"]:
        return (f"<h3>Scénario {label.upper()} — EN ATTENTE</h3>"
                f"<p><b>Pas d'entrée pour le moment.</b><br>"
                f"<b>Déclencheur à attendre :</b> {scenario['trigger']}<br>"
                f"<b>Invalidation :</b> {scenario['invalidation']}</p>")
    targets = scenario["targets"][:2]
    return (f"<h3>Scénario {label.upper()} — ENTRÉE CONDITIONNELLE</h3>"
            f"<p><b>Déclencheur :</b> {scenario['trigger']}<br>"
            f"<b>Zone d'entrée :</b> {_price(scenario['entry_low'], symbol)} à {_price(scenario['entry_high'], symbol)}<br>"
            f"<b>SL :</b> {_price(scenario['stop'], symbol)}<br>"
            f"<b>TP1 :</b> {_price(targets[0], symbol)}<br>"
            f"<b>TP2 :</b> {_price(targets[1], symbol)}<br>"
            f"<b>Invalidation :</b> {scenario['invalidation']}</p>")


def build_email_report(oanda_token: str, openai_key: str) -> tuple[EmailMessage, dict[str, Any]]:
    oanda = API(access_token=oanda_token, environment="practice")
    ai = OpenAI(api_key=openai_key)
    now = datetime.now(NY)
    msg = EmailMessage()
    msg["Subject"] = f"Analyse IA des marchés — XAUUSD / SPX500 — {now.strftime('%Y-%m-%d %H:%M')} Québec"
    msg["Date"] = formatdate(localtime=True)
    msg.set_content("Consultez la version HTML et les quatre graphiques intégrés à ce rapport.")
    analyses: dict[str, Any] = {}
    html_parts = [
        f"<h2>Analyse IA des marchés — {now.strftime('%d/%m/%Y %H:%M')} (heure Québec)</h2>",
        "<p>Données : chandelles OANDA Practice clôturées. Analyse IA indicative; aucun ordre n'est envoyé.</p>",
    ]
    inline_images: list[tuple[str, bytes, str]] = []
    image_counter = 0
    for instrument, label in INSTRUMENTS.items():
        try:
            m30 = fetch_candles(oanda, instrument, "M30")
            m5 = fetch_candles(oanda, instrument, "M5")
            analysis = analyze_with_ai(ai, label, m30, m5)
            current = float(m5.iloc[-1].close)
            analysis["_current_price"] = current
            _validate_analysis(analysis, label)
            analyses[label] = analysis
            html_parts.append(
                f"<hr><h2>{label} — Biais : {analysis['bias']}</h2>"
                f"<p><b>État :</b> {analysis['market_state']} &nbsp;|&nbsp; "
                f"<b>Clôture M5 :</b> {_price(current, label)}<br>"
                f"<b>Lecture :</b> {analysis['summary']}<br>"
                f"<b>Structure / momentum :</b> {analysis['structure']} {analysis['momentum']}<br>"
                f"<b>À surveiller :</b> {analysis['watch_for']}</p>"
                "<p style='padding:10px;background:#fff3d6;border-left:5px solid #d99b27'><b>PLAN DE TRADING : </b>Entrées conditionnelles uniquement. "
                "Aucune entrée au marché sans confirmation du déclencheur.</p>"
                + _scenario_html("haussier", analysis["bullish"], label)
                + _scenario_html("baissier", analysis["bearish"], label)
            )
            for tf, frame in (("M30", m30), ("M5", m5)):
                png = make_chart(frame, label, tf, analysis, current)
                cid = f"chart{image_counter}@trading-report"
                image_counter += 1
                html_parts.append(f'<h3>{label} — {tf}</h3><p><img src="cid:{cid}" style="max-width:100%;height:auto"></p>')
                inline_images.append((cid, png, f"{label}_{tf}.png"))
        except Exception as exc:
            LOG.exception("Échec analyse %s", label)
            html_parts.append(f"<hr><h2>{label} — ANALYSE INDISPONIBLE</h2><p>{str(exc)}</p>")
    html_parts.append(
        "<hr><p><small>Analyse technique automatisée, susceptible d'erreur et non garantie. "
        "Les zones d'entrée sont conditionnelles : attendre le déclencheur décrit. "
        "Vérifier le spread, les horaires et le risque. Aucun ordre n'est envoyé.</small></p>"
    )
    html = "<html><body style='font-family:Arial,sans-serif;background:#f5f7fa;color:#172033;padding:18px'>" + "".join(html_parts) + "</body></html>"
    msg.add_alternative(html, subtype="html", charset="utf-8")
    html_part = msg.get_payload()[-1]
    for cid, png, filename in inline_images:
        html_part.add_related(png, maintype="image", subtype="png", cid=f"<{cid}>",
                              filename=filename, disposition="inline")
    return msg, analyses


def send_email(message: EmailMessage, config: dict[str, str] | None = None) -> None:
    cfg = config or os.environ
    host = cfg["SMTP_SERVER"]
    port = int(cfg.get("SMTP_PORT") or "465")
    username = cfg["SMTP_USERNAME"]
    password = cfg["SMTP_PASSWORD"]
    message["From"] = cfg["ALERT_EMAIL_FROM"]
    message["To"] = cfg["ALERT_EMAIL_TO"]
    if port == 465:
        with smtplib.SMTP_SSL(host, port, context=ssl.create_default_context(), timeout=45) as server:
            server.login(username, password)
            server.send_message(message)
    else:
        with smtplib.SMTP(host, port, timeout=45) as server:
            server.ehlo()
            server.starttls(context=ssl.create_default_context())
            server.ehlo()
            server.login(username, password)
            server.send_message(message)


def main() -> int:
    required = [
        "OANDA_ACCESS_TOKEN", "OPENAI_API_KEY", "SMTP_SERVER", "SMTP_USERNAME",
        "SMTP_PASSWORD", "ALERT_EMAIL_FROM", "ALERT_EMAIL_TO",
    ]
    missing = [key for key in required if not os.environ.get(key)]
    if missing:
        raise RuntimeError("Secrets GitHub manquants : " + ", ".join(missing))
    msg, analyses = build_email_report(os.environ["OANDA_ACCESS_TOKEN"], os.environ["OPENAI_API_KEY"])
    send_email(msg, os.environ)
    LOG.info("Rapport IA envoyé. Instruments analysés : %s", ", ".join(analyses.keys()) or "aucun")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
