# Attribution

This skill wraps **Google TimesFM** (Time Series Foundation Model), a pretrained
decoder-only forecasting model from Google Research.

- Upstream: https://github.com/google-research/timesfm
- Model weights: `google/timesfm-2.5-200m-pytorch` (Hugging Face), downloaded on first use.
- License: Apache License 2.0 (Google LLC).
- Paper: "A Decoder-Only Foundation Model for Time-Series Forecasting" (ICML 2024), https://arxiv.org/abs/2310.10688

The TimesFM source is vendored (editable install) under `~/.hermes/vendor/timesfm`.
The bundled `scripts/check_system.py` and `references/*.md` are adapted from the
upstream `timesfm-forecasting` skill (Apache-2.0, author Clayton Young @borealBytes).

The `forecast_market.py` CLI and the finance framing in `SKILL.md` are original work
for the OpenComputer v2 finance profile and add no claim over the upstream model.
