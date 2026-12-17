"""
Tests for NEXUS-REV-01 explicit command allowlist in ExecutionPolicy.

Verifies interpreter/utility bypasses are closed, per-binary option allowlists
are enforced (including tar execution options), and pipelines validate every
segment.
"""

import pytest

from core.security_pkg.security.execution_policy import CommandType, ExecutionPolicy


@pytest.fixture
def policy(tmp_path):
    return ExecutionPolicy(tmp_path)


class TestInterpreterBypassBlocked:
    """Executables that bypassed the old denylist must now be refused."""

    @pytest.mark.parametrize(
        "command",
        [
            "bash pwn.sh",
            "sh -c 'id'",
            "dash pwn.sh",
            "zsh pwn.sh",
            "python3 pwn.py",
            "python3 -c 'print(1)'",
            "python pwn.py",
            "env FOO=1 id",
            "xargs echo hi",
            "perl -e 'print 1'",
            "ruby -e 'puts 1'",
            "node pwn.js",
            "awk 'BEGIN{system(\"id\")}'",
            "sed -n '1p' file.txt",
        ],
    )
    def test_bypass_commands_blocked(self, policy, command):
        is_valid, error = policy.validate_command(command)
        assert not is_valid
        assert error is not None
        assert "blocked" in error.lower()

    def test_python_version_still_allowed(self, policy):
        assert policy.validate_command("python --version")[0]
        assert policy.validate_command("python3 -V")[0]

    def test_python_version_rejects_extra_positional(self, policy):
        is_valid, _ = policy.validate_command("python --version pwn.py")
        assert not is_valid


class TestTarExecutionOptionsBlocked:
    """Tar is allowlisted only with safe options; execution options are refused."""

    def test_tar_list_allowed(self, policy):
        assert policy.validate_command("tar -tf archive.tar")[0]
        assert policy.validate_command("tar -tzf archive.tar.gz")[0]

    def test_tar_extract_allowed(self, policy):
        assert policy.validate_command("tar -xf archive.tar")[0]

    def test_tar_create_allowed(self, policy):
        assert policy.validate_command("tar -czf out.tar.gz dir")[0]

    @pytest.mark.parametrize(
        "command",
        [
            "tar --checkpoint-action=exec=sh pwn.sh -cf out.tar dir",
            "tar --to-command=sh -xf archive.tar",
            "tar --use-compress-program=sh -cf out.tar dir",
            "tar -I sh -cf out.tar dir",
            "tar -F sh -cf out.tar dir",
            "tar --rmt-command=sh -xf archive.tar",
            "tar --rsh-command=sh -xf archive.tar",
            "tar --info-script=sh -xf archive.tar",
            "tar --new-volume-script=sh -xf archive.tar",
        ],
    )
    def test_tar_exec_options_blocked(self, policy, command):
        is_valid, error = policy.validate_command(command)
        assert not is_valid
        assert error is not None


class TestGitAllowlist:
    """Git subcommands and options are restricted to read-only allowlisted forms."""

    @pytest.mark.parametrize(
        "command",
        [
            "git status",
            "git status --short",
            "git diff --stat",
            "git diff HEAD~1",
            "git log --oneline -5",
            "git log -1",
            "git show HEAD",
        ],
    )
    def test_safe_git_allowed(self, policy, command):
        is_valid, error = policy.validate_command(command)
        assert is_valid, error

    @pytest.mark.parametrize(
        "command",
        [
            "git push origin main",
            "git commit -m test",
            "git add .",
            "git pull",
            "git branch -D main",
            "git branch",
            "git fetch origin",
            "git -c core.fsmonitor=evil status",
            "git status --output=/tmp/out",
            "git diff --ext-diff",
            "git log --upload-pack=evil",
            "git diff --exec=evil",
        ],
    )
    def test_git_writes_and_dangerous_options_blocked(self, policy, command):
        is_valid, error = policy.validate_command(command)
        assert not is_valid
        assert error is not None


class TestExecutablePathAndOptions:
    """Paths and arbitrary options must not bypass the allowlist."""

    @pytest.mark.parametrize(
        "command",
        [
            "/bin/ls",
            "./ls",
            "/usr/bin/python3 pwn.py",
        ],
    )
    def test_executable_paths_blocked(self, policy, command):
        is_valid, error = policy.validate_command(command)
        assert not is_valid
        assert "blocked" in error.lower()

    @pytest.mark.parametrize(
        "command",
        [
            "ls --format=evil",
            "find . -exec id",
            "find . -execdir id",
            "find . -delete",
            "find . -ok id",
            "rg --pre=evil pattern",
            "rg --hostname-bin=evil pattern",
            "sort -o /tmp/out file.txt",
            "head --unknown file.txt",
        ],
    )
    def test_arbitrary_options_blocked(self, policy, command):
        is_valid, error = policy.validate_command(command)
        assert not is_valid
        assert error is not None


class TestPipelineValidation:
    """Complex commands validate every pipeline segment."""

    def test_safe_pipeline_allowed(self, policy):
        analysis = policy.analyze_command("grep pattern file.txt | head -n 5")
        assert analysis.command_type == CommandType.COMPLEX
        assert analysis.requires_shell is True

    @pytest.mark.parametrize(
        "command",
        [
            "grep pattern file.txt | bash",
            "cat file.txt | rm -rf .",
            "echo hello | python3 -c 'print(1)'",
            "ls; rm -rf /",
            "ls && rm -rf /",
            "echo hi > /tmp/out",
            "echo hi >> /tmp/out",
            "cat file < other",
        ],
    )
    def test_unsafe_pipeline_or_operator_blocked(self, policy, command):
        is_valid, _ = policy.validate_command(command)
        assert not is_valid

    def test_quoted_metacharacters_stay_simple(self, policy):
        analysis = policy.analyze_command("find . -name '*.py' -type f")
        assert analysis.command_type == CommandType.SIMPLE
        assert analysis.requires_shell is False


class TestQuotedContent:
    """Quoted literal text remains allowed for safe commands."""

    def test_echo_quoted_pipe_not_operator(self, policy):
        analysis = policy.analyze_command("echo 'a | b'")
        assert analysis.command_type == CommandType.SIMPLE
        assert analysis.requires_shell is False
