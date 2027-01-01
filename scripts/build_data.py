#!/usr/bin/env python3
"""
Fetch daily OHLC for all theme ETFs and compute the Themes-tab metrics.
Runs headless in GitHub Actions after US close. Output: docs/snapshot.json

Metric definitions (replicating the Excel tab, bugs fixed):
  daily        = close / prev_close - 1
  roll_w       = close / close[5 sessions ago] - 1
  roll_m       = close / close[21 sessions ago] - 1
  ytd          = close / last close of prior year - 1
  w1 / m1 / y1 = calendar 7/30/365-day lookups (nearest prior session)
  off52h       = close / max(close, 252 sessions) - 1        # FIXED sign convention
  vs10/21/50   = close / SMA(n) - 1
  g6_50        = SMA6 > SMA50 ; g21_50 = SMA21 > SMA50
  rs_line      = close / SPY_close
  rs_sts       = percentile rank (inclusive) of today's RS value within
                 trailing 63 sessions of RS values                # FIXED: no #NUM! on short history (needs >=21 obs, else null)
  intraday     = close / open - 1
"""
import json, sys, time, datetime as dt
from pathlib import Path

import pandas as pd

ROOT = Path(__file__).resolve().parent.parent
UNIVERSE = json.loads((ROOT / "scripts" / "universe.json").read_text())
OUT = ROOT / "docs" / "snapshot.json"

SYM = {u["ticker"]: u.get("yahoo", u["ticker"]) for u in UNIVERSE}
TICKERS = sorted(set(SYM.values()) | {"SPY"})


def fetch_history() -> pd.DataFrame:
    """Adjusted daily closes + opens, ~420 sessions. yfinance primary, stooq fallback."""
    import yfinance as yf
    df = yf.download(TICKERS, period="2y", interval="1d",
                     auto_adjust=True, progress=False, group_by="ticker", threads=True)
    return df


def stooq_fallback(ticker: str) -> pd.DataFrame | None:
    try:
        from pandas_datareader import data as pdr
        d = pdr.DataReader(f"{ticker}.US", "stooq").sort_index()
        return d
    except Exception:
        return None


# NOTE: HK counter selection used to be dynamic. That code was removed because it
# guessed the HKD twin by swapping the leading digit, which is not a rule: 2191 is
# SF Real Estate Investment Trust, not Global X China Semiconductor, and 2001 is
# China New Higher Education Group, not Premia China USD Property Bond -- and 2001
# won the volume test, so the wrong security was priced into that row. It also
# compared USD turnover against HKD turnover without converting, biasing every
# comparison ~7.8x toward the HKD twin. The winning counter for each pair is now
# hardcoded in universe.json; re-check it if HK liquidity shifts materially.


def metrics_for(close: pd.Series, open_: pd.Series, spy: pd.Series) -> dict:
    close = close.dropna()
    if len(close) < 60:
        return {}
    c = close.iloc[-1]
    m = {}
    m["price"] = round(float(c), 4)
    m["intraday"] = float(c / open_.dropna().iloc[-1] - 1) if len(open_.dropna()) else None
    m["daily"] = float(c / close.iloc[-2] - 1)
    m["roll_w"] = float(c / close.iloc[-6] - 1)
    m["roll_m"] = float(c / close.iloc[-22] - 1) if len(close) >= 22 else None
    # YTD: last close strictly before Jan 1 of current year
    year = close.index[-1].year
    prior = close[close.index < pd.Timestamp(year, 1, 1)]
    m["ytd"] = float(c / prior.iloc[-1] - 1) if len(prior) else None
    # calendar lookbacks
    for key, days in (("w1", 7), ("m1", 30), ("y1", 365)):
        cutoff = close.index[-1] - pd.Timedelta(days=days)
        ref = close[close.index <= cutoff]
        m[key] = float(c / ref.iloc[-1] - 1) if len(ref) else None
    # 52wk high (fixed sign: at high = 0, below high = negative)
    hi = close.tail(252).max()
    m["off52h"] = float(c / hi - 1)
    # SMAs
    for n in (6, 10, 21, 50):
        m[f"sma{n}"] = float(close.tail(n).mean()) if len(close) >= n else None
    m["vs10"] = c / m["sma10"] - 1
    m["vs21"] = c / m["sma21"] - 1
    m["vs50"] = c / m["sma50"] - 1
    m["g6_50"] = "YES" if m["sma6"] > m["sma50"] else "NO"
    m["g21_50"] = "YES" if m["sma21"] > m["sma50"] else "NO"
    # RS vs SPY + percentile rank over trailing 63 sessions (inclusive -> no #NUM!)
    rs = (close / spy.reindex(close.index)).dropna().tail(63)
    m["rs_sts"] = float((rs <= rs.iloc[-1]).mean()) if len(rs) >= 21 else None
    # 1-Month RS: excess rolling-monthly return vs SPY
    if len(close) >= 22 and len(spy) >= 22:
        m["rs_1m"] = float((c / close.iloc[-22]) / (spy.iloc[-1] / spy.iloc[-22]) - 1)
    else:
        m["rs_1m"] = None
    # IBD-style RS raw score: weighted excess return vs SPY at 3/6/9/12M
    def xret(n):
        sc = close.iloc[-n] if len(close) >= n else None
        ss = spy.iloc[-n] if len(spy) >= n else None
        return float((c/sc)/(spy.iloc[-1]/ss)-1) if sc and ss else None
    q3,q6,q9,q12 = xret(63),xret(126),xret(189),xret(252)
    parts = [(q3,0.4),(q6,0.2),(q9,0.2),(q12,0.2)]
    valid = [(v,w) for v,w in parts if v is not None]
    m["rs_raw"] = sum(v*w for v,w in valid)/sum(w for _,w in valid) if valid else None
    return m


def main():
    hist = fetch_history()
    spy = hist["SPY"]["Close"].dropna()
    rows = []
    for u in UNIVERSE:
        t = u["ticker"]
        y = SYM[t]

        try:
            close, open_ = hist[y]["Close"], hist[y]["Open"]
        except KeyError:
            close = open_ = pd.Series(dtype=float)
        if close.dropna().empty:
            try:
                import yfinance as yf
                solo = yf.download(y, period="2y", interval="1d",
                                   auto_adjust=True, progress=False)
                if not solo.empty:
                    close = solo["Close"].squeeze(); open_ = solo["Open"].squeeze()
            except Exception:
                pass
        # The ETPM* alternate-symbol fallback was removed. It tried one flat list
        # of numeric codes for every ETPM ticker and took the first that returned
        # data, with no ticker-to-symbol mapping -- so a single resolving code would
        # have been written into the platinum, palladium and basket rows alike. None
        # of the four codes it probed had ever resolved, so it was 12 failed calls a
        # run. ETPMPM/ETPMPT/ETPMPD all trade normally on ASX; Yahoo simply does not
        # carry them. Leave the rows blank until it does.
        if close.dropna().empty:
            sq = stooq_fallback(y)
            if sq is not None and not sq.empty:
                close, open_ = sq["Close"], sq["Open"]
        m = metrics_for(close, open_, spy)
        # Live AUM + expense ratio for every ticker WITHOUT a leveraged L/S pair
        if not (u.get("long") or u.get("short")):
            try:
                import yfinance as yf
                info = yf.Ticker(y).info or {}
                ta = info.get("totalAssets")
                if ta:
                    m["mcap"] = float(ta)
                er = (info.get("netExpenseRatio")
                      or info.get("annualReportExpenseRatio")
                      or info.get("expenseRatio"))
                if er:
                    er = float(er)
                    # Yahoo returns these fields in PERCENT units (0.09 == 0.09%), verified
                    # against published iShares fact sheets. Convert to a fraction.
                    frac = er / 100.0
                    # Sanity band: real expense ratios span ~0.01% to ~5%. If dividing puts
                    # the value outside that band, the source was already a fraction.
                    if not (0.00005 <= frac <= 0.05):
                                frac = er
                    if 0.00005 <= frac <= 0.05:
                                m["exp"] = round(frac, 6)
            except Exception:
                pass  # keep static values from universe.json
        # Live TTM yield for income ETFs (universe entries carrying a 'yield' field)
        if u.get("yield") is not None and m.get("price"):
            try:
                import yfinance as yf
                divs = yf.Ticker(y).dividends
                if divs is not None and len(divs):
                    divs.index = divs.index.tz_localize(None)
                    cutoff = pd.Timestamp.utcnow().tz_localize(None) - pd.Timedelta(days=365)
                    ttm = float(divs[divs.index >= cutoff].sum())
                    if ttm > 0:
                        m["yield"] = round(ttm / m["price"], 5)
            except Exception:
                pass  # keep last known yield from universe.json
        rows.append({**u, **m})
        # keys: group, theme, ticker, long, short + metrics

    as_of = str(spy.index[-1].date())
    # IBD-style RS Rating (1-99), ranked WITHIN each tab to match the US board.
    # Ranking across the whole universe pooled ASX bond ETFs with HK single-theme
    # funds, so both ends were dominated by the most volatile cohort and
    # everything else compressed toward the middle.
    for tab in {r.get("tab") for r in rows}:
        scores = [(i, r["rs_raw"]) for i, r in enumerate(rows)
                  if r.get("tab") == tab and r.get("rs_raw") is not None]
        if not scores:
            continue
        ranked = sorted(scores, key=lambda x: x[1])
        n = len(ranked)
        for rank, (i, _) in enumerate(ranked):
            rows[i]["rs_rating"] = max(1, min(99, round((rank / (n - 1)) * 98 + 1))) if n > 1 else 50

    # per-market last-session dates (representative tickers)
    def last_date(sym):
        try:
            s = hist[sym]["Close"].dropna()
            return str(s.index[-1].date()) if len(s) else None
        except Exception:
            return None
    asx_asof = last_date("VAS.AX") or last_date("IOZ.AX")
    hk_asof = last_date("2800.HK")
    OUT.write_text(json.dumps({"as_of": as_of, "asx_asof": asx_asof, "hk_asof": hk_asof,
                               "generated_utc": dt.datetime.utcnow().isoformat(timespec="seconds"),
                               "rows": rows}, indent=1))

    missing = [r["ticker"] for r in rows if "price" not in r]
    print(f"wrote {len(rows)} rows, as_of {as_of}; missing data: {missing or 'none'}")
    if len(missing) > len(rows) * 0.3:
        sys.exit(1)  # fail the workflow loudly rather than publish a mostly-empty board


if __name__ == "__main__":
    main()
