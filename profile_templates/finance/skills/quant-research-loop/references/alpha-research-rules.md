# Alpha research rulebook (the maker reads this first)

This is the procedure manual for Stage 2 (signal generation). It is a **living
document**: every loss in the lessons log below gets promoted into `## Rules`, so
the next run starts from hard-won constraints instead of a blank page. Without it,
every loop run starts from zero. With it, intent compounds.

## Goal
Generate systematic signals with a stated, testable edge - not a vibe. Each signal
must declare: the thesis, the holding period, the universe, the entry/exit logic,
and the data vintage it was researched on.

## Rules (constraints the maker must satisfy before proposing)
- A signal ships to the checker only if its in-sample Sharpe is above the bar in
  `backtest-verification.md` across the required number of windows.
- Position size capped per the profile's `position-sizer` skill; default ceiling
  2% of capital per signal until a human raises it.
- Cap sector exposure at 30% and single-name gross at the firm limit.
- Skip signals on FOMC announcement days.
- Skip signals inside a 48-hour window before a scheduled earnings release.
- No look-ahead: every feature must be computable at the decision timestamp.
  Point-in-time data only; no restated fundamentals.
- Record the data source and as-of timestamp. A signal researched on an unknown
  vintage is not verifiable and must not be proposed.
- Free SEC EDGAR is the default source. A paid feed requires recorded sign-off
  (see `../../../CONNECTORS.md`) before it is used in research.

## Lessons learned (append-only; promote durable ones into Rules)
Use `quant_loop.py lesson` to append here from a run, then lift the durable ones
up into `## Rules`. Examples of the format (illustrative, replace with real ones):

- 2026-02-14: Lost 4.2% holding into an earnings print. New rule: skip any signal
  inside 48h before a scheduled earnings release. (promoted)
- 2026-03-08: Sector exposure breached on a crowded factor. New rule: cap sector
  exposure at 30%. (promoted)
- 2026-04-22: Momentum signal blew up on an FOMC surprise. New rule: kill momentum
  signals on FOMC days. (promoted)

## What "done" means for the maker
The maker is done with a signal when it satisfies every Rule above and is
registered via `quant_loop.py propose`. It is NOT done because the maker believes
the signal is good - that judgement belongs to the independent checker in Stage 3.
The maker never grades its own work.
