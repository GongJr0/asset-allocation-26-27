import numpy as np
import pandas as pd
import yfinance as yf

GRID = list(range(3, 13))


def load_prices(ticker, start, end=None):
    d = yf.download(ticker, start=start, end=end, auto_adjust=True, progress=False)
    px = d["Close"].squeeze().dropna()
    return px.rename(ticker)


def load_rf(days):
    y = yf.download("^IRX", start=days[0], end=days[-1], auto_adjust=True, progress=False)["Close"].squeeze() / 100
    return ((1 + y) ** (1 / 252) - 1).reindex(days).ffill().shift(1).rename("rf")


def month_ends(px):
    """Closes on the last trading day of each completed month."""
    me = px.groupby(px.index.to_period("M")).tail(1)
    return me.iloc[:-1] if me.index[-1] == px.index[-1] else me


def tsmom_position(me, days, lookback):
    signal = (me / me.shift(lookback) - 1 > 0).astype(float)
    signal[me.shift(lookback).isna()] = np.nan
    return signal.reindex(days).ffill().shift(1)


def backtest(ret, rf, pos, start, end=None, cost_bp=5):
    cost = cost_bp / 1e4
    held = pos.loc[start:end].fillna(0.0)
    turnover = held.diff().abs()
    turnover.iloc[0] = abs(held.iloc[0])
    gross = held * ret.loc[start:end] + (1 - held) * rf.loc[start:end]
    return pd.DataFrame({"gross": gross, "net": gross - turnover * cost,
                         "pos": held, "turnover": turnover})

def buy_hold(ret, start, end=None, cost_bp=5):
    cost = cost_bp / 1e4
    gross = ret.loc[start:end].copy()
    gross.iloc[0] = 0.0
    turnover = pd.Series(0.0, index=gross.index)
    turnover.iloc[0] = 1.0
    return pd.DataFrame({"gross": gross, "net": gross - turnover * cost,
                         "pos": 1.0, "turnover": turnover})
