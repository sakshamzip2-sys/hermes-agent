import logging

import pytest

from hermes_cli.moa_config import normalize_moa_config


def _config_with_boole(value):
    return {
        "presets": {
            "review": {
                "truncation_marker": value,
                "native_advisor": {"enabled": value},
            }
        }
    }


@pytest.mark.parametrize(
    ("value", "expected"),
    [
        pytest.param(True, True, id="bool-true"),
        pytest.param(False, False, id="bool-false"),
        pytest.param("true", True, id="true"),
        pytest.param(" TRUE ", True, id="true-case-whitespace"),
        pytest.param("yes", True, id="yes"),
        pytest.param("on", True, id="on"),
        pytest.param("1", True, id="one"),
        pytest.param("false", False, id="false"),
        pytest.param(" FALSE ", False, id="false-case-whitespace"),
        pytest.param("no", False, id="no"),
        pytest.param("off", False, id="off"),
        pytest.param("0", False, id="zero"),
    ],
)
def test_moa_boolean_fields_coerce_predictable_values(value, expected):
    preset = normalize_moa_config(_config_with_boole(value))["presets"]["review"]

    assert preset["truncation_marker"] is expected
    assert preset["native_advisor"]["enabled"] is expected


@pytest.mark.parametrize("malformed", ["sometimes", 2, [], {}])
def test_moa_boolean_fields_warn_and_fall_back_to_field_defaults(malformed, caplog):
    caplog.set_level(logging.WARNING, logger="hermes_cli.moa_config")

    preset = normalize_moa_config(_config_with_boole(malformed))["presets"]["review"]

    assert preset["truncation_marker"] is True
    assert preset["native_advisor"]["enabled"] is False
    assert "truncation_marker" in caplog.text
    assert "native_advisor.enabled" in caplog.text
