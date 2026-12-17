"""
Tests for NEXUS-REV-02 hardened GitHandler.
"""

import subprocess
from unittest.mock import patch

import pytest

from core.execution_pkg.execution.handlers.git_handler import GitHandler


@pytest.fixture
def handler(tmp_path):
    return GitHandler(tmp_path)


class TestGitHandlerAllowlist:
    """Only read-only operations and allowlisted options are permitted."""

    def test_safe_ops_exclude_pull_and_branch(self):
        assert {"status", "diff", "log", "show"} == GitHandler.SAFE_OPS
        assert "pull" in GitHandler.BLOCKED_OPS
        assert "branch" in GitHandler.BLOCKED_OPS

    @pytest.mark.parametrize("operation", ["pull", "branch", "push", "commit", "add", "reset", "fetch", "checkout"])
    def test_blocked_operations_rejected(self, handler, operation):
        result = handler.execute({"operation": operation})
        assert result.status == "BLOCKED"
        assert "READ-ONLY" in result.error

    @pytest.mark.parametrize(
        "operation,args",
        [
            ("status", "--output=/tmp/out"),
            ("diff", "--output /tmp/out"),
            ("diff", "--ext-diff"),
            ("diff", "-c core.fsmonitor=evil"),
            ("log", "--upload-pack=evil"),
            ("log", "--exec=evil"),
            ("show", "--git-dir=/tmp/evil"),
            ("status", "--unknown-option"),
            ("diff", "HEAD~1 --ext-diff"),
            ("status", "'unclosed"),
        ],
    )
    def test_dangerous_or_arbitrary_arguments_blocked(self, handler, operation, args):
        with patch("subprocess.run") as mock_run:
            result = handler.execute({"operation": operation, "args": args})
        assert result.status == "BLOCKED"
        mock_run.assert_not_called()

    def test_invalid_operation_returns_error(self, handler):
        result = handler.execute({"operation": "invalid_op"})
        assert result.status == "ERROR"
        assert "Invalid git operation" in result.error


class TestGitHandlerExecution:
    """Git runs with defensive config flags and GIT_OPTIONAL_LOCKS=0."""

    def test_status_uses_defensive_flags_and_env(self, handler, tmp_path):
        completed = subprocess.CompletedProcess([], 0, "On branch main\n", "")
        with patch("subprocess.run", return_value=completed) as mock_run:
            result = handler.execute({"operation": "status", "args": "--short"})

        assert result.status == "SUCCESS"
        assert result.output == "On branch main\n"
        call_args, call_kwargs = mock_run.call_args
        command = call_args[0]
        assert command[:9] == [
            "git",
            "-c",
            "core.hooksPath=/dev/null",
            "-c",
            "core.fsmonitor=false",
            "-c",
            "core.sshCommand=false",
            "-c",
            "protocol.ext.allow=never",
        ]
        assert command[9:] == ["status", "--short"]
        assert call_kwargs["env"]["GIT_OPTIONAL_LOCKS"] == "0"
        assert call_kwargs["cwd"] == str(tmp_path)
        assert call_kwargs.get("shell") is not True

    @pytest.mark.parametrize(
        "operation,args,expected_args",
        [
            ("diff", "HEAD~1", ["diff", "HEAD~1"]),
            ("log", "--oneline -5", ["log", "--oneline", "-5"]),
            ("log", "-1", ["log", "-1"]),
            ("show", "HEAD", ["show", "HEAD"]),
            ("status", "", ["status"]),
        ],
    )
    def test_allowlisted_operations_succeed(self, handler, operation, args, expected_args):
        completed = subprocess.CompletedProcess([], 0, "ok\n", "")
        with patch("subprocess.run", return_value=completed) as mock_run:
            result = handler.execute({"operation": operation, "args": args})
        assert result.status == "SUCCESS"
        command = mock_run.call_args[0][0]
        assert command[-len(expected_args) :] == expected_args

    def test_failure_propagates_stderr(self, handler):
        completed = subprocess.CompletedProcess([], 128, "", "fatal: not a git repository\n")
        with patch("subprocess.run", return_value=completed):
            result = handler.execute({"operation": "status"})
        assert result.status == "FAILURE"
        assert "fatal" in result.error

    def test_timeout_handled(self, handler):
        with patch("subprocess.run", side_effect=subprocess.TimeoutExpired(["git"], 60)):
            result = handler.execute({"operation": "status"})
        assert result.status == "ERROR"
        assert "timed out" in result.error
