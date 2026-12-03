"""Reward-trained allocation rule.

Features at a rebalance date are mapped to component weights by a small net, the
weights are held until the next rebalance, and the net is trained by
differentiating a path-level reward through the portfolio accounting. There is no
target variable.
"""

from dataclasses import dataclass
from typing import Callable, Literal
from types import SimpleNamespace

import numpy as np
import pandas as pd
import torch
import torch.nn.functional as F
from torch import Tensor, nn

# Layer sizes are fixed here rather than passed in; edit the source to change them.
HIDDEN = (32, 16)
DROPOUT = 0.1
EPS = 1e-8


@dataclass(frozen=True)
class Rollout:
    ret: Tensor  # [B, P] net portfolio return per holding period step
    weights: Tensor  # [B, D, N] weights set at each rebalance
    turnover: Tensor  # [B, D] one-way turnover at each rebalance
    periods_per_year: float
    rebalance: int

    @property
    def annual_turnover(self) -> Tensor:
        return self.turnover.mean(-1) * self.periods_per_year / self.rebalance


RewardFn = Callable[[Rollout], Tensor]


def _ann(r: Tensor, ppy: float) -> tuple[Tensor, Tensor]:
    return r.mean(-1) * ppy, r.std(-1) * ppy**0.5


def sharpe(rf: float = 0.0) -> RewardFn:
    def reward(roll: Rollout) -> Tensor:
        excess = roll.ret - rf / roll.periods_per_year
        mu, sd = _ann(excess, roll.periods_per_year)
        return mu / (sd + EPS)

    return reward


def log_wealth(turnover_penalty: float = 0.0) -> RewardFn:
    def reward(roll: Rollout) -> Tensor:
        growth = torch.log1p(roll.ret).mean(-1) * roll.periods_per_year
        return growth - turnover_penalty * roll.annual_turnover

    return reward


def mean_variance(gamma: float = 5.0) -> RewardFn:
    def reward(roll: Rollout) -> Tensor:
        mu, sd = _ann(roll.ret, roll.periods_per_year)
        return mu - 0.5 * gamma * sd**2

    return reward


def sortino(mar: float = 0.0) -> RewardFn:
    def reward(roll: Rollout) -> Tensor:
        excess = roll.ret - mar / roll.periods_per_year
        mu, _ = _ann(excess, roll.periods_per_year)
        down = excess.clamp(max=0.0).pow(2).mean(-1).sqrt() * roll.periods_per_year**0.5
        return mu / (down + EPS)

    return reward


def calmar(floor: float = 0.01) -> RewardFn:
    """``floor`` bounds the drawdown denominator; short paths otherwise explode."""

    def reward(roll: Rollout) -> Tensor:
        logw = torch.log1p(roll.ret).cumsum(-1)
        drawdown = (torch.cummax(logw, dim=-1).values - logw).amax(-1)
        cagr = logw[..., -1] / roll.ret.shape[-1] * roll.periods_per_year
        return cagr / drawdown.clamp(min=floor)

    return reward


class _ScoreNet(nn.Module):
    def __init__(self, n_features: int, n_components: int):
        super().__init__()
        sizes = (n_features, *HIDDEN)
        layers: list[nn.Module] = []
        for a, b in zip(sizes, sizes[1:]):
            layers += [nn.Linear(a, b), nn.Tanh(), nn.Dropout(DROPOUT)]
        layers.append(nn.Linear(sizes[-1], n_components))
        self.net = nn.Sequential(*layers)

    def forward(self, x: Tensor) -> Tensor:
        return self.net(x)


REWARDS = SimpleNamespace(
    sharpe=sharpe,
    log_wealth=log_wealth,
    mean_variance=mean_variance,
    sortino=sortino,
    calmar=calmar,
)


class NeuralAllocator:
    """Fit a feature-to-weight rule by maximising a path reward.

    Weights are produced either on the simplex (``normalize="softmax"``) or as a
    bounded tilt around ``base`` that sums to zero (``normalize="tilt"``, which
    permits shorts up to ``max_tilt``).

    The rule is a function of features only; holdings are not fed back as state,
    so turnover costs shape the fitted rule without explicit cost awareness.
    """

    def __init__(
        self,
        reward: RewardFn | None = None,
        rebalance: int = 21,
        horizon: int = 252,
        periods_per_year: float = 252.0,
        cost_bps: float = 5.0,
        normalize: Literal["softmax", "tilt"] = "softmax",
        max_tilt: float = 0.15,
        base: np.ndarray | None = None,
        lr: float = 1e-3,
        weight_decay: float = 1e-3,
        epochs: int = 200,
        batch_size: int = 32,
        batches_per_epoch: int = 20,
        patience: int = 25,
        val_frac: float = 0.25,
        seed: int = 0,
        device: str = "cpu",
    ):
        if horizon % rebalance:
            raise ValueError("horizon must be a whole number of rebalance periods")
        if reward is None:
            reward = sharpe()
        self.reward_fn = reward
        self.rebalance = rebalance
        self.horizon = horizon
        self.decisions = horizon // rebalance
        self.periods_per_year = periods_per_year
        self.cost_bps = cost_bps
        self.normalize = normalize
        self.max_tilt = max_tilt
        self.base = base
        self.lr = lr
        self.weight_decay = weight_decay
        self.epochs = epochs
        self.batch_size = batch_size
        self.batches_per_epoch = batches_per_epoch
        self.patience = patience
        self.val_frac = val_frac
        self.seed = seed
        self.device = device

    # ------------------------------------------------------------------ rollout

    def _weights(self, scores: Tensor) -> Tensor:
        if self.normalize == "softmax":
            return torch.softmax(scores, dim=-1)
        tilt = torch.tanh(scores)
        tilt = tilt - tilt.mean(-1, keepdim=True)
        return self._base + self.max_tilt * tilt

    def _roll(self, starts: Tensor) -> Rollout:
        k, d = self.rebalance, self.decisions
        offsets = torch.arange(d, device=starts.device) * k

        fidx = starts[:, None] + offsets[None, :]
        w = self._weights(self.net(self._X[fidx]))

        ridx = (
            starts[:, None, None]
            + offsets[None, :, None]
            + 1
            + torch.arange(k, device=starts.device)[None, None, :]
        )
        step = (w.unsqueeze(2) * self._R[ridx]).sum(-1)

        prev = torch.cat([self._base.expand(len(starts), 1, -1), w[:, :-1]], dim=1)
        turnover = (w - prev).abs().sum(-1)
        step = step - F.pad(turnover.unsqueeze(-1) * self.cost_bps / 1e4, (0, k - 1))

        return Rollout(step.flatten(1), w, turnover, self.periods_per_year, k)

    def _reward(self, starts: Tensor) -> Tensor:
        return self.reward_fn(self._roll(starts)).mean()

    # ---------------------------------------------------------------------- fit

    def _prepare(self, features: pd.DataFrame, returns: pd.DataFrame) -> None:
        idx = features.index.intersection(returns.index)
        features, returns = features.loc[idx], returns.loc[idx]
        if len(idx) <= self.decisions * self.rebalance:
            raise ValueError(f"{len(idx)} aligned rows is under one rollout horizon")
        self.feature_names_ = list(features.columns)
        self.component_names_ = list(returns.columns)
        self._X = torch.as_tensor(
            ((features - self._mu) / self._sd).to_numpy(np.float32),
            device=self.device,
        )
        self._R = torch.as_tensor(returns.to_numpy(np.float32), device=self.device)

    def fit(self, features: pd.DataFrame, returns: pd.DataFrame) -> "NeuralAllocator":
        """``features`` known at the close of each row, ``returns`` realised on it.

        Standardisation statistics come from this call only, so a walk-forward
        evaluation must refit per window to stay leak-free.
        """
        torch.manual_seed(self.seed)
        self._mu, self._sd = features.mean(), features.std().replace(0.0, 1.0)
        self._prepare(features, returns)

        n, n_comp = len(self._R), self._R.shape[1]
        span = self.decisions * self.rebalance

        self._base = torch.as_tensor(
            (
                np.full(n_comp, 1 / n_comp, np.float32)
                if self.base is None
                else np.asarray(self.base, np.float32)
            ),
            device=self.device,
        )
        self.net = _ScoreNet(self._X.shape[1], n_comp).to(self.device)

        split = int(n * (1 - self.val_frac))
        train = torch.arange(split - span, device=self.device)
        val = torch.arange(split, n - span, device=self.device)
        if not len(train) or not len(val):
            raise ValueError(
                f"{n} rows with val_frac={self.val_frac} leaves no room for a "
                f"{span}-step rollout on both sides of the split"
            )

        opt = torch.optim.AdamW(
            self.net.parameters(), lr=self.lr, weight_decay=self.weight_decay
        )
        best, best_state, stale = -np.inf, None, 0
        self.history_: list[tuple[float, float]] = []

        for _ in range(self.epochs):
            self.net.train()
            losses = []
            for _ in range(self.batches_per_epoch):
                starts = train[torch.randint(len(train), (self.batch_size,))]
                loss = -self._reward(starts)
                opt.zero_grad()
                loss.backward()
                nn.utils.clip_grad_norm_(self.net.parameters(), 1.0)
                opt.step()
                losses.append(-loss.item())

            self.net.eval()
            with torch.no_grad():
                score = self._reward(val).item()
            self.history_.append((float(np.mean(losses)), score))

            if score > best:
                best, stale = score, 0
                best_state = {k: v.clone() for k, v in self.net.state_dict().items()}
            else:
                stale += 1
                if stale >= self.patience:
                    break

        assert best_state
        self.net.load_state_dict(best_state)
        self.best_score_ = best
        return self

    # ------------------------------------------------------------------ predict

    def predict(self, features: pd.DataFrame) -> pd.DataFrame:
        """Weights the rule would set on each row of ``features``."""
        x = torch.as_tensor(
            ((features[self.feature_names_] - self._mu) / self._sd).to_numpy(
                np.float32
            ),
            device=self.device,
        )
        self.net.eval()
        with torch.no_grad():
            w = self._weights(self.net(x))
        return pd.DataFrame(
            w.cpu().numpy(), index=features.index, columns=self.component_names_
        )

    def score(self, features: pd.DataFrame, returns: pd.DataFrame) -> float:
        """Reward of one rollout starting at the first row of the given window."""
        self._prepare(features, returns)
        self.net.eval()
        with torch.no_grad():
            return self._reward(
                torch.zeros(1, dtype=torch.long, device=self.device)
            ).item()
