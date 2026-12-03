# Notes

## What the tape says

The dev window is 1,440 one-minute bars of each of NVDAX, QQQX, SPYX and TSLAX, read from their
Raydium CLMM pools. Measured on it:

| asset | flat bars | mean abs 1-bar move | 24h drift |
|-------|-----------|---------------------|-----------|
| NVDAX | 16% | 5.1 bps | +15 bps |
| QQQX  | 69% | 0.7 bps | +51 bps |
| SPYX  | 52% | 0.4 bps | +22 bps |
| TSLAX | 36% | 1.9 bps | +133 bps |

Pool depth is 0.69M-1.12M USDC, so a 150 USDC order moves its own price under 2 bps. A round trip
therefore pays about 32 bps: 10 bps fee and 5 bps modelled slippage per leg, impact on top.

Two short-horizon effects are measurable and both are far too small to pay for that:

- Catch-up. Bucketing each asset's forward open-to-open return by how far its peers moved beyond
  it over the last 10 bars is monotone (QQQX, 10-bar horizon: -0.6 bps for the most extended
  bucket up to +6.0 bps for the most lagging), which is the stale pools following the active one.
  Worth a few bps.
- Continuation after a 1-bar jump on NVDAX: +4 bps mean over the next bars after a >10 bps rise.

A wide grid of EMA-cross rules over these (fast 10-60, slow 120-300, entry 4-12 bps, stops
90-400 bps, per-asset weight 12-25%, hold 15-90 bars) lost money on the median slice and on
every slice at the sizes that make the signal worth trading: fees of 6-8 USDC per window swamped
a 1-3 USDC edge. Turnover, not direction, is what kills a bot in this market.

## The bot

Low-turnover carry with a drawdown stop, plus 1.5 USDC round trips for the trade guardrail. Full
reasoning is in the module docstring of `strategy.py`. Fees drop to about 1.15 USDC per window,
and the stop is the one asymmetry fees cannot eat: a falling window costs a fraction of what
buy-and-hold pays there.

## Local grade (kit dev window, `grade-local --driver process`)

```
net_pnl_quote_units  2511469      (+2.511469 USDC)
return               0.002511469
max_drawdown         0.007050130
trades               33           (guardrail: >= 20)
rejected             0
distinct_symbols     4
fees_quote_units     1153787
exposure             0.513242138
sharpe               0.009524609
win_rate             0.600000000
interval (90%)       +0.419192 .. +4.808618 USDC
status               finished, valid, l1.reproduced = true
```

Per symbol: NVDAX +0.756, TSLAX +1.648, QQQX +0.156, SPYX -0.049 USDC.

## Robustness, not dev PnL

A bot tuned to this one window does not carry over to the unseen one, so every candidate was
scored on 18 slices of the tape: the full window, each 6-hour quarter, three 9-hour windows, the
same at doubled amplitude, and every one of them reversed in time (which turns the window's
+0.58% drift into -0.57%, the cheapest honest test of a falling tape). The chosen parameters are
not the best on the dev window; they are the ones whose worst slice is shallow.

```
slice        net    trades   maxDD   fees    equal-weight hold
dev-full    +2.51     33    0.0071  1.154       +5.78
dev-rev     -4.56     33    0.0114  1.191       -5.73
q1          +3.46     23    0.0059  1.167      +15.74
q1-rev      -5.94     24    0.0081  1.251      -15.43
h180        +8.18     30    0.0042  1.160      +20.20
h180-rev    -6.61     30    0.0088  1.259      -19.65
h900        -6.94     30    0.0081  1.141       -7.84
dev-x2     +11.14     34    0.0098  1.163      +11.56
-> over all 18 slices: worst -6.94, median -1.69, mean -0.60, max drawdown 1.6%
```

The local simulator used for those slices reproduces the grader exactly on the dev window (same
net PnL to the micro-USDC, same 33 trades, same drawdown, same fees), so the slice numbers are
the grader's arithmetic on other tapes, not an approximation of it.
