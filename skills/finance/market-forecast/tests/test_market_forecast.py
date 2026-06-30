"""Fast regression tests for the market-forecast skill.

These tests exercise the pure helper functions in scripts/forecast_market.py
without downloading or running TimesFM. No torch and no timesfm import is
required, so the suite runs in well under a second and can gate every change
to the forecasting math.

They lock down the four common-mistake traps in the TimesFM 2.5 forecast
contract:
  1. Quantile index mapping (median at index 5, not the mean at index 0; the
     80 percent band at indices 1 and 9, no off-by-one).
  2. infer_is_positive must be False for returns (which can go negative) and
     True for prices, levels and volumes.
  3. Backtest metrics (MAE, RMSE, MAPE) and interval coverage are computed
     correctly against hand-checkable numbers.
  4. The context-length guard rejects a series shorter than the 32-point
     minimum TimesFM needs.

TimesFM is Apache-2.0 licensed (Google). This suite only encodes the index
and shape contract of its forecast output; it does not bundle model code.
"""

import csv
import math
import sys
from datetime import date, timedelta
from pathlib import Path

import numpy as np
import pytest

# The pure helpers live next to this test package, in the skill's scripts dir.
SCRIPTS_DIR = Path(__file__).resolve().parent.parent / "scripts"
if str(SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPTS_DIR))

import forecast_market as fm  # noqa: E402

# Capture heavy-dependency state immediately after importing the module under
# test, so test_no_heavy_imports can prove the pure functions import cleanly
# even if a later test in the same process loads torch for some other reason.
_TORCH_AT_IMPORT = "torch" in sys.modules
_TIMESFM_AT_IMPORT = "timesfm" in sys.modules


# ---------------------------------------------------------------------------
# Helpers (tolerant of the exact public surface, strict on the math)
# ---------------------------------------------------------------------------
def _fn(*names):
    """Return the first callable in forecast_market matching one of names."""
    for name in names:
        func = getattr(fm, name, None)
        if callable(func):
            return func
    raise AttributeError(
        "forecast_market is missing a required function (tried: %s)"
        % ", ".join(names)
    )


def _first(mapping, keys):
    for key in keys:
        if key in mapping:
            return mapping[key]
    return None


def _extract_three(result):
    """Normalise extract_intervals output to (median, lower, upper, named).

    Accepts a dict, a namedtuple or object with .median/.lower/.upper, or a
    plain sequence. ``named`` is True only when the median, lower and upper
    bands can be addressed by name, which lets us additionally verify that the
    labels are not swapped.
    """
    if isinstance(result, dict):
        median = _first(result, ("median", "p50", "q50", "med", "point"))
        lower = _first(result, ("lower", "lower_80", "p10", "q10", "lo", "low"))
        upper = _first(result, ("upper", "upper_80", "p90", "q90", "hi", "high"))
        return median, lower, upper, True
    if all(hasattr(result, attr) for attr in ("median", "lower", "upper")):
        return result.median, result.lower, result.upper, True
    seq = list(result)
    if len(seq) == 3:
        return seq[0], seq[1], seq[2], False
    if len(seq) == 2:
        return None, seq[0], seq[1], False
    return None, None, None, False


def _const(arr, horizon):
    """Assert arr is a constant 1-D band of length horizon and return its value."""
    flat = np.asarray(arr, dtype=float).reshape(-1)
    assert flat.shape == (horizon,), "expected shape (%d,), got %r" % (
        horizon,
        flat.shape,
    )
    uniq = np.unique(flat)
    assert uniq.size == 1, "expected a constant band, got values %r" % (uniq,)
    return round(float(uniq[0]), 9)


def _mget(metrics, *keys):
    """Fetch a metric by name from a dict or attribute-style result."""
    if isinstance(metrics, dict):
        for key in keys:
            if key in metrics:
                return metrics[key]
    else:
        for key in keys:
            if hasattr(metrics, key):
                return getattr(metrics, key)
    raise AssertionError("metrics result missing key (tried: %s)" % ", ".join(keys))


def _approx_any(value, candidates):
    """True if value matches any candidate, allowing percent vs fraction units."""
    return any(value == pytest.approx(c, rel=1e-6, abs=1e-9) for c in candidates)


def _write_csv(path, n_rows):
    base = date(2024, 1, 1)
    with open(path, "w", newline="") as handle:
        writer = csv.writer(handle)
        writer.writerow(["date", "close"])
        for i in range(n_rows):
            writer.writerow(
                [(base + timedelta(days=i)).isoformat(), "%.6f" % (100.0 + i)]
            )


def _load_series(load_series, path):
    """Call load_series across a few plausible signatures.

    Wrong-signature attempts raise TypeError and are skipped. Any other
    exception (for example the minimum-context ValueError guard) propagates so
    the caller can assert on it.
    """
    target = str(path)
    forms = (
        lambda: load_series(target),
        lambda: load_series(target, "close"),
        lambda: load_series(target, column="close"),
        lambda: load_series(target, value_col="close"),
        lambda: load_series(target, col="close"),
        lambda: load_series(target, price_col="close"),
    )
    last_type_error = None
    for form in forms:
        try:
            return form()
        except TypeError as exc:  # wrong call signature, try the next form
            last_type_error = exc
            continue
    raise last_type_error


# ---------------------------------------------------------------------------
# 1. Quantile index mapping
# ---------------------------------------------------------------------------
def test_quantile_index_mapping():
    extract_intervals = _fn("extract_intervals", "extract_interval")

    # Build a (H, 10) quantile block where column j is filled with the value j.
    # A correct mapping must read q50 from index 5, q10 from index 1 and q90
    # from index 9. Index 0 is the MEAN, not q0.
    horizon = 6
    quantiles = np.zeros((horizon, 10), dtype=np.float32)
    for j in range(10):
        quantiles[:, j] = float(j)

    result = extract_intervals(quantiles)
    median, lower, upper, named = _extract_three(result)

    present = [band for band in (median, lower, upper) if band is not None]
    assert len(present) == 3, "extract_intervals must return median, lower and upper"

    values = {_const(median, horizon), _const(lower, horizon), _const(upper, horizon)}
    # The only way to land on exactly {1, 5, 9} is to read indices 1, 5 and 9.
    # Using index 0 for the median gives a 0, and any off-by-one shifts a value,
    # so either mistake breaks this set equality.
    assert values == {1.0, 5.0, 9.0}, (
        "intervals must come from quantile indices 1 (q10), 5 (q50) and 9 (q90); "
        "got %r" % (sorted(values),)
    )

    if named:
        # Labels are available, so also confirm they are not swapped.
        assert _const(median, horizon) == 5.0  # q50 at index 5, not the mean at index 0
        assert _const(lower, horizon) == 1.0   # q10 at index 1
        assert _const(upper, horizon) == 9.0   # q90 at index 9
        assert _const(lower, horizon) < _const(median, horizon) < _const(upper, horizon)


# ---------------------------------------------------------------------------
# 2. infer_is_positive selection
# ---------------------------------------------------------------------------
def test_returns_use_non_positive_inference():
    select = _fn(
        "select_infer_is_positive", "select_infer_positive", "infer_is_positive_for"
    )
    # Returns can go negative, so positivity must NOT be forced.
    assert select("return") is False
    # Prices, levels and volumes stay positive.
    assert select("price") is True


# ---------------------------------------------------------------------------
# 3. Backtest metrics and interval coverage
# ---------------------------------------------------------------------------
def test_backtest_metrics():
    backtest_metrics = _fn(
        "backtest_metrics",
        "compute_backtest_metrics",
        "compute_metrics",
        "evaluate_backtest",
        "metrics",
    )

    actual = np.array([10.0, 20.0, 30.0, 40.0])
    pred = np.array([12.0, 18.0, 33.0, 36.0])
    lower = np.array([9.0, 19.0, 35.0, 35.0])
    upper = np.array([13.0, 21.0, 40.0, 37.0])

    try:
        result = backtest_metrics(actual, pred, lower, upper)
    except TypeError:
        result = backtest_metrics(actual, pred, lower=lower, upper=upper)

    mae = _mget(result, "mae")
    rmse = _mget(result, "rmse")
    mape = _mget(result, "mape", "mape_pct")
    coverage = _mget(result, "coverage_pct", "coverage", "coverage_percent")

    # Absolute errors are [2, 2, 3, 4], so MAE = 11 / 4 = 2.75.
    assert mae == pytest.approx(2.75)
    # Squared errors are [4, 4, 9, 16], mean 8.25, so RMSE = sqrt(8.25).
    assert rmse == pytest.approx(math.sqrt(8.25))
    # |error| / |actual| = [0.2, 0.1, 0.1, 0.1], mean 0.125 -> 12.5 percent.
    assert _approx_any(mape, (12.5, 0.125)), "MAPE should be 12.5 percent (got %r)" % (
        mape,
    )
    # Only the first two actuals fall inside [lower, upper], so coverage = 50 percent.
    assert _approx_any(coverage, (50.0, 0.5)), (
        "coverage should be 50 percent of actuals inside the band (got %r)" % (coverage,)
    )


# ---------------------------------------------------------------------------
# 4. Context-length guard
# ---------------------------------------------------------------------------
def test_load_series_min_context(tmp_path):
    load_series = _fn(
        "load_series", "load_series_from_csv", "read_series", "load_prices"
    )

    # If the module exposes a minimum-context constant it must respect the
    # TimesFM floor of 32 points.
    for name in ("MIN_CONTEXT", "MIN_CONTEXT_LEN", "MIN_CONTEXT_POINTS", "MIN_POINTS"):
        if hasattr(fm, name):
            assert int(getattr(fm, name)) >= 32
            break

    # A long-enough series loads cleanly and preserves its length. load_series
    # may return the values array or a (values, dates) tuple; unwrap the tuple.
    long_csv = tmp_path / "long.csv"
    _write_csv(long_csv, 40)
    result = _load_series(load_series, long_csv)
    values = result[0] if isinstance(result, tuple) else result
    loaded = np.asarray(values, dtype=float).reshape(-1)
    assert loaded.size == 40

    # A series below the 32-point minimum must be rejected by the pure context
    # guard. Testing the guard directly (not load_series) checks the behavior at
    # its real seam, with no model load.
    guard = _fn("ensure_min_context", "check_min_context", "require_min_context")
    with pytest.raises(ValueError):
        guard(np.arange(10, dtype=np.float32))
    # A long-enough context passes the guard without raising.
    guard(np.arange(40, dtype=np.float32))


# ---------------------------------------------------------------------------
# 5. The pure helpers stay torch-free and timesfm-free
# ---------------------------------------------------------------------------
def test_no_heavy_imports():
    # Importing the pure helpers must not pull in torch or timesfm; the model is
    # loaded lazily only when an actual forecast runs. This keeps the suite fast
    # and runnable on the system python without the model venv.
    assert not _TORCH_AT_IMPORT, "importing forecast_market pulled in torch"
    assert not _TIMESFM_AT_IMPORT, "importing forecast_market pulled in timesfm"
