"""Cron-scoped default model (``cron.model`` in config.yaml) — cost tiering.

Scheduled jobs are background work and may be tiered onto a cheaper model
than the profile's interactive ``model.default``. Resolution for a job with
no per-job pin: ``cron.model`` > ``model.default``. A per-job ``model`` pin
always wins over both. ``cron/jobs.py`` ``_resolve_default_model_snapshot``
must mirror the same resolution so the drift guard snapshots what would
actually fire.
"""

from unittest.mock import MagicMock, patch

from cron.jobs import _resolve_default_model_snapshot
from cron.scheduler import run_job


class TestRunJobCronScopedModel:
    _RUNTIME = {
        "api_key": "test-key",
        "base_url": "https://example.invalid/v1",
        "provider": "openrouter",
        "api_mode": "chat_completions",
    }

    def _run(self, tmp_path, job):
        fake_db = MagicMock()
        with patch("cron.scheduler._hermes_home", tmp_path), \
             patch("cron.scheduler._resolve_origin", return_value=None), \
             patch("hermes_cli.env_loader.load_hermes_dotenv"), \
             patch("hermes_cli.env_loader.reset_secret_source_cache"), \
             patch("hermes_state.SessionDB", return_value=fake_db), \
             patch("hermes_cli.runtime_provider.resolve_runtime_provider",
                   return_value=self._RUNTIME), \
             patch("run_agent.AIAgent") as mock_agent_cls:
            mock_agent = MagicMock()
            mock_agent.run_conversation.return_value = {"final_response": "ok"}
            mock_agent_cls.return_value = mock_agent
            success, _, _, error = run_job(job)
        return success, error, mock_agent_cls

    def test_unpinned_job_uses_cron_model_over_model_default(self, tmp_path, monkeypatch):
        (tmp_path / "config.yaml").write_text(
            "model:\n  default: config-default-model\ncron:\n  model: cron-tier-model\n"
        )
        monkeypatch.delenv("HERMES_MODEL", raising=False)
        job = {"id": "tier-job", "name": "tier", "prompt": "hi", "model": None}

        success, error, mock_agent_cls = self._run(tmp_path, job)

        assert success is True
        assert error is None
        assert mock_agent_cls.call_args.kwargs["model"] == "cron-tier-model"

    def test_per_job_pin_beats_cron_model(self, tmp_path, monkeypatch):
        (tmp_path / "config.yaml").write_text(
            "model:\n  default: config-default-model\ncron:\n  model: cron-tier-model\n"
        )
        monkeypatch.delenv("HERMES_MODEL", raising=False)
        job = {"id": "pin-job", "name": "pin", "prompt": "hi", "model": "pinned-model"}

        success, error, mock_agent_cls = self._run(tmp_path, job)

        assert success is True
        assert mock_agent_cls.call_args.kwargs["model"] == "pinned-model"

    def test_cron_model_overwrites_env_like_model_default_does(self, tmp_path, monkeypatch):
        """A truthy config.yaml value overwrites HERMES_MODEL for unpinned jobs.

        This mirrors the long-standing ``model.default`` behaviour (a truthy
        config default overwrites the env fallback); ``cron.model`` slots into
        the same overwrite branch, so config-driven tiering wins on gateways
        that still export HERMES_MODEL.
        """
        (tmp_path / "config.yaml").write_text("cron:\n  model: cron-tier-model\n")
        monkeypatch.setenv("HERMES_MODEL", "env-model")
        job = {"id": "env-job", "name": "env", "prompt": "hi", "model": None}

        success, error, mock_agent_cls = self._run(tmp_path, job)

        assert success is True
        assert mock_agent_cls.call_args.kwargs["model"] == "cron-tier-model"

    def test_empty_cron_model_falls_back_to_model_default(self, tmp_path, monkeypatch):
        (tmp_path / "config.yaml").write_text(
            "model:\n  default: config-default-model\ncron:\n  model: \"\"\n"
        )
        monkeypatch.delenv("HERMES_MODEL", raising=False)
        job = {"id": "empty-job", "name": "empty", "prompt": "hi", "model": None}

        success, error, mock_agent_cls = self._run(tmp_path, job)

        assert success is True
        assert mock_agent_cls.call_args.kwargs["model"] == "config-default-model"

    def test_non_dict_cron_section_is_tolerated(self, tmp_path, monkeypatch):
        (tmp_path / "config.yaml").write_text(
            "model:\n  default: config-default-model\ncron: not-a-mapping\n"
        )
        monkeypatch.delenv("HERMES_MODEL", raising=False)
        job = {"id": "odd-job", "name": "odd", "prompt": "hi", "model": None}

        success, error, mock_agent_cls = self._run(tmp_path, job)

        assert success is True
        assert error is None
        assert mock_agent_cls.call_args.kwargs["model"] == "config-default-model"


class TestSnapshotMirrorsCronScopedModel:
    def _snapshot(self, tmp_path):
        with patch("cron.jobs.get_hermes_home", return_value=tmp_path):
            return _resolve_default_model_snapshot()

    def test_snapshot_prefers_cron_model(self, tmp_path):
        (tmp_path / "config.yaml").write_text(
            "model:\n  default: config-default-model\ncron:\n  model: cron-tier-model\n"
        )
        assert self._snapshot(tmp_path) == "cron-tier-model"

    def test_snapshot_empty_cron_model_falls_back(self, tmp_path):
        (tmp_path / "config.yaml").write_text(
            "model:\n  default: config-default-model\ncron:\n  model: \"\"\n"
        )
        assert self._snapshot(tmp_path) == "config-default-model"

    def test_snapshot_non_dict_cron_section_falls_back(self, tmp_path):
        (tmp_path / "config.yaml").write_text(
            "model: bare-string-model\ncron: not-a-mapping\n"
        )
        assert self._snapshot(tmp_path) == "bare-string-model"

    def test_snapshot_no_cron_section_unchanged_behaviour(self, tmp_path):
        (tmp_path / "config.yaml").write_text("model:\n  default: config-default-model\n")
        assert self._snapshot(tmp_path) == "config-default-model"
