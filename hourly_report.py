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



def _technical_zones(df: pd.DataFrame, symbol: str, left: int = 3, right: int = 3) -> tuple[list[dict[str, Any]], list[dict[str, Any]], list[dict[str, Any]], list[dict[str, Any]]]:
    """Détecte pivots confirmés et regroupe les niveaux proches en zones."""
    data = df.tail(120).reset_index(drop=True).copy()
    atr_series = data["ATR14"].dropna()
    atr = float(atr_series.iloc[-1]) if not atr_series.empty else float(data.close.iloc[-1]) * 0.002
    tolerance = max(atr * 0.28, float(data.close.iloc[-1]) * (0.0005 if symbol == "SPX500" else 0.00035))
    highs, lows = [], []
    for i in range(left, len(data) - right):
        h = float(data.high.iloc[i]); l = float(data.low.iloc[i])
        if h >= float(data.high.iloc[i-left:i+right+1].max()):
            highs.append((h, i))
        if l <= float(data.low.iloc[i-left:i+right+1].min()):
            lows.append((l, i))

    def cluster(points: list[tuple[float, int]], kind: str) -> list[dict[str, Any]]:
        groups: list[list[tuple[float, int]]] = []
        for point in sorted(points, key=lambda x: x[0]):
            if not groups or abs(point[0] - sum(x[0] for x in groups[-1]) / len(groups[-1])) > tolerance:
                groups.append([point])
            else:
                groups[-1].append(point)
        zones=[]
        for group in groups:
            if len(group) < 1: continue
            vals=[x[0] for x in group]
            mid=sum(vals)/len(vals)
            zones.append({"low": mid-tolerance*0.35, "high": mid+tolerance*0.35,
                          "label": f"{kind} — {len(group)} réaction(s)", "mid": mid,
                          "touches": len(group), "last_index": max(x[1] for x in group)})
        return zones

    price=float(data.close.iloc[-1])
    supports=[z for z in cluster(lows, "Support") if z["mid"] < price]
    resistances=[z for z in cluster(highs, "Résistance") if z["mid"] > price]
    supports=sorted(supports, key=lambda z: (abs(price-z["mid"]), -z["last_index"]))[:4]
    resistances=sorted(resistances, key=lambda z: (abs(price-z["mid"]), -z["last_index"]))[:4]
    return supports, resistances, cluster(lows, "Creux"), cluster(highs, "Sommet")

def _build_price_plans(m30: pd.DataFrame, m5: pd.DataFrame, symbol: str) -> dict[str, Any]:
    """Construit les plans à partir des pivots OANDA; aucun prix demandé à l'IA."""
    supports, resistances, _, _ = _technical_zones(m30, symbol)
    price=float(m5.close.iloc[-1])
    atr_values=m5.ATR14.dropna()
    atr=float(atr_values.iloc[-1]) if not atr_values.empty else price*0.001
    m5_supports, m5_resistances, _, _ = _technical_zones(m5, symbol)
    # Priorité aux zones M30; les pivots M5 servent de niveaux secondaires proches.
    supports=sorted(supports + [z for z in m5_supports if all(abs(z["mid"]-q["mid"])>atr*0.35 for q in supports)], key=lambda z: abs(price-z["mid"]))[:4]
    resistances=sorted(resistances + [z for z in m5_resistances if all(abs(z["mid"]-q["mid"])>atr*0.35 for q in resistances)], key=lambda z: abs(price-z["mid"]))[:4]

    def pending(trigger: str, invalidation: str) -> dict[str, Any]:
        return {"valid":False,"trigger":trigger,"entry_low":None,"entry_high":None,"stop":None,"targets":[],"invalidation":invalidation}

    bull=pending("Attendre un retour dans une zone de support puis un rejet haussier confirmé en M5.", "Clôture M30 sous le support retenu.")
    bear=pending("Attendre un retour dans une zone de résistance puis un rejet baissier confirmé en M5.", "Clôture M30 au-dessus de la résistance retenue.")

    # Achat : le prix doit revenir suffisamment près d'un support; objectifs = résistances
    # confirmées au-dessus de la zone. On ne poursuit pas le prix lorsqu'il est éloigné.
    below=[z for z in supports if z["mid"] < price]
    above=[z for z in resistances if z["mid"] > price]
    if below and len(above)>=2:
        z=below[0]; lo=float(z["low"]); hi=float(z["high"]); stop=lo-atr*0.35
        tps=[float(x["low"]) for x in above if x["low"]>hi]
        if len(tps)>=2 and tps[0]>hi and (tps[0]-hi)/max(hi-stop,1e-9)>=1.0:
            bull={"valid":True,"trigger":"Retour dans la zone puis rejet haussier et clôture M5 au-dessus du dernier sommet local.","entry_low":lo,"entry_high":hi,"stop":stop,"targets":tps[:2],"invalidation":f"Clôture M30 sous {_price(stop,symbol)}."}

    # Vente : miroir exact, seulement si le prix est proche d'une résistance.
    above_near=[z for z in resistances if z["mid"]>price]
    below_targets=[z for z in supports if z["high"]<price]
    if above_near and len(below_targets)>=2:
        z=above_near[0]; lo=float(z["low"]); hi=float(z["high"]); stop=hi+atr*0.35
        tps=[float(x["high"]) for x in below_targets if x["high"]<lo]
        if len(tps)>=2 and tps[0]<lo and (lo-tps[0])/max(stop-hi,1e-9)>=1.0:
            bear={"valid":True,"trigger":"Retour dans la zone puis rejet baissier et clôture M5 sous le dernier creux local.","entry_low":lo,"entry_high":hi,"stop":stop,"targets":tps[:2],"invalidation":f"Clôture M30 au-dessus de {_price(stop,symbol)}."}

    return {"bullish":bull,"bearish":bear,
            "supports":[{"low":z["low"],"high":z["high"],"label":z["label"]} for z in supports[:3]],
            "resistances":[{"low":z["low"],"high":z["high"],"label":z["label"]} for z in resistances[:3]]}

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

RÔLE DES NIVEAUX :
Les niveaux d'entrée, SL, TP1, TP2, supports et résistances seront calculés séparément
par le programme à partir des pivots confirmés OANDA. Ne tente pas de les inventer.
Dans les objets bullish et bearish, retourne valid=false, entry_low=null, entry_high=null,
stop=null, targets=[]; indique uniquement dans trigger la confirmation de marché à attendre,
et dans invalidation la condition qui invaliderait le scénario. Les champs de niveaux seront
remplacés par le calcul technique déterministe après ta réponse.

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


def _recent_swing_pair(df: pd.DataFrame, window: int = 70) -> tuple[tuple[int, float] | None, tuple[int, float] | None]:
    """Retourne le dernier pivot bas et haut confirmés dans la fenêtre récente."""
    d=df.tail(window).reset_index(drop=True)
    pivots=[]
    left=right=3
    for i in range(left,len(d)-right):
        h=float(d.high.iloc[i]); l=float(d.low.iloc[i])
        if h>=float(d.high.iloc[i-left:i+right+1].max()): pivots.append((i,"H",h))
        if l<=float(d.low.iloc[i-left:i+right+1].min()): pivots.append((i,"L",l))
    highs=[(i,v) for i,k,v in pivots if k=="H"]
    lows=[(i,v) for i,k,v in pivots if k=="L"]
    return (lows[-1] if lows else None),(highs[-1] if highs else None)

def make_chart(df: pd.DataFrame, symbol: str, timeframe: str,
               analysis: dict[str, Any], current_price: float) -> bytes:
    """Graphique décisionnel lisible : zones sur le prix, plans dans deux fiches séparées."""
    view=df.tail(100).copy()
    fig=make_subplots(rows=2,cols=1,shared_xaxes=True,row_heights=[0.84,0.16],vertical_spacing=0.025)
    fig.add_trace(go.Candlestick(x=view.time,open=view.open,high=view.high,low=view.low,close=view.close,
        name="OANDA",increasing_line_color="#16a36a",decreasing_line_color="#e34f5f",
        increasing_fillcolor="#16a36a",decreasing_fillcolor="#e34f5f"),row=1,col=1)
    fig.add_trace(go.Scatter(x=view.time,y=view.EMA20,name="EMA20",line=dict(color="#d6aa45",width=1.3)),row=1,col=1)
    fig.add_trace(go.Scatter(x=view.time,y=view.EMA50,name="EMA50",line=dict(color="#4c9ed9",width=1.3)),row=1,col=1)
    fig.add_trace(go.Bar(x=view.time,y=view.volume,name="Volume",marker_color="rgba(125,153,185,.4)"),row=2,col=1)

    # Afficher uniquement les zones techniques proches du prix et dans la fenêtre visible.
    low=float(view.low.min()); high=float(view.high.max()); span=max(high-low,abs(current_price)*.002)
    for group,color in ((analysis.get("supports",[]),"rgba(55,145,225,.18)"),(analysis.get("resistances",[]),"rgba(225,75,90,.16)")):
        for z in group:
            zl,zh=sorted((float(z["low"]),float(z["high"])))
            if zh>=low-span*.08 and zl<=high+span*.08:
                fig.add_hrect(y0=zl,y1=zh,fillcolor=color,line=dict(color=color.replace('.18','.8').replace('.16','.8'),width=1),row=1,col=1)
    fig.add_hline(y=current_price,line_dash="dot",line_color="#26384d",line_width=1,row=1,col=1)

    # Dernier mouvement swing confirmé : Fibonacci simple 0 / 0.50 / 0.618 / 1.
    swing_low,swing_high=_recent_swing_pair(view)
    if swing_low and swing_high and swing_low[0] != swing_high[0]:
        if swing_low[0] < swing_high[0]:
            lo_val,hi_val=swing_low[1],swing_high[1]
            fibs=[("0 (Haut)",hi_val),("0.50",hi_val-(hi_val-lo_val)*.50),
                  ("0.618",hi_val-(hi_val-lo_val)*.618),("1 (Bas)",lo_val)]
        else:
            hi_val,lo_val=swing_high[1],swing_low[1]
            fibs=[("0 (Bas)",lo_val),("0.50",lo_val+(hi_val-lo_val)*.50),
                  ("0.618",lo_val+(hi_val-lo_val)*.618),("1 (Haut)",hi_val)]
        for label,value in fibs:
            fig.add_hline(y=value,line_color="rgba(39,105,177,.75)",line_dash="dash",line_width=1,row=1,col=1)
            fig.add_annotation(x=view.time.iloc[-1],y=value,xref="x",yref="y",text=label,
                showarrow=False,xanchor="left",font=dict(size=9,color="#174b83"),
                bgcolor="rgba(255,255,255,.85)",row=1,col=1)
        fig.add_annotation(x=view.time.iloc[swing_low[0]],y=swing_low[1],xref="x",yref="y",
            text="Creux récent (Swing Low)",showarrow=True,arrowhead=2,ax=45,ay=35,
            bgcolor="#e8f1ff",bordercolor="#245c9b",font=dict(size=10,color="#173f70"),row=1,col=1)
        fig.add_annotation(x=view.time.iloc[swing_high[0]],y=swing_high[1],xref="x",yref="y",
            text="Sommet récent (Swing High)",showarrow=True,arrowhead=2,ax=45,ay=-35,
            bgcolor="#e8f1ff",bordercolor="#245c9b",font=dict(size=10,color="#173f70"),row=1,col=1)

    cards=[]
    for key,title,color,fill in (("bullish","SCÉNARIO HAUSSIER — ACHAT","#118653","rgba(21,155,98,.16)"),("bearish","SCÉNARIO BAISSIER — VENTE","#d94b5b","rgba(227,79,95,.15)")):
        sc=analysis[key]
        if sc.get("valid"):
            lo,hi=sorted((float(sc["entry_low"]),float(sc["entry_high"])))
            sl=float(sc["stop"]); tp1,tp2=[float(v) for v in sc["targets"][:2]]
            fig.add_hrect(y0=lo,y1=hi,fillcolor=fill,line=dict(color=color,width=2),row=1,col=1)
            for val,c,dash in ((sl,"#d83d50","dash"),(tp1,"#159b62","dash"),(tp2,"#087443","dot")):
                fig.add_hline(y=val,line_color=c,line_width=1.7,line_dash=dash,row=1,col=1)
            details=(f"<b>ENTRÉE :</b> {_price(lo,symbol)} – {_price(hi,symbol)}<br>"
                     f"<b>SL :</b> <span style='color:#d83d50'>{_price(sl,symbol)}</span><br>"
                     f"<b>TP1 :</b> <span style='color:#159b62'>{_price(tp1,symbol)}</span><br>"
                     f"<b>TP2 :</b> <span style='color:#087443'>{_price(tp2,symbol)}</span><br>")
            details+=f"<b>Confirmation :</b> {sc['trigger']}<br><b>Invalidation :</b> {sc['invalidation']}"
        else:
            details=f"<b>PAS D'ENTRÉE POUR LE MOMENT</b><br>{sc['trigger']}<br><b>Invalidation :</b> {sc['invalidation']}"
        cards.append((title,color,details))

    fig.update_xaxes(domain=[0,.76],rangeslider_visible=False,showgrid=True,gridcolor="rgba(80,105,135,.12)")
    fig.update_yaxes(side="right",gridcolor="rgba(80,105,135,.12)",row=1,col=1)
    fig.update_yaxes(gridcolor="rgba(80,105,135,.10)",title_text="Volume",row=2,col=1)
    fig.update_layout(template="plotly_white",width=1800,height=950,
        title=dict(text=f"<b>{symbol} — {timeframe}</b> | Biais : {analysis['bias']} | Dernière clôture : {_price(current_price,symbol)}",x=.02,xanchor="left",font=dict(size=20,color="#17263a")),
        margin=dict(l=45,r=35,t=85,b=45),paper_bgcolor="#f7f9fc",plot_bgcolor="#fff",
        font=dict(family="Arial",color="#17263a"),legend=dict(orientation="h",y=1.02,x=.01),hovermode="x unified")
    # Deux cartes distinctes à droite; chaque plan reste lisible et autonome.
    y_positions=[.92,.49]
    for (title,color,details),y in zip(cards,y_positions):
        fig.add_annotation(x=.785,y=y,xref="paper",yref="paper",xanchor="left",yanchor="top",
            text=f"<b>{title}</b><br><br>{details}",showarrow=False,align="left",
            font=dict(family="Arial",size=13,color="#17263a"),bgcolor="#ffffff",
            bordercolor=color,borderwidth=2,borderpad=13)
    fig.add_annotation(x=.785,y=.04,xref="paper",yref="paper",xanchor="left",yanchor="bottom",
        text="Niveaux calculés sur les swings confirmés OANDA.<br>Entrées conditionnelles — aucun ordre automatique.",
        showarrow=False,align="left",font=dict(size=10,color="#586779"))
    out=BytesIO(); fig.write_image(out,format="png",width=1800,height=950,scale=1)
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
            # Les prix ne viennent plus des suppositions de l'IA : ils sont reconstruits
            # depuis les pivots confirmés des chandelles OANDA M30/M5.
            technical = _build_price_plans(m30, m5, label)
            analysis.update(technical)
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
