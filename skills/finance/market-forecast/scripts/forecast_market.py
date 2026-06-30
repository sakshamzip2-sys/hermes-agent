#!/usr/bin/env python3
"""Finance-grade time series forecasting with TimesFM 2.5 (torch).

Wraps Google's TimesFM 2.5 foundation model for forecasting financial
series (prices, levels, volumes, or returns) with an 80 percent
prediction interval and an optional walk-forward backtest.

The heavy model dependencies (torch, timesfm) are imported lazily inside
build_model() only. Every other function in this module is a pure helper
that depends on numpy alone, so the unit tests can import and exercise the
math without the model being installed.

Model attribution:
  TimesFM 2.5 (google/timesfm-2.5-200m-pytorch) by Google Research.
  Licensed under the Apache License, Version 2.0. This script is a wrapper;
  the forecasting weights and architecture are Google's work.

Runtime:
  This skill runs in an isolated venv. Invoke as:
    /Users/saksham/.hermes/vendor/timesfm/.venv/bin/python forecast_market.py ...
  Do not assume timesfm is on the system python.

DISCLAIMER:
  Output is a model-generated statistical forecast, not investment advice
  and not a final published figure. AI drafts; a human must review and sign
  off before the numbers are used anywhere.

Usage:
  forecast_market.py prices.csv --value-col close --horizon 20
  forecast_market.py prices.csv --value-col close --date-col date --horizon 20 --plot fc.png
  forecast_market.py returns.csv --value-col ret --series-type return --horizon 10 --backtest
  forecast_market.py vol.csv --value-col volume --series-type volume --horizon 30 --output fc.json
"""

from __future__ import annotations

import argparse
import csv
import json
import math
import os
import sys
from pathlib import Path

import numpy as np

# Minimum context TimesFM 2.5 needs per series.
MIN_CONTEXT = 32

# Quantile head layout for TimesFM 2.5 forecast output, shape (n_series, H, 10):
#   index 0 = MEAN (not q0), 1 = q10, 2 = q20, ... 5 = q50 (median), ... 8 = q80, 9 = q90.
# The 80 percent prediction interval spans q10 (index 1) to q90 (index 9).
Q_LOWER_80 = 1
Q_UPPER_80 = 9
Q_MEDIAN = 5

DISCLAIMER = (
    "Model-generated statistical forecast. Not investment advice and not a "
    "final published figure. Requires human review and sign-off."
)

MODEL_REPO = "google/timesfm-2.5-200m-pytorch"
MODEL_CREDIT = "TimesFM 2.5 (google/timesfm-2.5-200m-pytorch), Google Research, Apache-2.0"


# ---------------------------------------------------------------------------
# Pure functions (no torch / timesfm imports; safe to unit test standalone)
# ---------------------------------------------------------------------------


def select_infer_is_positive(series_type: str) -> bool:
    """Decide the TimesFM infer_is_positive flag from the series type.

    Prices, levels (index levels, rates expressed as levels), and volumes are
    non-negative quantities, so the model may constrain output to be positive.
    Returns can be negative, so the flag must be False for them. Any unknown
    type defaults to True (the safe choice for a level-like series).
    """
    if series_type is None:
        return True
    return series_type.strip().lower() != "return"


def extract_intervals(
    quantiles_one_series_2d,
    idx_lo: int = Q_LOWER_80,
    idx_hi: int = Q_UPPER_80,
    idx_median: int = Q_MEDIAN,
) -> dict:
    """Pull the median path and the 80 percent band from one series of quantiles.

    Args:
      quantiles_one_series_2d: array-like of shape (H, 10) for a single series,
        i.e. quantiles[i] from model.forecast(...). Column indices follow the
        TimesFM layout documented at the top of this module.
      idx_lo: lower-band column (default 1 = q10).
      idx_hi: upper-band column (default 9 = q90).
      idx_median: median column (default 5 = q50).

    Returns:
      dict with keys 'median', 'lower', 'upper', each a python list of floats.
    """
    arr = np.asarray(quantiles_one_series_2d, dtype=np.float64)
    if arr.ndim != 2:
        raise ValueError(
            f"Expected a 2D (H, n_quantiles) array for one series, got shape {arr.shape}"
        )
    n_q = arr.shape[1]
    for name, idx in (("idx_lo", idx_lo), ("idx_hi", idx_hi), ("idx_median", idx_median)):
        if not (0 <= idx < n_q):
            raise IndexError(f"{name}={idx} out of range for quantile axis of size {n_q}")
    return {
        "median": arr[:, idx_median].tolist(),
        "lower": arr[:, idx_lo].tolist(),
        "upper": arr[:, idx_hi].tolist(),
    }


def backtest_metrics(actual, pred, lower, upper) -> dict:
    """Compute error and calibration metrics for a held-out forecast window.

    Args:
      actual: realized values over the horizon.
      pred:   median forecast over the horizon.
      lower:  lower edge of the 80 percent band.
      upper:  upper edge of the 80 percent band.

    Returns:
      dict with 'mae', 'rmse', 'mape', 'coverage_pct'. MAPE is computed only
      over non-zero actuals (it is undefined at zero); if every actual is zero
      it is reported as NaN. coverage_pct is the share of actuals that fell
      inside the 80 percent band, which a well-calibrated model keeps near 80.
    """
    a = np.asarray(actual, dtype=np.float64)
    p = np.asarray(pred, dtype=np.float64)
    lo = np.asarray(lower, dtype=np.float64)
    hi = np.asarray(upper, dtype=np.float64)

    n = min(len(a), len(p), len(lo), len(hi))
    if n == 0:
        return {"mae": float("nan"), "rmse": float("nan"), "mape": float("nan"), "coverage_pct": float("nan")}
    a, p, lo, hi = a[:n], p[:n], lo[:n], hi[:n]

    err = a - p
    mae = float(np.mean(np.abs(err)))
    rmse = float(math.sqrt(np.mean(err ** 2)))

    nonzero = np.abs(a) > 0
    if nonzero.any():
        mape = float(100.0 * np.mean(np.abs(err[nonzero] / a[nonzero])))
    else:
        mape = float("nan")

    within = (a >= lo) & (a <= hi)
    coverage_pct = float(100.0 * np.mean(within))

    return {"mae": mae, "rmse": rmse, "mape": mape, "coverage_pct": coverage_pct}


def ensure_min_context(context, backtest=False):
    """Raise ValueError if the context is shorter than MIN_CONTEXT points.

    Pure function (no torch, no model load) so it can be unit tested directly
    and reused by main() as the single context-length guard before forecasting.
    """
    n = len(context)
    if n < MIN_CONTEXT:
        extra = " after holding out the backtest window" if backtest else ""
        raise ValueError(
            f"TimesFM needs at least {MIN_CONTEXT} context points{extra}; "
            f"got {n}. Provide a longer history or reduce --horizon."
        )


def load_series(csv_path, date_col=None, value_col=None):
    """Load a single numeric series (and optional dates) from a CSV.

    Args:
      csv_path:  path to the CSV file.
      date_col:  optional name of a date/time column (parsed if present).
      value_col: name of the value column. If None, the first numeric column
        (excluding the date column) is used.

    Returns:
      (values, dates) where values is a 1-D float32 numpy array with NaNs
      dropped, and dates is a pandas Series aligned to values or None.
    """
    import pandas as pd  # lazy: keeps the pure helpers importable without pandas

    df = pd.read_csv(csv_path)

    if value_col is None:
        numeric_cols = df.select_dtypes(include=[np.number]).columns.tolist()
        if date_col and date_col in numeric_cols:
            numeric_cols.remove(date_col)
        if not numeric_cols:
            raise ValueError(
                f"No numeric column found in {csv_path}. Pass --value-col explicitly. "
                f"Columns: {list(df.columns)}"
            )
        value_col = numeric_cols[0]

    if value_col not in df.columns:
        raise ValueError(
            f"Value column '{value_col}' not found. Available: {list(df.columns)}"
        )

    if date_col and date_col in df.columns:
        df[date_col] = pd.to_datetime(df[date_col], errors="coerce")

    mask = df[value_col].notna()
    values = df.loc[mask, value_col].to_numpy(dtype=np.float32)

    dates = None
    if date_col and date_col in df.columns:
        dates = df.loc[mask, date_col].reset_index(drop=True)

    return values, dates


def future_steps(dates, horizon: int):
    """Best-effort future timestamps for the forecast horizon, or None.

    Tries to infer the calendar frequency from the input dates and extend it
    forward. Falls back to None when dates are missing or the frequency cannot
    be inferred, in which case integer step numbers are used instead.
    """
    if dates is None:
        return None
    try:
        import pandas as pd

        d = pd.to_datetime(pd.Series(dates)).dropna()
        if len(d) < 3:
            return None
        freq = pd.infer_freq(d)
        if not freq:
            return None
        fut = pd.date_range(d.iloc[-1], periods=horizon + 1, freq=freq)[1:]
        return [ts.isoformat() for ts in fut]
    except Exception:
        return None


# ---------------------------------------------------------------------------
# Model boundary (the only function that imports torch / timesfm)
# ---------------------------------------------------------------------------


def build_model(series_type: str):
    """Load and compile TimesFM 2.5 for the given series type.

    This is the single function that pulls in torch and timesfm, so the math
    helpers above stay importable in environments without the model. Not unit
    tested. infer_is_positive is derived from the series type per the finance
    rule: False for returns (can go negative), True otherwise.
    """
    import torch
    import timesfm

    torch.set_float32_matmul_precision("high")

    model = timesfm.TimesFM_2p5_200M_torch.from_pretrained(MODEL_REPO)
    model.compile(
        timesfm.ForecastConfig(
            max_context=1024,
            max_horizon=256,
            normalize_inputs=True,
            use_continuous_quantile_head=True,
            force_flip_invariance=True,
            infer_is_positive=select_infer_is_positive(series_type),
            fix_quantile_crossing=True,
            per_core_batch_size=32,
        )
    )
    return model


def run_forecast(model, context, horizon: int) -> dict:
    """Run one forecast and return {'median','lower','upper'} lists.

    inputs is a list of 1-D float32 arrays. point has shape (1, H) (the median
    path); quantiles has shape (1, H, 10). We read the 80 percent band and the
    median from the quantile head so the band and the central path are
    internally consistent.
    """
    inputs = [np.asarray(context, dtype=np.float32)]
    _point, quantiles = model.forecast(horizon=horizon, inputs=inputs)
    return extract_intervals(quantiles[0])


# ---------------------------------------------------------------------------
# Preflight
# ---------------------------------------------------------------------------


def _import_run_checks():
    """Locate and import run_checks() from the vendored check_system module."""
    candidates = []
    env_dir = os.environ.get("TIMESFM_SCRIPTS_DIR")
    if env_dir:
        candidates.append(Path(env_dir))
    candidates.append(Path(__file__).resolve().parent)
    candidates.append(
        Path("/Users/saksham/.hermes/vendor/timesfm/timesfm-forecasting/scripts")
    )
    for d in candidates:
        try:
            if (d / "check_system.py").exists():
                sys.path.insert(0, str(d))
                from check_system import run_checks  # type: ignore

                return run_checks
        except Exception:
            continue
    return None


def run_preflight() -> bool:
    """Run the TimesFM system preflight. Returns True if forecasting may proceed."""
    run_checks = _import_run_checks()
    if run_checks is None:
        print(
            "WARNING: check_system not found; skipping preflight. "
            "Set TIMESFM_SCRIPTS_DIR or rerun with --skip-check to silence this.",
            file=sys.stderr,
        )
        return True
    report = run_checks("v2.5")
    if not report.passed:
        print("ERROR: system preflight FAILED; cannot forecast safely.", file=sys.stderr)
        if report.verdict_detail:
            print(f"  {report.verdict_detail}", file=sys.stderr)
        print("  Run check_system.py for the full report.", file=sys.stderr)
        return False
    print(f"Preflight OK ({report.mode}, suggested batch={report.recommended_batch_size}).")
    return True


# ---------------------------------------------------------------------------
# Output and reporting
# ---------------------------------------------------------------------------


def build_rows(intervals: dict, horizon: int, dates=None, actual=None) -> list:
    """Assemble per-step forecast rows for output and display."""
    fut = future_steps(dates, horizon)
    median = intervals["median"]
    lower = intervals["lower"]
    upper = intervals["upper"]
    rows = []
    for h in range(horizon):
        row = {
            "step": h + 1,
            "median": float(median[h]),
            "lower_80": float(lower[h]),
            "upper_80": float(upper[h]),
        }
        if fut is not None:
            row["date"] = fut[h]
        if actual is not None and h < len(actual):
            row["actual"] = float(actual[h])
        rows.append(row)
    return rows


def write_output(payload: dict, rows: list, output_path: str) -> None:
    """Write results as JSON (.json) or CSV (anything else)."""
    if output_path.lower().endswith(".json"):
        with open(output_path, "w") as f:
            json.dump(payload, f, indent=2)
        print(f"Wrote forecast JSON to {output_path}")
        return

    if not rows:
        print("Nothing to write.", file=sys.stderr)
        return
    fieldnames = list(rows[0].keys())
    with open(output_path, "w", newline="") as f:
        writer = csv.DictWriter(f, fieldnames=fieldnames)
        writer.writeheader()
        writer.writerows(rows)
    print(f"Wrote {len(rows)} forecast rows to {output_path}")


def make_plot(plot_path, context, intervals: dict, horizon: int, actual=None) -> None:
    """Plot recent context, the median forecast, and the 80 percent band."""
    import matplotlib

    matplotlib.use("Agg")  # headless backend; must precede pyplot import
    import matplotlib.pyplot as plt

    ctx = np.asarray(context, dtype=np.float64)
    tail = min(len(ctx), max(MIN_CONTEXT, 3 * horizon))
    ctx = ctx[-tail:]
    ctx_x = np.arange(len(ctx))
    fc_x = np.arange(len(ctx), len(ctx) + horizon)

    median = np.asarray(intervals["median"], dtype=np.float64)
    lower = np.asarray(intervals["lower"], dtype=np.float64)
    upper = np.asarray(intervals["upper"], dtype=np.float64)

    fig, ax = plt.subplots(figsize=(11, 5))
    ax.plot(ctx_x, ctx, color="#1f3b57", linewidth=1.4, label="Context")
    ax.plot(fc_x, median, color="#c1440e", linewidth=1.8, label="Median forecast")
    ax.fill_between(fc_x, lower, upper, color="#c1440e", alpha=0.18, label="80% interval")
    if actual is not None:
        a = np.asarray(actual, dtype=np.float64)[:horizon]
        ax.plot(fc_x[: len(a)], a, color="#2e7d32", linewidth=1.4, linestyle="--", label="Actual (held out)")
    ax.axvline(len(ctx) - 0.5, color="#999999", linewidth=0.8, linestyle=":")
    ax.set_xlabel("Step")
    ax.set_ylabel("Value")
    ax.set_title("TimesFM 2.5 forecast with 80% prediction interval")
    ax.legend(loc="best", fontsize=8)
    fig.text(0.01, 0.01, DISCLAIMER, fontsize=6, color="#666666")
    fig.tight_layout(rect=(0, 0.03, 1, 1))
    fig.savefig(plot_path, dpi=130)
    plt.close(fig)
    print(f"Wrote plot to {plot_path}")


def print_summary(series_label, series_type, horizon, rows, metrics=None) -> None:
    """Print a clean human-readable summary of the forecast."""
    print()
    print("=" * 68)
    print(f"  market-forecast  |  series: {series_label}  ({series_type})")
    print(f"  horizon: {horizon} steps  |  band: 80% prediction interval")
    print("=" * 68)

    preview = min(len(rows), 24)
    label = "date" if rows and "date" in rows[0] else "step"
    header = f"  {label:>12}  {'median':>14}  {'low(80%)':>14}  {'high(80%)':>14}"
    has_actual = bool(rows) and "actual" in rows[0]
    if has_actual:
        header += f"  {'actual':>14}"
    print(header)
    print("  " + "-" * (len(header) - 2))
    for row in rows[:preview]:
        key = row.get("date", row["step"])
        line = f"  {str(key):>12}  {row['median']:>14.4f}  {row['lower_80']:>14.4f}  {row['upper_80']:>14.4f}"
        if has_actual:
            line += f"  {row['actual']:>14.4f}"
        print(line)
    if len(rows) > preview:
        print(f"  ... {len(rows) - preview} more step(s) omitted; see --output for the full path.")

    if metrics is not None:
        print()
        print("  Backtest (last horizon held out):")
        print(f"    MAE         : {metrics['mae']:.6f}")
        print(f"    RMSE        : {metrics['rmse']:.6f}")
        mape = metrics["mape"]
        mape_str = "n/a (series crosses zero)" if math.isnan(mape) else f"{mape:.2f}%"
        print(f"    MAPE        : {mape_str}")
        print(f"    80% coverage: {metrics['coverage_pct']:.1f}%  (well-calibrated is near 80)")

    print()
    print(f"  Model: {MODEL_CREDIT}")
    print(f"  NOTE:  {DISCLAIMER}")
    print("=" * 68)


# ---------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------


def parse_args(argv=None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        prog="forecast_market.py",
        description=(
            "Forecast a financial time series with TimesFM 2.5 and an 80 percent "
            "prediction interval. Output is a draft for human review, not advice."
        ),
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog=f"Model: {MODEL_CREDIT}\n{DISCLAIMER}",
    )
    parser.add_argument("input", help="Path to the input CSV file")
    parser.add_argument("--value-col", help="Value column to forecast (default: first numeric column)")
    parser.add_argument("--date-col", help="Optional date/time column for future-step labels and plotting")
    parser.add_argument("--horizon", type=int, required=True, help="Number of steps to forecast ahead")
    parser.add_argument(
        "--series-type",
        choices=["price", "level", "volume", "return"],
        default="price",
        help="Series kind; 'return' allows negative output, others stay positive (default: price)",
    )
    parser.add_argument(
        "--backtest",
        action="store_true",
        help="Hold out the last <horizon> points, forecast them, and report error and coverage metrics",
    )
    parser.add_argument("--output", help="Write results to this path (.json for JSON, otherwise CSV)")
    parser.add_argument("--plot", metavar="PATH", help="Save a PNG of context, median forecast, and the 80 percent band")
    parser.add_argument("--skip-check", action="store_true", help="Skip the system preflight check")
    return parser.parse_args(argv)


def _die(msg: str, code: int = 1) -> None:
    print(f"ERROR: {msg}", file=sys.stderr)
    sys.exit(code)


def main(argv=None) -> int:
    args = parse_args(argv)

    if args.horizon < 1:
        _die("--horizon must be a positive integer.")
    if args.horizon > 256:
        _die("--horizon exceeds the model max of 256 steps.")

    # 1. Preflight.
    if args.skip_check:
        print("Skipping system preflight (--skip-check).")
    elif not run_preflight():
        return 1

    # 2. Load the series.
    try:
        values, dates = load_series(args.input, args.date_col, args.value_col)
    except (FileNotFoundError, ValueError) as exc:
        _die(str(exc))
        return 1  # unreachable; keeps type checkers happy

    series_label = args.value_col or "auto:first-numeric"

    # 3. Split for backtest if requested, then enforce the context floor.
    actual = None
    if args.backtest:
        if len(values) <= args.horizon:
            _die(
                f"Backtest needs more than --horizon ({args.horizon}) points; "
                f"got {len(values)}."
            )
        context = values[: -args.horizon]
        actual = values[-args.horizon :]
    else:
        context = values

    try:
        ensure_min_context(context, backtest=args.backtest)
    except ValueError as exc:
        _die(str(exc))

    print(
        f"Forecasting '{series_label}' ({args.series_type}): "
        f"{len(context)} context points, horizon {args.horizon}, "
        f"infer_is_positive={select_infer_is_positive(args.series_type)}."
    )

    # 4. Build the model and forecast.
    model = build_model(args.series_type)
    intervals = run_forecast(model, context, args.horizon)

    # 5. Metrics, rows, summary.
    metrics = None
    if args.backtest:
        metrics = backtest_metrics(actual, intervals["median"], intervals["lower"], intervals["upper"])

    forecast_dates = dates if not args.backtest else None
    rows = build_rows(intervals, args.horizon, dates=forecast_dates, actual=actual)
    print_summary(series_label, args.series_type, args.horizon, rows, metrics)

    # 6. Persist and plot.
    payload = {
        "series": series_label,
        "series_type": args.series_type,
        "horizon": args.horizon,
        "infer_is_positive": select_infer_is_positive(args.series_type),
        "band": "80% prediction interval (q10 to q90)",
        "forecast": rows,
        "backtest": metrics,
        "model": MODEL_REPO,
        "attribution": MODEL_CREDIT,
        "disclaimer": DISCLAIMER,
    }
    if args.output:
        write_output(payload, rows, args.output)
    if args.plot:
        make_plot(args.plot, context, intervals, args.horizon, actual=actual)

    return 0


if __name__ == "__main__":
    raise SystemExit(main())