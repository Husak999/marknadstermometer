#!/usr/bin/env python3
"""
Daglig Invest: gratissidans marknadsdata
-----------------------------------------
Bygger gratis.json till den publika sidan Trading på dagliginvest.se:

  * Fear & Greed, ett eget index 0 till 100 av sju delar
  * termometerns temperatur dag för dag (samma formel som composite() i build_data.py)
  * ett års historik för båda, plus S&P 500

Rör aldrig data.json. Skriptet lånar bara hjälpfunktioner ur build_data.py.
Körs av .github/workflows/gratis.yml.

Fear & Greed
    Varje del är ett råvärde som jämförs med sina egna senaste 504 handelsdagar
    (minst 250): z = (värde - snitt) / standardavvikelse, poäng = 100 * Phi(z).
    50 är alltså delens eget normalläge. Högt = girighet, lågt = rädsla.
    Indexet är snittet av delarnas poäng.
"""
from __future__ import annotations

import json
import math
import os
import sys
import time
from datetime import datetime, timezone
from pathlib import Path

import numpy as np
import pandas as pd

import build_data as bd

HERE = Path(__file__).resolve().parent
OUT_FILE = HERE / "gratis.json"

# Fem år: 252 dagar för 52-veckorsfönstret + 504 för normaliseringen + 252 dagars
# historik = 1 008 handelsdagar. Fem år ger marginal så att varje punkt i historiken
# räknas på fulla fönster.
PERIOD = "5y"
EXTRA_TICKERS = ["^GSPC", "^VIX", "^VIX3M", "SPY", "TLT", "HYG", "LQD"]

HISTORY_DAYS = 252
Z_WINDOW = 504
Z_MIN = 250
MIN_PARTS = 4

PART_ORDER = ["momentum", "styrka", "bredd", "volatilitet", "termin", "hamn", "kredit"]
INVERTED = {"volatilitet", "termin"}          # högt råvärde = rädsla
VALUE_DECIMALS = {"termin": 3}

_erf = np.vectorize(math.erf, otypes=[float])


def log(msg: str) -> None:
    print(f"[gratis] {msg}", flush=True)


# ----------------------------------------------------------------------------
# Termometern, dag för dag (speglar build_data.composite)
# ----------------------------------------------------------------------------
def temp_series(stocks: pd.DataFrame, vix: pd.Series, spx: pd.Series) -> tuple[pd.Series, dict]:
    """Temperaturen 0 till 100 för varje handelsdag i `stocks`.

    Samma formel, samma vikter och samma avrundning som composite() i build_data.py.
    Returnerar även de delserier som Fear & Greed återanvänder.
    """
    idx = stocks.index

    # Andel aktier över MA20/50/200. I build_data är en aktie giltig när den har
    # minst n kurser, en kurs i dag och ett medelvärde. Ett rullande medelvärde med
    # min_periods=n finns bara när de n senaste raderna alla har kurs, så villkoret
    # är detsamma som att medelvärdet finns.
    pct, pct_exact = {}, {}
    for n in (20, 50, 200):
        ma = stocks.rolling(n, min_periods=n).mean()
        valid = ma.notna()
        above = ((stocks > ma) & valid).sum(axis=1)
        total = valid.sum(axis=1)
        pct_exact[n] = 100.0 * above / total.where(total > 0)
        pct[n] = pct_exact[n].round(1)

    # Nya 52-veckors highs och lows: inom 0,1 % av fönstrets topp eller botten,
    # och aktien måste ha minst 60 kurser i fönstret.
    hi = stocks.rolling(252, min_periods=60).max()
    lo = stocks.rolling(252, min_periods=60).min()
    n_hi = (stocks >= hi * 0.999).sum(axis=1)
    n_lo = (stocks <= lo * 1.001).sum(axis=1)
    n_hl = hi.notna().sum(axis=1)
    tot = n_hi + n_lo
    highlow = (50.0 + 50.0 * (n_hi - n_lo) / tot.where(tot > 0)).fillna(50.0).clip(0.0, 100.0)

    # VIX-trappan: 12 → 100, 20 → 60, 30 → 25, 45 → 0
    v = vix.reindex(idx, method="ffill").round(2)
    c_vix = pd.Series(
        np.select(
            [v.isna(), v <= 12, v <= 20, v <= 30, v <= 45],
            [50.0, 100.0, 100.0 - (v - 12) / 8 * 40.0, 60.0 - (v - 20) / 10 * 35.0, 25.0 - (v - 30) / 15 * 25.0],
            default=0.0,
        ),
        index=idx,
    )

    # Trendtrappan för S&P 500, räknad på indexets egna handelsdagar
    ma50 = spx.rolling(50).mean()
    ma200 = spx.rolling(200).mean()
    vs50 = ((spx / ma50 - 1.0) * 100.0).round(2)
    vs200 = ((spx / ma200 - 1.0) * 100.0).round(2)
    a50 = (vs50.fillna(0) > 0).reindex(idx, method="ffill").fillna(False).astype(bool)
    a200 = (vs200.fillna(0) > 0).reindex(idx, method="ffill").fillna(False).astype(bool)
    rising = (ma50 > ma50.shift(10)).where(ma50.shift(10).notna(), True)
    rising = rising.reindex(idx, method="ffill").fillna(True).astype(bool)
    c_trend = pd.Series(
        np.select([a50 & a200 & rising, a50 & a200, a200, a50], [100.0, 80.0, 45.0, 35.0], default=10.0),
        index=idx,
    )

    comps = pd.DataFrame(
        {"ma50": pct[50], "ma200": pct[200], "ma20": pct[20], "highlow": highlow, "vix": c_vix, "trend": c_trend}
    )
    weights = pd.Series({"ma50": 0.25, "ma200": 0.20, "ma20": 0.15, "highlow": 0.15, "vix": 0.15, "trend": 0.10})
    total_w = comps.notna().mul(weights, axis=1).sum(axis=1)
    raw = comps.mul(weights, axis=1).sum(axis=1, skipna=True) / total_w
    # Python-avrundning, som round() i composite()
    temp = raw.clip(0.0, 100.0).map(lambda x: float(round(x)) if pd.notna(x) else np.nan)

    extra = {"pct50": pct_exact[50], "n_hi": n_hi, "n_lo": n_lo, "n_hl": n_hl}
    return temp, extra


def regime_of(score: int) -> str:
    if score < 25:
        return "stark_bearish"
    if score < 40:
        return "bearish"
    if score < 60:
        return "neutral"
    if score < 75:
        return "bullish"
    return "stark_bullish"


# ----------------------------------------------------------------------------
# Fear & Greed
# ----------------------------------------------------------------------------
def z_score(raw: pd.Series, invert: bool) -> pd.Series:
    """Råvärdet mot sina egna senaste 504 handelsdagar, som poäng 0 till 100."""
    mean = raw.rolling(Z_WINDOW, min_periods=Z_MIN).mean()
    std = raw.rolling(Z_WINDOW, min_periods=Z_MIN).std()
    z = (raw - mean) / std.where(std > 0)
    if invert:
        z = -z
    score = 100.0 * 0.5 * (1.0 + _erf(z.to_numpy(dtype=float) / math.sqrt(2.0)))
    return pd.Series(score, index=raw.index).where(z.notna()).clip(0.0, 100.0)


def fear_greed(closes: pd.DataFrame, idx: pd.DatetimeIndex, extra: dict) -> tuple[pd.DataFrame, pd.DataFrame]:
    """Delarnas råvärden och poäng för varje handelsdag i `idx`."""

    def col(name: str) -> pd.Series | None:
        if name not in closes:
            return None
        s = closes[name].dropna()
        return s if len(s) > 300 else None

    def align(s: pd.Series) -> pd.Series:
        return s.reindex(idx, method="ffill")

    raw: dict[str, pd.Series] = {}

    spx = col("^GSPC")
    if spx is not None:
        raw["momentum"] = align((spx / spx.rolling(125).mean() - 1.0) * 100.0)

    net = 100.0 * (extra["n_hi"] - extra["n_lo"]) / extra["n_hl"].replace(0, np.nan)
    raw["styrka"] = net.rolling(5).mean()

    raw["bredd"] = extra["pct50"]

    vix = col("^VIX")
    if vix is not None:
        raw["volatilitet"] = align((vix / vix.rolling(50).mean() - 1.0) * 100.0)
        vix3m = col("^VIX3M")
        if vix3m is not None:
            both = pd.concat([vix, vix3m], axis=1, keys=["v", "v3"]).dropna()
            raw["termin"] = align(both["v"] / both["v3"])

    def spread20(a: str, b: str) -> pd.Series | None:
        sa, sb = col(a), col(b)
        if sa is None or sb is None:
            return None
        both = pd.concat([sa, sb], axis=1, keys=["a", "b"]).dropna()
        return align((both["a"].pct_change(20) - both["b"].pct_change(20)) * 100.0)

    hamn = spread20("SPY", "TLT")
    if hamn is not None:
        raw["hamn"] = hamn
    kredit = spread20("HYG", "LQD")
    if kredit is not None:
        raw["kredit"] = kredit

    raw_df = pd.DataFrame({k: raw[k] for k in PART_ORDER if k in raw}, index=idx)
    score_df = pd.DataFrame({k: z_score(raw_df[k], k in INVERTED) for k in raw_df.columns}, index=idx)
    return raw_df, score_df


def label_of(score: int) -> str:
    if score < 25:
        return "extrem_radsla"
    if score < 45:
        return "radsla"
    if score <= 55:
        return "neutral"
    if score <= 75:
        return "girighet"
    return "extrem_girighet"


# ----------------------------------------------------------------------------
def load_constituents_readonly() -> list[dict]:
    """Bolagslistan, utan att röra sp500_fallback.json.

    build_data.load_constituents() skriver om reservlistan varje gång den lyckas.
    Den filen hör till medlemmarnas körning, så här läggs den tillbaka som den var.
    """
    fb = bd.FALLBACK_TICKERS
    before = fb.read_bytes() if fb.exists() else None
    try:
        return bd.load_constituents()
    finally:
        if before is not None and fb.read_bytes() != before:
            fb.write_bytes(before)


def build() -> dict:
    constituents = load_constituents_readonly()
    stock_tickers = [bd.to_yahoo(c["symbol"]) for c in constituents]
    all_tickers = stock_tickers + EXTRA_TICKERS

    closes = bd.download_closes(all_tickers, period=PERIOD)
    if closes.empty:
        raise RuntimeError("ingen kursdata alls")

    stocks = closes[[t for t in stock_tickers if t in closes]]
    # Samma urval av handelsdagar som build_data.main(): minst hälften av aktierna
    # har en stängningskurs, enstaka luckor fylls framåt.
    stocks = stocks.dropna(thresh=max(1, stocks.shape[1] // 2)).ffill(limit=3)
    log(f"Kursdata för {stocks.shape[1]} av {len(stock_tickers)} aktier, {len(stocks)} handelsdagar, "
        f"senaste aktiedag {stocks.index[-1].date()}, index senaste rad {closes.index[-1].date()}")
    if stocks.shape[1] < 350:
        raise RuntimeError(f"för få aktier hämtade ({stocks.shape[1]})")
    if len(stocks) < HISTORY_DAYS + Z_MIN + 252:
        raise RuntimeError(f"för få handelsdagar ({len(stocks)})")
    for need in ("^GSPC", "^VIX"):
        if need not in closes or closes[need].dropna().empty:
            raise RuntimeError(f"{need} saknas")

    vix = closes["^VIX"].dropna()
    spx = closes["^GSPC"].dropna()

    temp, extra = temp_series(stocks, vix, spx)

    # Dagens temperatur räknas med build_datas egna funktioner, så den blir exakt
    # den som står i data.json när kursdatan är densamma.
    breadth = bd.breadth_and_highlows(stocks)
    comp = bd.composite(breadth, bd.vix_block(closes), bd.spx_block(closes))
    spx_now = bd.spx_block(closes)
    vector_last = int(temp.iloc[-1])
    if vector_last != comp["score"]:
        log(f"Obs: historikens sista punkt gav {vector_last}, build_data ger {comp['score']} "
            f"(index har rad {closes.index[-1].date()}, aktierna {stocks.index[-1].date()}). Använder build_datas värde.")
    temp.iloc[-1] = float(comp["score"])

    raw_df, score_df = fear_greed(closes, stocks.index, extra)
    part_scores = score_df.round()                       # heltal, de som visas
    n_parts = part_scores.notna().sum(axis=1)
    fg = part_scores.mean(axis=1, skipna=True).where(n_parts >= MIN_PARTS).round()

    hist_idx = stocks.index[-HISTORY_DAYS:]
    fg_h, temp_h = fg.reindex(hist_idx), temp.reindex(hist_idx)
    spx_h = spx.reindex(stocks.index, method="ffill").reindex(hist_idx)
    if len(hist_idx) != HISTORY_DAYS:
        raise RuntimeError(f"historiken har {len(hist_idx)} punkter, ska ha {HISTORY_DAYS}")
    for name, s in (("fg", fg_h), ("temp", temp_h), ("spx", spx_h)):
        if s.isna().any():
            raise RuntimeError(f"historiken för {name} har {int(s.isna().sum())} luckor, första {s[s.isna()].index[0].date()}")

    last_scores, last_raw = part_scores.iloc[-1], raw_df.iloc[-1]
    parts = []
    for pid in PART_ORDER:
        if pid in last_scores and pd.notna(last_scores[pid]) and pd.notna(last_raw[pid]):
            parts.append({"id": pid, "score": int(last_scores[pid]),
                          "value": round(float(last_raw[pid]), VALUE_DECIMALS.get(pid, 2))})
    if len(parts) < MIN_PARTS:
        raise RuntimeError(f"bara {len(parts)} delar gick att räkna")
    missing = [p for p in PART_ORDER if p not in [x["id"] for x in parts]]
    if missing:
        log(f"Obs: delar som saknas i dag: {missing}")

    def back(s: pd.Series, n: int) -> int:
        return int(s.iloc[-1 - n])

    fg_now = int(fg_h.iloc[-1])
    hi_val, lo_val = fg_h.max(), fg_h.min()
    hi_date = fg_h[fg_h == hi_val].index[-1]             # senaste gången
    lo_date = fg_h[fg_h == lo_val].index[-1]

    now_utc = datetime.now(timezone.utc)
    dates = [d.strftime("%Y-%m-%d") for d in hist_idx]
    data = {
        "version": 1,
        "updated_utc": now_utc.strftime("%Y-%m-%dT%H:%M:%SZ"),
        "updated_se": now_utc.astimezone(bd.STOCKHOLM).strftime("%Y-%m-%d %H:%M"),
        "market_date": dates[-1],
        "fg": {
            "score": fg_now,
            "label": label_of(fg_now),
            "prev": back(fg_h, 1),
            "week": back(fg_h, 5),
            "month": back(fg_h, 21),
            "year_hi": int(hi_val),
            "year_hi_date": hi_date.strftime("%Y-%m-%d"),
            "year_lo": int(lo_val),
            "year_lo_date": lo_date.strftime("%Y-%m-%d"),
            "parts": parts,
        },
        "temp": {
            "score": int(comp["score"]),
            "regime": comp["regime"],
            "prev": back(temp_h, 1),
            "week": back(temp_h, 5),
            "month": back(temp_h, 21),
        },
        "history": {
            "dates": dates,
            "fg": [int(x) for x in fg_h],
            "temp": [int(x) for x in temp_h],
            "spx": [round(float(x), 2) for x in spx_h],
        },
        "spx": {"last": spx_now.get("last"), "chg_1d": spx_now.get("chg_1d"), "date": spx_now.get("date")},
        "source": "Yahoo Finance via yfinance",
        "universe": "S&P 500",
    }
    validate(data)
    return data


def validate(d: dict) -> None:
    """Stoppar allt som inte håller schemat innan filen skrivs."""
    h = d["history"]
    n = len(h["dates"])
    if n != HISTORY_DAYS or any(len(h[k]) != n for k in ("fg", "temp", "spx")):
        raise ValueError("historikens serier är olika långa eller har fel längd")
    if h["dates"] != sorted(set(h["dates"])) or h["dates"][-1] != d["market_date"]:
        raise ValueError("datumen är inte sorterade, unika och slutar på market_date")

    def score_ok(x) -> bool:
        return isinstance(x, int) and not isinstance(x, bool) and 0 <= x <= 100

    for k in ("fg", "temp"):
        if not all(score_ok(x) for x in h[k]):
            raise ValueError(f"historiken för {k} har värden utanför 0 till 100")
        for f in ("score", "prev", "week", "month"):
            if not score_ok(d[k][f]):
                raise ValueError(f"{k}.{f} är inte ett heltal 0 till 100")
    if not all(isinstance(x, float) and math.isfinite(x) and x > 0 for x in h["spx"]):
        raise ValueError("historiken för spx har ogiltiga värden")
    if h["fg"][-1] != d["fg"]["score"] or h["temp"][-1] != d["temp"]["score"]:
        raise ValueError("sista punkten i historiken stämmer inte med dagens värde")
    for p in d["fg"]["parts"]:
        if not score_ok(p["score"]) or not isinstance(p["value"], float) or not math.isfinite(p["value"]):
            raise ValueError(f"delen {p.get('id')} är ogiltig")
    if not score_ok(d["fg"]["year_hi"]) or not score_ok(d["fg"]["year_lo"]):
        raise ValueError("year_hi eller year_lo är ogiltigt")
    for f in ("last", "chg_1d"):
        x = d["spx"][f]
        if not isinstance(x, float) or not math.isfinite(x):
            raise ValueError(f"spx.{f} är ogiltigt")
    json.loads(json.dumps(d, ensure_ascii=False, allow_nan=False))   # inga NaN någonstans


def main() -> int:
    t0 = time.time()
    try:
        data = build()
    except Exception as exc:  # noqa: BLE001
        log(f"FEL: {exc}. Behåller gamla {OUT_FILE.name}.")
        return 1
    tmp = OUT_FILE.with_suffix(".json.tmp")
    tmp.write_text(json.dumps(data, ensure_ascii=False, separators=(",", ":"), allow_nan=False))
    os.replace(tmp, OUT_FILE)
    fg = data["fg"]
    log(f"Skrev {OUT_FILE.name}: Fear & Greed {fg['score']} ({fg['label']}), "
        f"delar {', '.join(p['id'] + ' ' + str(p['score']) for p in fg['parts'])}. "
        f"Temperatur {data['temp']['score']} ({data['temp']['regime']}), kursdag {data['market_date']} "
        f"({time.time() - t0:.0f}s)")
    return 0


if __name__ == "__main__":
    sys.exit(main())
