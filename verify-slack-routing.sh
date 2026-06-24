#!/usr/bin/env bash
# Reproduce the proof for the Slack native integration + automatic profile routing
# feature. Runs every test that exercises the feature, via the canonical runner
# (CI-parity: hermetic env, subprocess isolation, no live network).
#
#   Usage:  ./verify-slack-routing.sh
#
# Exit code 0 == every check passed.
set -euo pipefail
cd "$(dirname "$0")"

echo "=================================================================="
echo " Slack native integration + automatic profile routing — PROOF"
echo "=================================================================="

# 1. Router brain (catalog, heuristic prefilter, classifier parsing, fail-open).
# 2. Gateway glue (_maybe_auto_route: routing, stickiness, fail-open, end-to-end).
# 3. Slack text-mention triggers (@oc / @OpenComputer tags + phrases + config).
# 4. Slack session-context orchestration guidance.
# 5. Regression: the broader gateway slack/profile/persona suites.
scripts/run_tests.sh \
  tests/gateway/test_agent_router.py \
  tests/gateway/test_auto_route_integration.py \
  tests/gateway/test_slack_mention_patterns.py \
  tests/test_persona_bindings.py \
  tests/gateway/test_session.py \
  tests/gateway/test_slack.py \
  tests/gateway/test_slack_mention.py \
  tests/gateway/test_persona_integration.py \
  tests/gateway/test_agent_profile_routing.py \
  -- -q

echo ""
echo "All Slack routing proof checks passed."
