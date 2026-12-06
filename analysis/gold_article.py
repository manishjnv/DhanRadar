"""Gold and silver article — every number used on the page comes from this script.

Run:  python analysis/gold_article.py  ["<path to bullion-research-platform/data/reference>"]

Inputs (REAL data only; the platform's `sample_synthetic` prices are never read):
  worldbank_precious_metals_monthly.csv  monthly AVERAGE price, US$ per troy ounce
  fred_DEXINUS.csv                       rupees per US dollar, daily
  fred_CPIAUCNS.csv                      US consumer prices (headline)
  fred_INDCPIALLMINMEI.csv               India consumer prices (ends March 2025)
  fred_DFII10.csv                        US 10-year real yield, daily (2003+)
  fred_DTWEXBGS.csv                      broad US dollar index, daily (2006+)

Method = bullion-research-platform METHODOLOGY.md, adapted from weeks to months:
  change during a month   r_t = P_t / P_(t-1) - 1
  forward change          F_t(h) = P_(t+h) / P_t - 1
  fall from the peak      P_t / running max(P) - 1
  trend up                P_t > 12-month average (platform: 50-week average)
  momentum up             P_t > P_(t-3)          (platform: 13 weeks)
  high inflation          US CPI year-on-year >= 4%, previous month's print
  history-based range     P10/P25/P50/P75/P90 of F(12) and F(60) over past months that
                          looked like the latest month; conditions relaxed until n >= 30

Output: frontend/src/content/insights/gold-silver-50-years.data.json
"""

from __future__ import annotations

import json
import sys
from datetime import date
from pathlib import Path

import numpy as np
import pandas as pd

REF = Path(sys.argv[1] if len(sys.argv) > 1 else r"E:\code\New Project\bullion-research-platform\data\reference")
OUT = Path(__file__).resolve().parents[1] / "frontend/src/content/insights/gold-silver-50-years.data.json"
OZ_G = 31.1035
START = "1975-01-01"  # gold's price was fixed until 1971; both currencies exist from 1973
START_YEARS = (1975, 1990, 2000, 2010, 2015)
HOLDS = (3, 6, 12)
MONTHS = ["Jan", "Feb", "Mar", "Apr", "May", "Jun", "Jul", "Aug", "Sep", "Oct", "Nov", "Dec"]


def fred(name: str) -> pd.Series:
    s = pd.read_csv(REF / f"fred_{name}.csv", parse_dates=["date"]).set_index("date")["value"]
    return pd.to_numeric(s, errors="coerce").dropna()


def monthly(s: pd.Series) -> pd.Series:
    return s.resample("MS").mean()


def r(x, n=4):
    return None if x is None or (isinstance(x, float) and not np.isfinite(x)) else round(float(x), n)


def load() -> dict[str, pd.Series]:
    wb = pd.read_csv(REF / "worldbank_precious_metals_monthly.csv", parse_dates=["date"]).set_index("date")
    fx = monthly(fred("DEXINUS")).reindex(wb.index)
    return {
        "gold_usd": wb["gold_usd_per_oz"],
        "silver_usd": wb["silver_usd_per_oz"],
        "gold_inr": (wb["gold_usd_per_oz"] * fx * 10 / OZ_G).dropna(),      # rupees per 10 g
        "silver_inr": (wb["silver_usd_per_oz"] * fx * 1000 / OZ_G).dropna(),  # rupees per kg
        "usdinr": fx.dropna(),
    }


def long_run(p: pd.Series) -> list[dict]:
    end, out = p.index[-1], []
    for y in START_YEARS:
        t0 = pd.Timestamp(f"{y}-01-01")
        years = (end.year - t0.year) + (end.month - t0.month) / 12
        mult = p.iloc[-1] / p[t0]
        out.append({"start": y, "years": r(years, 1), "multiple": r(mult, 2),
                    "value_of_10000": int(round(10000 * mult, -2)), "growth_per_year": r(mult ** (1 / years) - 1)})
    return out


def falls(p: pd.Series, min_depth=-0.20) -> list[dict]:
    """Each fall of 20% or more from an all-time peak: peak, bottom, depth, months to recover."""
    out, peak_i, i, n = [], 0, 1, len(p)
    while i < n:
        if p.iloc[i] >= p.iloc[peak_i]:
            peak_i, i = i, i + 1
            continue
        j = i  # below the peak: walk to recovery or the end of data
        while j < n and p.iloc[j] < p.iloc[peak_i]:
            j += 1
        seg = p.iloc[peak_i:j]
        depth = seg.min() / p.iloc[peak_i] - 1
        if depth <= min_depth:
            rec = j < n
            out.append({"peak": p.index[peak_i].strftime("%Y-%m"), "bottom": seg.idxmin().strftime("%Y-%m"),
                        "depth": r(depth), "recovered": p.index[j].strftime("%Y-%m") if rec else None,
                        "years_to_recover": r((j - peak_i) / 12, 1) if rec else None,
                        "years_below_so_far": None if rec else r((n - 1 - peak_i) / 12, 1)})
        peak_i, i = (j, j + 1) if j < n else (peak_i, n)
    return out


def month_pattern(p: pd.Series) -> dict:
    ch = p.pct_change().loc[START:].dropna()
    rows = []
    for m in range(1, 13):
        v = ch[ch.index.month == m]
        up = float((v > 0).mean())
        dec = v.groupby((v.index.year // 10) * 10).mean()
        rows.append({"month": MONTHS[m - 1], "n": int(v.size), "mean": r(v.mean()), "median": r(v.median()),
                     "share_up": r(up, 3), "best": {"year": int(v.idxmax().year), "change": r(v.max())},
                     "worst": {"year": int(v.idxmin().year), "change": r(v.min())},
                     "verdict": "often up" if up >= 0.60 else "often down" if up <= 0.40 else "mixed",
                     "decades_up": int((dec > 0).sum()), "decades": int(dec.size),
                     "by_decade": {str(int(k)): r(x) for k, x in dec.items()}})
    heat = [{"year": int(y), "changes": [r(ch.get(pd.Timestamp(year=y, month=m, day=1), np.nan)) for m in range(1, 13)]}
            for y in sorted(set(ch.index.year))]
    return {"months": rows, "heatmap": heat}


def hindsight_vs_reality(p: pd.Series) -> dict:
    """Buy in calendar month m, sell h months later. Hindsight picks m after seeing every year.
    Reality picks m for each year from earlier years only (outcome known before that January)."""
    p = p.loc[START:]
    out = {}
    for h in HOLDS:
        fwd = (p.shift(-h) / p - 1).dropna()
        tab = pd.DataFrame({"y": fwd.index.year, "m": fwd.index.month, "f": fwd.to_numpy()})
        years = sorted(tab["y"].unique())
        test = [y for y in years if y >= years[0] + 20]  # needs 20 earlier years (platform: n >= 20)
        tt = tab[tab["y"].isin(test)]
        by_m = tt.groupby("m")["f"]
        best_m = int(by_m.median().idxmax())
        picks = []
        for y in test:
            # an outcome is known before January of y only when entry month + h ends by December
            # of y-1 (month index y*12). January of y itself is NOT known yet (review 2026-12-06).
            past = tab[(tab["y"] * 12 + tab["m"] + h) <= y * 12]
            m = int(past.groupby("m")["f"].median().idxmax())
            got = tab[(tab["y"] == y) & (tab["m"] == m)]["f"]
            if got.size:
                picks.append((y, m, float(got.iloc[0])))
        real = np.array([x[2] for x in picks])
        hind = tt[tt["m"] == best_m]["f"]
        out[f"{h}m"] = {
            "hold_months": h, "test_years": [int(test[0]), int(picks[-1][0])], "n_years": len(picks),
            "hindsight": {"month": MONTHS[best_m - 1], "median": r(hind.median()), "mean": r(hind.mean()),
                          "share_up": r((hind > 0).mean(), 3), "worst": r(hind.min())},
            "reality": {"median": r(np.median(real)), "mean": r(real.mean()), "share_up": r((real > 0).mean(), 3),
                        "worst": r(real.min()), "months_picked": {MONTHS[k - 1]: int(v) for k, v in
                                                                 pd.Series([x[1] for x in picks]).value_counts().items()}},
            "any_month": {"median": r(tt["f"].median()), "mean": r(tt["f"].mean()), "share_up": r((tt["f"] > 0).mean(), 3),
                          "worst": r(tt["f"].min())},
        }
    return out


def split(change: pd.Series, mask: pd.Series) -> dict:
    v = change[mask.reindex(change.index).fillna(False)].dropna()
    return {"n": int(v.size), "median": r(v.median()), "mean": r(v.mean()), "share_up": r((v > 0).mean(), 3),
            "p10": r(v.quantile(0.10)), "p90": r(v.quantile(0.90))}


def inflation(s: dict) -> dict:
    us = fred("CPIAUCNS").resample("MS").mean()
    yoy = us.pct_change(12).shift(1)  # previous month's print, as the platform does
    out = {"us_threshold": 0.04, "us_latest": {"month": us.index[-1].strftime("%Y-%m"), "yoy": r(us.pct_change(12).iloc[-1])}}
    for k in ("gold_usd", "silver_usd"):
        c12 = s[k].loc[START:].pct_change(12).dropna()
        out[k] = {"high": split(c12, yoy >= 0.04), "low": split(c12, yoy < 0.04)}
    ind = fred("INDCPIALLMINMEI").resample("MS").mean()
    end = ind.index[-1]
    real = {}
    for k in ("gold_inr", "silver_inr"):
        rows = []
        for y in START_YEARS:
            t0 = pd.Timestamp(f"{y}-01-01")
            nominal, prices = s[k][end] / s[k][t0], ind[end] / ind[t0]
            years = (end.year - y) + (end.month - 1) / 12
            rows.append({"start": y, "nominal_multiple": r(nominal, 2), "price_level_multiple": r(prices, 2),
                         "real_multiple": r(nominal / prices, 2), "real_growth_per_year": r((nominal / prices) ** (1 / years) - 1)})
        real[k] = rows
    out["india"] = {"cpi_ends": end.strftime("%Y-%m"), "after_inflation": real}
    return out


def rates_and_dollar(s: dict) -> dict:
    out = {}
    for name, series, band in (("real_yield", monthly(fred("DFII10")), 0.5), ("dollar_index", monthly(fred("DTWEXBGS")), None)):
        d12 = (series.diff(12) if band else series.pct_change(12)).dropna()
        cut = band if band else 0.03
        res = {"from": d12.index[0].strftime("%Y-%m"), "to": d12.index[-1].strftime("%Y-%m"),
               "latest": r(series.iloc[-1], 2), "rule": f"12-month change above +{cut} / below -{cut} / in between"}
        for k in ("gold_usd", "silver_usd"):
            c12 = s[k].pct_change(12).reindex(d12.index).dropna()
            m1 = pd.concat([s[k].pct_change(), series.diff() if band else series.pct_change()], axis=1).dropna()
            res[k] = {"rose": split(c12, d12 > cut), "fell": split(c12, d12 < -cut),
                      "flat": split(c12, d12.abs() <= cut),
                      "monthly_correlation": r(m1.loc[d12.index[0]:].corr().iloc[0, 1], 2)}
        out[name] = res
    return out


def now_and_ranges(p: pd.Series, us_yoy: pd.Series) -> dict:
    last = p.index[-1]

    def chg(m):
        return r(p.iloc[-1] / p.iloc[-1 - m] - 1)

    ath = p.max()
    trend = p > p.rolling(12).mean()
    mom = p > p.shift(3)
    infl = (us_yoy >= 0.04).reindex(p.index).ffill().fillna(False)
    usable = p.rolling(12).mean().notna() & (p.index >= pd.Timestamp(START))
    conds = [("trend", trend == bool(trend.iloc[-1])), ("momentum", mom == bool(mom.iloc[-1])),
             ("inflation", infl == bool(infl.iloc[-1]))]
    horizons = {}
    for name, h in (("1y", 12), ("5y", 60)):
        fwd = p.shift(-h) / p - 1

        def dist(mask):
            v = fwd[mask].dropna()
            if v.size < 10:
                return None
            pc = {f"p{q}": r(v.quantile(q / 100)) for q in (10, 25, 50, 75, 90)}
            return {"n": int(v.size), **pc, "share_up": r((v > 0).mean(), 3), "worst": r(v.min()), "best": r(v.max()),
                    "price": {k: r(p.iloc[-1] * (1 + x), 0) for k, x in pc.items()}}

        similar, used = None, []
        for k in range(len(conds), 0, -1):
            mask = usable.copy()
            for _, m in conds[:k]:
                mask &= m
            d = dist(mask)
            if d and d["n"] >= 30:
                similar, used = d, [n for n, _ in conds[:k]]
                break
        horizons[name] = {"months": h, "all_history": dist(usable), "similar": similar, "similar_conditions": used}
    return {"month": last.strftime("%Y-%m"), "price": r(p.iloc[-1], 2),
            "change": {"1m": chg(1), "3m": chg(3), "12m": chg(12), "5y": chg(60)},
            "all_time_high": {"month": p.idxmax().strftime("%Y-%m"), "price": r(ath, 2), "distance": r(p.iloc[-1] / ath - 1)},
            "trend_up": bool(trend.iloc[-1]), "momentum_up": bool(mom.iloc[-1]), "high_inflation": bool(infl.iloc[-1]),
            "ranges": horizons}


def roughness(p: pd.Series) -> dict:
    p = p.loc[START:]
    ch = p.pct_change().dropna()
    yearly = p.resample("YS").last().pct_change().dropna()
    return {"swing_per_year": r(ch.std(ddof=1) * np.sqrt(12)), "deepest_fall": r((p / p.cummax() - 1).min()),
            "best_calendar_year": {"year": int(yearly.idxmax().year), "change": r(yearly.max())},
            "worst_calendar_year": {"year": int(yearly.idxmin().year), "change": r(yearly.min())},
            "share_of_years_up": r((yearly > 0).mean(), 3), "calendar_years": int(yearly.size)}


def main() -> None:
    s = load()
    us_yoy = fred("CPIAUCNS").resample("MS").mean().pct_change(12).shift(1)
    metals = {}
    for k in ("gold_usd", "gold_inr", "silver_usd", "silver_inr"):
        p = s[k]
        below = (p / p.cummax() - 1).loc[START:]
        metals[k] = {
            "unit": {"gold_usd": "US$ per troy ounce", "silver_usd": "US$ per troy ounce",
                     "gold_inr": "rupees per 10 g", "silver_inr": "rupees per kg"}[k],
            "long_run": long_run(p), "falls": falls(p.loc["1973-01-01":]), "roughness": roughness(p),
            "month_pattern": month_pattern(p), "hindsight_vs_reality": hindsight_vs_reality(p),
            "now": now_and_ranges(p, us_yoy),
            "series": {"start": p.loc[START:].index[0].strftime("%Y-%m"),
                       "price": [r(x, 2) for x in p.loc[START:]], "below_peak": [r(x, 3) for x in below]},
        }
    ratio = (s["gold_usd"] / s["silver_usd"]).loc[START:]
    out = {
        "computed_on": date.today().isoformat(),
        "sources": ["worldbank_precious_metals_monthly.csv", "fred_DEXINUS.csv", "fred_CPIAUCNS.csv",
                    "fred_INDCPIALLMINMEI.csv", "fred_DFII10.csv", "fred_DTWEXBGS.csv"],
        "source_line": "World Bank commodity prices (monthly averages); US Federal Reserve (FRED)",
        "notes": ["Prices are monthly averages, so falls look a little shallower than in daily prices.",
                  "Rupee prices are the international price in rupees. Local prices add import duty, GST and dealer margin."],
        "last_month": s["gold_usd"].index[-1].strftime("%Y-%m"),
        "rupee": {"per_usd_1975_01": r(s["usdinr"]["1975-01-01"], 2), "per_usd_latest": r(s["usdinr"].iloc[-1], 2),
                  "latest_month": s["usdinr"].index[-1].strftime("%Y-%m")},
        "metals": metals,
        "inflation": inflation(s),
        "rates_and_dollar": rates_and_dollar(s),
        "gold_silver_ratio": {"latest": r(ratio.iloc[-1], 1), "median": r(ratio.median(), 1), "low": r(ratio.min(), 1),
                              "low_month": ratio.idxmin().strftime("%Y-%m"), "high": r(ratio.max(), 1),
                              "high_month": ratio.idxmax().strftime("%Y-%m"),
                              "yearly": [{"year": int(y.year), "ratio": r(v, 1)} for y, v in ratio.resample("YS").mean().items()]},
    }
    OUT.parent.mkdir(parents=True, exist_ok=True)
    OUT.write_text(json.dumps(out, separators=(",", ":")), encoding="utf-8")

    # self-check: the smallest things that fail if the logic breaks
    g = s["gold_usd"]
    assert g["1960-01-01"] == 35 and g["1975-01-01"] == 176, "World Bank file is not the expected one"
    assert abs(s["gold_inr"].iloc[-1] - g.iloc[-1] * s["usdinr"].iloc[-1] * 10 / OZ_G) < 1e-6
    lr = metals["gold_usd"]["long_run"][0]
    assert abs(lr["multiple"] - g.iloc[-1] / 176) < 0.01
    assert all(len(h["changes"]) == 12 for h in metals["gold_usd"]["month_pattern"]["heatmap"])
    print(f"wrote {OUT} ({OUT.stat().st_size / 1024:.0f} KB)")


if __name__ == "__main__":
    main()
