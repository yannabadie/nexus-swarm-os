"""
Bash Handler - Shell command execution with security hardening.

NEXUS V9.5 Refactoring - Sprint 2

Extracted from tool_manager.py for Single Responsibility.

Security Layers:
1. ExecutionPolicy validation (patterns, executables)
2. Command analysis (SIMPLE vs COMPLEX)
3. Prefer shell=False for simple commands
4. Strict validation for complex commands
"""

from __future__ import annotations

import hmac
import logging
import secrets
import subprocess
import threading
import time
from pathlib import Path
from typing import Any

from core.constants import TIMEOUTS
from core.security_pkg.security.execution_policy import CommandType, ExecutionPolicy

from .base import BaseHandler, ToolResult

logger = logging.getLogger(__name__)


class HostExecutionApprovalGuard:
    """
    Server-side per-call approval tokens for validated host execution.

    Tokens are bound to one exact command, expire quickly and are consumed
    exactly once. The MCP server only mints a token after an explicit
    confirmation (for example via MCP elicitation); direct callers must call
    :meth:`BashHandler.issue_host_approval` for each approved command.
    """

    def __init__(self, ttl_seconds: float = 120.0, max_pending: int = 128):
        self._ttl_seconds = ttl_seconds
        self._max_pending = max_pending
        self._tokens: dict[str, tuple[str, float]] = {}
        self._lock = threading.Lock()

    def _purge_expired_locked(self, now: float) -> None:
        expired = [token for token, (_, expires_at) in self._tokens.items() if expires_at <= now]
        for token in expired:
            self._tokens.pop(token, None)

    def issue(self, command: str) -> str:
        """Mint a single-use approval token bound to ``command``."""
        normalized = command.strip()
        if not normalized:
            raise ValueError("Cannot approve an empty command")
        token = secrets.token_urlsafe(32)
        now = time.monotonic()
        with self._lock:
            self._purge_expired_locked(now)
            if len(self._tokens) >= self._max_pending:
                oldest = min(self._tokens, key=lambda key: self._tokens[key][1])
                self._tokens.pop(oldest, None)
            self._tokens[token] = (normalized, now + self._ttl_seconds)
        return token

    def consume(self, token: str | None, command: str) -> bool:
        """Consume an approval token, validating expiry and command binding."""
        if not token or not isinstance(token, str):
            return False
        normalized = command.strip()
        now = time.monotonic()
        with self._lock:
            self._purge_expired_locked(now)
            entry = self._tokens.pop(token, None)
        if entry is None:
            return False
        approved_command, expires_at = entry
        if expires_at <= now:
            return False
        return hmac.compare_digest(approved_command, normalized)


class BashHandler(BaseHandler):
    """
    Handler for executing shell commands.

    Security: ExecutionPolicy validation required.
    """

    def __init__(
        self,
        workspace_path: Path,
        validation_service: Any | None = None,
        execution_policy: ExecutionPolicy | None = None,
        timeout: float = None,
        approval_guard: HostExecutionApprovalGuard | None = None,
    ):
        """
        Initialize bash handler.

        Args:
            workspace_path: Workspace root
            validation_service: Optional ValidationService
            execution_policy: Optional ExecutionPolicy (created if None)
            timeout: Command timeout in seconds
            approval_guard: Optional per-call host execution approval guard
        """
        super().__init__(workspace_path, validation_service)
        self.execution_policy = execution_policy or ExecutionPolicy(workspace_path)
        self.timeout = timeout or TIMEOUTS.BASH_COMMAND
        self.approval_guard = approval_guard or HostExecutionApprovalGuard()

        # V12.4 PHASE 3: Sandbox delegation with production enforcement
        self._sandbox = None
        self._sandbox_required = False
        self._host_execution_allowed = False
        self._effective_mode = "validated_host"
        try:
            import os

            sandbox_enabled = os.getenv("NEXUS_FF_SANDBOX_ENABLED", "true").lower() in ("true", "1")
            self._sandbox_required = os.getenv("NEXUS_FF_SANDBOX_REQUIRED", "false").lower() in ("true", "1")
            self._host_execution_allowed = os.getenv("NEXUS_FF_HOST_EXECUTION_ALLOWED", "false").lower() in (
                "true",
                "1",
            )

            if sandbox_enabled or self._sandbox_required:
                from .sandbox_handler import SandboxHandler

                self._sandbox = SandboxHandler(workspace_path)
                if self._sandbox.is_available():
                    self._effective_mode = "sandboxed"
                    logger.info("BashHandler: sandbox mode ENABLED (Docker)")
                else:
                    if self._sandbox_required:
                        # CRITICAL: Production mode requires sandbox
                        raise RuntimeError(
                            "Sandbox is REQUIRED (NEXUS_FF_SANDBOX_REQUIRED=true) but Docker is not available. "
                            "Cannot execute commands without sandbox in production mode."
                        )
                    elif self._host_execution_allowed:
                        logger.warning(
                            "BashHandler: sandbox requested but Docker not available, falling back to validated host execution"
                        )
                        self._sandbox = None
                        self._effective_mode = "validated_host"
                    else:
                        logger.warning(
                            "BashHandler: sandbox requested but Docker not available, host execution blocked"
                        )
                        self._sandbox = None
        except Exception as e:
            if self._sandbox_required:
                raise  # Re-raise if sandbox is required
            logger.debug(f"Sandbox initialization failed (optional): {e}")

    def effective_mode(self) -> str:
        """Return the active execution mode exposed to callers and MCP docs."""
        return self._effective_mode

    def requires_host_approval(self) -> bool:
        """True when the next call would run on the host and needs approval."""
        return self._sandbox is None

    def issue_host_approval(self, command: str) -> str:
        """Mint a per-call approval token for a validated host command."""
        return self.approval_guard.issue(command)

    @property
    def tool_name(self) -> str:
        return "bash"

    def execute(self, args: dict[str, Any]) -> ToolResult:
        """
        Execute shell command.

        Args:
            args: {"command": str}

        Returns:
            ToolResult with command output or error
        """
        command = args.get("command", "")

        if not command or not command.strip():
            return self._error("Empty command")

        # V12.4 PHASE 3: Enforce sandbox in production mode
        if self._sandbox_required and self._sandbox is None:
            return ToolResult(
                tool_name=self.tool_name,
                status="ERROR",
                content="",
                error="Sandbox execution required but sandbox not available. "
                "Set NEXUS_FF_SANDBOX_REQUIRED=false to allow host execution (development only).",
            )

        # V12.4: Delegate to sandbox if enabled
        if self._sandbox is not None:
            logger.debug(f"Sandbox executing: {command[:80]}...")
            return self._sandbox.execute(args)

        if not self._host_execution_allowed:
            return ToolResult(
                tool_name=self.tool_name,
                status="BLOCKED",
                output="",
                error=(
                    "Validated host execution is disabled. Enable NEXUS_FF_HOST_EXECUTION_ALLOWED=true "
                    "for local development or provide a Docker sandbox."
                ),
            )

        # SECURITY LAYER 1: ExecutionPolicy validation
        is_valid, error = self.execution_policy.validate_command(command)
        if not is_valid:
            return ToolResult(
                tool_name=self.tool_name, status="BLOCKED", output="", error=f"{error}. Command: {command[:80]}..."
            )

        # SECURITY LAYER 2: Analyze command for safe execution
        analysis = self.execution_policy.analyze_command(command)

        if analysis.command_type == CommandType.BLOCKED:
            return ToolResult(
                tool_name=self.tool_name,
                status="BLOCKED",
                output="",
                error=f"[SECURITY] {analysis.blocked_reason}. Command: {command[:80]}...",
            )

        # SECURITY LAYER 3: Explicit per-call approval (bound, single-use token).
        # An environment flag alone is never sufficient to run on the host.
        approval_token = args.get("approval_token")
        if not self.approval_guard.consume(approval_token, command):
            return ToolResult(
                tool_name=self.tool_name,
                status="BLOCKED",
                output="",
                error=(
                    "Validated host execution requires explicit per-call approval "
                    "(MCP elicitation or a server-issued approval token)."
                ),
            )

        try:
            if analysis.command_type == CommandType.SIMPLE:
                # SAFE: Use shell=False with parsed arguments
                result = self._execute_simple(analysis.executable, analysis.arguments)
            else:
                # COMPLEX: Requires shell=True but was validated
                result = self._execute_complex(command)

            if result.returncode == 0:
                return ToolResult(tool_name=self.tool_name, status="SUCCESS", output=result.stdout, error=result.stderr)
            else:
                return ToolResult(tool_name=self.tool_name, status="FAILURE", output=result.stdout, error=result.stderr)

        except FileNotFoundError:
            return self._error(f"Command not found: {analysis.executable}")
        except subprocess.TimeoutExpired:
            return self._error(f"Command timed out ({self.timeout}s)")
        except Exception as e:
            return self._error(str(e))

    def _execute_simple(self, executable: str, arguments: list[str]) -> subprocess.CompletedProcess:
        """
        Execute simple command with shell=False.

        Args:
            executable: Command to run
            arguments: Command arguments

        Returns:
            CompletedProcess result
        """
        exec_args = [executable] + arguments
        return subprocess.run(
            exec_args,
            shell=False,
            cwd=str(self.workspace_path),
            capture_output=True,
            text=True,
            timeout=self.timeout,
            encoding="utf-8",
            errors="replace",
        )

    def _execute_complex(self, command: str) -> subprocess.CompletedProcess:
        """
        Execute complex command with shell=True.

        Args:
            command: Full command string

        Returns:
            CompletedProcess result
        """
        return subprocess.run(
            command,
            shell=True,  # nosec B602  # intentional: bash_handler executes user shell commands by design
            cwd=str(self.workspace_path),
            capture_output=True,
            text=True,
            timeout=self.timeout,
            encoding="utf-8",
            errors="replace",
        )


# Factory function
def create_bash_handler(
    workspace_path: Path,
    validation_service: Any | None = None,
    execution_policy: ExecutionPolicy | None = None,
) -> BashHandler:
    """
    Create bash handler.

    Args:
        workspace_path: Workspace root
        validation_service: Optional ValidationService
        execution_policy: Optional ExecutionPolicy

    Returns:
        Configured BashHandler
    """
    return BashHandler(
        workspace_path,
        validation_service,
        execution_policy,
    )
