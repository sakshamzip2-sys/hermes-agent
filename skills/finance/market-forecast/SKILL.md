---
name: market-forecast
description: Zero-shot foundation-model forecasting of financial and operating time series with Google TimesFM. Projects future prices, returns, trading volumes, revenue, AUM, fund flows, macro series (rates, CPI, FX), and operating KPIs from a single CSV, returning a point path plus calibrated prediction intervals (q10 to q90 risk bands) and an optional backtest for accuracy. Use when the user asks to "forecast" a series, "project the next N periods", "predict revenue / price / demand / volume", estimate a "prediction interval" or confidence band, or answer "what will X be next quarter / month / year". Statistical projection only, not investment advice; drafts require human sign-off.
---

# Market Forecast (TimesFM)

## Overview

This skill produces forward forecasts of financial and operating time series using
**TimesFM 2.5**, a pretrained **decoder-only time-series foundation model** from Google
Research. It works **zero-shot**: feed it a univariate history and it returns a point
forecast with calibrated quantile prediction intervals, with no model training, fitting, or
parameter tuning required. The 200M-parameter model handles context windows up to 16,384
points and downloads its weights (~800 MB) on first use from Hugging Face.

Typical finance uses: equity / index / FX / commodity prices, periodic returns, trading or
order volumes, quarterly revenue and other P&L lines, AUM and fund flows, macro series
(rates, CPI, unemployment), and internal operating KPIs.

## When to use

- The user wants to **forecast or project** a single time series forward N periods.
- A **probabilistic** answer is needed: a central path plus a calibrated risk band, not just
  a single number.
- The history is reasonably clean and regularly spaced (daily, weekly, monthly, quarterly).
- You want a foundation-model forecast instead of hand-tuning ARIMA / ETS parameters.

## When NOT to use (defer to other tools)

- You need **coefficient interpretation**, explicit AR / MA / seasonal terms, or statistical
  inference on the model itself -> use `statsmodels` (ARIMA / SARIMAX).
- You need classical decomposition, Granger causality, or vector autoregression -> use
  `statsmodels`.
- The data is **tabular / cross-sectional**, not a temporal sequence -> use `scikit-learn`.
- You need a fundamental, bottom-up valuation (e.g. a DCF) -> use the `dcf-model` skill.

TimesFM is univariate and pattern-based. It does not ingest your thesis, news, or causal
drivers, so it complements but does not replace those tools.

## Mandatory preflight

**Always run the system checker before the first model load** so a large series or a small
machine never crashes the host. Run it from the skill directory:

```bash
~/.hermes/vendor/timesfm/.venv/bin/python scripts/check_system.py
```

It verifies available RAM, GPU / MPS, disk space for the weight download, and the Python
version, and it can estimate memory for your specific dataset:

```bash
~/.hermes/vendor/timesfm/.venv/bin/python scripts/check_system.py \
  --num-series 50 --context-length 1024 --horizon 12 --estimate-only
```

If the checker blocks, reduce context length or process the series in smaller chunks before
continuing.

## How to run

TimesFM is installed in an **isolated venv**. It is NOT on the system Python, so always
invoke the scripts with the venv interpreter:

```
~/.hermes/vendor/timesfm/.venv/bin/python
```

`scripts/forecast_market.py` runs the full pipeline: preflight check, model load, CSV read,
forecast, and write-out. Provide a CSV with a date column and one or more numeric value
columns. Use `--series-type` to declare the data so the model is configured correctly
(`price`, `level`, `volume` are non-negative; `return` and any series that can go negative
set `infer_is_positive=False` internally).

Example 1, forecast a price series 12 periods ahead:

```bash
~/.hermes/vendor/timesfm/.venv/bin/python scripts/forecast_market.py prices.csv \
  --date-col date --value-col close \
  --series-type price --horizon 12 \
  --output close_forecast.csv
```

Example 2, forecast monthly returns (can be negative, so `--series-type return`):

```bash
~/.hermes/vendor/timesfm/.venv/bin/python scripts/forecast_market.py returns.csv \
  --date-col month --value-col monthly_return \
  --series-type return --horizon 6 \
  --output returns_forecast.csv
```

Example 3, backtest a quarterly revenue forecast (hold out the last horizon and score it):

```bash
~/.hermes/vendor/timesfm/.venv/bin/python scripts/forecast_market.py revenue.csv \
  --date-col quarter --value-col revenue \
  --series-type level --horizon 4 --backtest \
  --output revenue_backtest.csv
```

Notes:
- Each series needs at least **32 historical points**; more history is better.
- The script forecasts one series per run (the `--value-col` column). To forecast several
  series, run it once per column.
- For any custom plotting, call `matplotlib.use("Agg")` **before** importing `pyplot` so it
  runs headless.

## Interpreting output

`forecast_market.py` returns, per series and per future step, a **median point forecast** and
a set of quantiles. The model output is `(point, quantiles)` where
`point.shape == (n_series, horizon)` and `quantiles.shape == (n_series, horizon, 10)`.

- **Median (point forecast)** is the central, most-likely path. It equals quantile index 5.
- **80% prediction interval** runs from **q10 (index 1)** to **q90 (index 9)**. Read this as
  the **risk band**: roughly an 80% chance the realized value lands inside it. Always present
  and reason about the band, not just the point.

Quantile index map (the common trap is the first slice):

| Index | Quantile | Meaning |
| ----- | -------- | ------- |
| 0 | mean | average prediction, **NOT q0** |
| 1 | q10 | lower bound of the 80% PI |
| 2 | q20 | lower bound of the 60% PI |
| 5 | q50 | median = the point forecast |
| 8 | q80 | upper bound of the 60% PI |
| 9 | q90 | upper bound of the 80% PI |

So the 80% band for series `i` is `(quantiles[i, :, 1], quantiles[i, :, 9])`. A wider band
means more uncertainty; report it alongside the central figure.

## Backtest metrics

With `--backtest`, the script holds out the final `horizon` points, forecasts them from the
prior history, and scores the forecast against the actuals:

- **MAE** (Mean Absolute Error): average absolute miss, in the series' own units.
- **RMSE** (Root Mean Squared Error): like MAE but penalizes large misses more.
- **MAPE** (Mean Absolute Percentage Error): average miss as a percent of actual; avoid it
  when actuals cross or sit near zero (e.g. returns), where it is unstable.
- **Coverage**: share of held-out actuals that fell inside the 80% PI. A well-calibrated
  forecast lands near 80%. Much lower means the band is too tight (overconfident); much
  higher means it is too wide.

Use the backtest to set expectations before trusting a live forecast. A clean in-sample fit
with poor backtest accuracy is a signal to widen the band or defer to another method.

## Finance compliance and limitations

- **Not investment advice and not a final figure.** Output is a statistical projection from
  past patterns. Never present it as a recommendation, a target, or a published number.
- **AI drafts, humans sign off.** Per the finance profile's standard, every forecast is a
  draft that a qualified human must review and approve before it informs a decision or goes
  to a client.
- **Past patterns may not persist.** TimesFM is univariate and pattern-based: it does not see
  news, regime shifts, structural breaks, policy changes, or your thesis. Treat turning
  points and tail events with caution.
- **Minimum history.** Each series needs at least **32 context points**; short or sparse
  histories give unreliable forecasts.
- **Sign matters.** For returns, spreads, or any series that can go negative, use
  `--series-type return` so the model is not forced non-negative. Never clamp a return series
  to be positive.
- **Review the inputs.** Clean the data first (handle gaps, splits, currency, units, extreme
  outliers); garbage history yields garbage forecasts even with a strong model.

## Attribution

Forecasting is powered by **TimesFM** (Time Series Foundation Model) from Google Research,
released under the **Apache-2.0** license. Paper: "A decoder-only foundation model for
time-series forecasting" (ICML 2024), https://arxiv.org/abs/2310.10688. This is an open
release and not an officially supported Google product.