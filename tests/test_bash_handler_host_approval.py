"""
Tests for NEXUS-REV-01 host execution approval guard in BashHandler.
"""

import os
import subprocess
from unittest.mock import MagicMock, patch

import pytest

from core.execution_pkg.execution.handlers.bash_handler import (
    BashHandler,
    HostExecutionApprovalGuard,
)


@pytest.fixture
def host_handler(tmp_path):
    with patch.dict(
        os.environ,
        {
            "NEXUS_FF_SANDBOX_ENABLED": "false",
            "NEXUS_FF_HOST_EXECUTION_ALLOWED": "true",
        },
    ):
        return BashHandler(tmp_path)


class TestHostExecutionApproval:
    """Environment flag alone is never enough to execute on the host."""

    def test_host_disabled_by_default(self, tmp_path):
        with patch.dict(
            os.environ,
            {
                "NEXUS_FF_SANDBOX_ENABLED": "false",
                "NEXUS_FF_HOST_EXECUTION_ALLOWED": "false",
            },
        ):
            handler = BashHandler(tmp_path)
            result = handler.execute({"command": "echo hello"})
        assert result.status == "BLOCKED"
        assert "Validated host execution is disabled" in result.error

    def test_host_allowed_but_missing_token_blocked(self, host_handler):
        result = host_handler.execute({"command": "echo hello"})
        assert result.status == "BLOCKED"
        assert "per-call approval" in result.error

    def test_valid_token_executes_command(self, host_handler):
        token = host_handler.issue_host_approval("echo hello")
        completed = subprocess.CompletedProcess(["echo", "hello"], 0, "hello\n", "")
        with patch("subprocess.run", return_value=completed) as mock_run:
            result = host_handler.execute({"command": "echo hello", "approval_token": token})
        assert result.status == "SUCCESS"
        assert result.output == "hello\n"
        mock_run.assert_called_once()

    def test_token_is_single_use(self, host_handler):
        token = host_handler.issue_host_approval("echo hello")
        completed = subprocess.CompletedProcess(["echo", "hello"], 0, "hello\n", "")
        with patch("subprocess.run", return_value=completed):
            first = host_handler.execute({"command": "echo hello", "approval_token": token})
            second = host_handler.execute({"command": "echo hello", "approval_token": token})
        assert first.status == "SUCCESS"
        assert second.status == "BLOCKED"

    def test_token_bound_to_exact_command(self, host_handler):
        token = host_handler.issue_host_approval("echo hello")
        result = host_handler.execute({"command": "echo different", "approval_token": token})
        assert result.status == "BLOCKED"

    def test_token_does_not_bypass_allowlist(self, host_handler):
        token = host_handler.issue_host_approval("bash pwn.sh")
        with patch("subprocess.run") as mock_run:
            result = host_handler.execute({"command": "bash pwn.sh", "approval_token": token})
        assert result.status == "BLOCKED"
        mock_run.assert_not_called()

    def test_policy_checked_before_approval(self, host_handler):
        result = host_handler.execute({"command": "bash pwn.sh"})
        assert result.status == "BLOCKED"
        assert "not in allowlist" in result.error.lower() or "blocked" in result.error.lower()


class TestApprovalGuard:
    """Token guard enforces binding, expiry and non-empty commands."""

    def test_empty_command_rejected(self):
        guard = HostExecutionApprovalGuard()
        with pytest.raises(ValueError):
            guard.issue("   ")

    def test_none_token_rejected(self):
        guard = HostExecutionApprovalGuard()
        assert guard.consume(None, "echo hi") is False
        assert guard.consume("not-a-token", "echo hi") is False

    def test_expired_token_rejected(self):
        guard = HostExecutionApprovalGuard(ttl_seconds=-1.0)
        token = guard.issue("echo hi")
        assert guard.consume(token, "echo hi") is False

    def test_command_whitespace_normalized(self):
        guard = HostExecutionApprovalGuard()
        token = guard.issue("  echo hi  ")
        assert guard.consume(token, "echo hi") is True

    def test_sandbox_mode_does_not_require_host_approval(self, tmp_path):
        with (
            patch.dict(os.environ, {"NEXUS_FF_SANDBOX_ENABLED": "true"}),
            patch("shutil.which", return_value="/usr/bin/docker"),
            patch("subprocess.run", return_value=MagicMock(returncode=0)),
        ):
            handler = BashHandler(tmp_path)
        assert handler.requires_host_approval() is False
