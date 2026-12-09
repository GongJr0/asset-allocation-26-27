import numpy as np
import pandas as pd
from scipy.stats import kurtosis, norm, skew


def drawdown(r):
    eq = (1 + r).cumprod()
    return eq / eq.cummax().clip(lower=1.0) - 1


def max_drawdown_episode(dd):
    trough = dd.idxmin()
    before, after = dd.loc[:trough], dd.loc[trough:]
    peak = before[before == 0].index.max()
    recovery = after[after == 0].index.min()
    return (dd.index[0] if pd.isna(peak) else peak), trough, recovery


def metric_table(r, rf, periods=252):
    ex = r - rf.reindex(r.index)
    years = len(r) / periods
    cagr = (1 + r).prod() ** (1 / years) - 1
    dd = drawdown(r)
    peak, _, recovery = max_drawdown_episode(dd)
    var = r.quantile(0.05)
    sharpe = ex.mean() / ex.std() * np.sqrt(periods)
    se = lo_sharpe_se(r, rf, periods)
    return pd.Series({
        "Ann. return (CAGR)": cagr,
        "Ann. volatility": r.std() * np.sqrt(periods),
        "Sharpe": sharpe,
        "Sortino": ex.mean() * periods / np.sqrt(periods * (ex.clip(upper=0) ** 2).mean()),
        "Calmar": cagr / -dd.min(),
        "Max drawdown": dd.min(),
        "Max DD duration (days)": dd.loc[peak:recovery if pd.notna(recovery) else None].size - 1,
        "VaR 95%": -var,
        "CVaR 95%": -r[r <= var].mean(),
        "Lo (2002) SE of Sharpe": se,
        "Sharpe t-stat": sharpe / se,
        "p-value": 2 * (1 - norm.cdf(np.abs(sharpe / se)))
    })


def lo_sharpe_se(r, rf, periods=252):
    ex = r - rf.reindex(r.index)
    sr = ex.mean() / ex.std()
    return np.sqrt((1 + 0.5 * sr ** 2) / len(ex) * periods)


def prob_sharpe(r, rf, sr_bench=0.0):
    """P(true Sharpe > sr_bench) under the skew and kurtosis of the excess returns.

    Sharpe ratios are per period, not annualised.
    """
    ex = (r - rf.reindex(r.index)).dropna()
    sr = ex.mean() / ex.std()
    s, k = skew(ex), kurtosis(ex, fisher=False)
    z = (sr - sr_bench) * np.sqrt(len(ex) - 1) / np.sqrt(1 - s * sr + (k - 1) / 4 * sr ** 2)
    return norm.cdf(z)


def expected_max_sharpe(sd, n):
    """Expected maximum of `n` independent zero-mean Sharpe estimates with standard deviation `sd`."""
    g = np.euler_gamma
    return sd * ((1 - g) * norm.ppf(1 - 1 / n) + g * norm.ppf(1 - 1 / (n * np.e)))
