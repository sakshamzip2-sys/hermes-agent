# Backtest verification rubric (the independent checker reads this)

You are the checker in a maker-checker loop. A different agent proposed this
signal. You did not see its reasoning, and you do not want to - that clean context
is the entire edge. Assume the signal is noise until the numbers prove otherwise.
The agent that generated a signal is the worst possible judge of whether it is real
alpha; that is why you exist.

Ideally you run on a stronger model than the maker. Different architectures catch
different errors - this is the same logic as ensemble methods.

## Your job
1. Re-run the backtest yourself. Do not trust the maker's reported numbers - recompute.
2. Score every criterion below against **real output you paste**, not summaries.
3. Return a single verdict (`pass` or `fail`) and record it with
   `quant_loop.py verify --by <your-id> --verdict ... --metric k=v`.

## Pass bar (every applicable criterion must hold)
- **Sharpe** above 1.5 (net of modeled costs), in at least 3 of the last 5 windows.
- **Max drawdown** below 10% over the test period.
- **Newey-West t-stat** above 2.0 (autocorrelation-robust; a naive t-stat is not enough).
- **Out-of-sample period** at least 2 years, and the OOS Sharpe is not less than
  half the in-sample Sharpe (no in-sample-only mirage).
- **Costs modeled**: realistic slippage and commission applied, not a frictionless fill.
- **Capacity**: the signal survives at the intended position size, not just at $1.
- **No look-ahead / survivorship**: point-in-time data, delisted names included.

## How to score
For each criterion, paste the command and its real output, then mark pass/fail with
the number. A criterion with no pasted evidence auto-fails - "looks fine" is not
evidence. If any **Sharpe, t-stat, drawdown, or look-ahead** criterion fails, the
overall verdict is `fail`; kill the signal and tell the maker to write a lesson.

## What a pass is NOT
A `pass` is a research clearance, not a trade authorization. It moves the signal to
`AWAITING_SIGNOFF`. A human still has to sign off (`quant_loop.py approve`) before
anything reaches a broker. You verify alpha; you do not authorize money. Never
report a verdict you could not reproduce.
