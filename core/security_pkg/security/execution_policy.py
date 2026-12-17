"""
NEXUS V7.8 - Execution Policy (Phase 14a Security Hardening + Phase 12.5 Code Validation)

Centralized command validation and execution security policy.
Prevents command injection, path traversal, and dangerous operations.

NOTE: This is different from core/governance/sandbox_policy.py which handles
      tool-level permissions during FSM states (brainstorming vs execution).
      This module handles command-level security for bash execution.

V7.8 Phase 12.5: Added CodeValidator for dynamic tool generation security.
    - AST-based Python code validation
    - Blocks dangerous imports, functions, and attribute access
    - Used by DynamicToolManager to validate generated code

Usage:
    policy = ExecutionPolicy(workspace_path)

    # Validate command
    is_valid, error = policy.validate_command("ls -la")
    if not is_valid:
        raise SecurityError(error)

    # Check path access
    if not policy.is_path_allowed(Path("/etc/passwd")):
        raise SecurityError("Path not allowed")

    # V7.8: Validate Python code for dynamic tools
    validator = CodeValidator()
    is_safe, violations = validator.validate_code(python_code)
    if not is_safe:
        raise SecurityError(f"Unsafe code: {violations}")
"""

import ast
import re
import shlex
from dataclasses import dataclass, field
from enum import Enum
from pathlib import Path


class CommandType(Enum):
    """Classification of command types for security routing."""

    SIMPLE = "simple"  # Single command, no shell features (shell=False)
    COMPLEX = "complex"  # Requires shell features (pipe, redirect)
    BLOCKED = "blocked"  # Dangerous, always rejected


@dataclass
class CommandAnalysis:
    """Result of command analysis."""

    command_type: CommandType
    executable: str
    arguments: list[str]
    requires_shell: bool
    blocked_reason: str | None = None


SAFE_POSITIONAL_ARGUMENT_RE = re.compile(r"^[^\x00-\x1f\x7f]+$")


@dataclass(frozen=True)
class ExecutableRule:
    """
    Explicit allowlist rule for one executable.

    Every argument of an allowlisted command must either match an explicitly
    listed option, match one of the option patterns, or be a validated
    positional argument. Anything else is rejected.
    """

    allowed_options: frozenset[str] = frozenset()
    option_patterns: tuple[re.Pattern[str], ...] = ()
    short_cluster_chars: frozenset[str] = frozenset()
    blocked_options: tuple[re.Pattern[str], ...] = ()
    max_positional: int | None = None
    positional_pattern: re.Pattern[str] = SAFE_POSITIONAL_ARGUMENT_RE
    subcommands: dict[str, "ExecutableRule"] | None = None

    def validate(self, args: list[str], executable: str) -> tuple[bool, str | None]:
        """Validate command arguments against this rule."""
        if self.subcommands is not None:
            if not args:
                return False, f"Missing subcommand for {executable}"
            subcommand = args[0]
            if subcommand.startswith("-"):
                return False, f"Global option not allowed for {executable}: {subcommand}"
            rule = self.subcommands.get(subcommand)
            if rule is None:
                return False, f"Blocked subcommand for {executable}: {subcommand}"
            return rule._validate_tokens(args[1:], f"{executable} {subcommand}")
        return self._validate_tokens(args, executable)

    def _validate_tokens(self, args: list[str], label: str) -> tuple[bool, str | None]:
        positional_count = 0
        options_ended = False

        for token in args:
            if not options_ended and token == "--":
                options_ended = True
                continue

            if not options_ended and token.startswith("-") and token != "-":
                for pattern in self.blocked_options:
                    if pattern.search(token):
                        return False, f"Blocked option for {label}: {token}"
                if token in self.allowed_options:
                    continue
                if any(pattern.fullmatch(token) for pattern in self.option_patterns):
                    continue
                if not token.startswith("--"):
                    cluster = token[1:]
                    if cluster and all(char in self.short_cluster_chars for char in cluster):
                        continue
                return False, f"Option not allowed for {label}: {token}"

            if not self.positional_pattern.fullmatch(token):
                return False, f"Argument not allowed for {label}: {token!r}"
            positional_count += 1
            if self.max_positional is not None and positional_count > self.max_positional:
                return False, f"Too many arguments for {label}"

        return True, None


def _rx(*patterns: str) -> tuple[re.Pattern[str], ...]:
    return tuple(re.compile(pattern) for pattern in patterns)


GIT_BLOCKED_OPTION_PATTERNS = _rx(
    r"^--output(=|$)",
    r"^--ext-diff$",
    r"^--upload-pack(=|$)",
    r"^--exec(=|$)",
    r"^-c",
    r"^--config-env(=|$)",
    r"^--git-dir(=|$)",
    r"^--work-tree(=|$)",
    r"^--exec-path(=|$)",
)

GIT_SAFE_SUBCOMMANDS: dict[str, ExecutableRule] = {
    "status": ExecutableRule(
        allowed_options=frozenset(
            {
                "-s",
                "-b",
                "-z",
                "--short",
                "--branch",
                "--porcelain",
                "--porcelain=v1",
                "--porcelain=v2",
                "--long",
                "--ignored",
                "--ignored=matching",
                "--ignored=traditional",
                "--ignored=no",
                "--untracked-files=all",
                "--untracked-files=normal",
                "--untracked-files=no",
                "--no-renames",
                "--renames",
                "--ahead-behind",
                "--no-ahead-behind",
                "--null",
                "--show-stash",
            }
        ),
        option_patterns=_rx(r"^-u(all|normal|no)$", r"^--column(=.*)?$"),
        short_cluster_chars=frozenset("sbz"),
        blocked_options=GIT_BLOCKED_OPTION_PATTERNS,
    ),
    "diff": ExecutableRule(
        allowed_options=frozenset(
            {
                "--stat",
                "--numstat",
                "--shortstat",
                "--dirstat",
                "--name-only",
                "--name-status",
                "--summary",
                "--patch",
                "-p",
                "-u",
                "--cached",
                "--staged",
                "--no-color",
                "--color",
                "--check",
                "--quiet",
                "-q",
                "--exit-code",
                "--word-diff",
                "--no-ext-diff",
                "--ignore-space-change",
                "-b",
                "--ignore-all-space",
                "-w",
                "--ignore-blank-lines",
                "--no-renames",
                "--find-renames",
                "-M",
                "--raw",
                "--full-index",
                "--abbrev",
                "--unified",
                "-U",
                "--diff-filter",
            }
        ),
        option_patterns=_rx(
            r"^--color=(never|auto|always)$",
            r"^--unified=\d+$",
            r"^-U\d+$",
            r"^--stat(=.+)?$",
            r"^--diff-filter=[ACDMRTUXB*]+$",
            r"^--abbrev(=?\d*)$",
            r"^--word-diff=(color|plain|porcelain|none)$",
        ),
        short_cluster_chars=frozenset("puwbqM"),
        blocked_options=GIT_BLOCKED_OPTION_PATTERNS,
    ),
    "log": ExecutableRule(
        allowed_options=frozenset(
            {
                "--oneline",
                "--stat",
                "--numstat",
                "--shortstat",
                "--name-only",
                "--name-status",
                "--patch",
                "-p",
                "--no-color",
                "--color",
                "--decorate",
                "--graph",
                "--all",
                "--reverse",
                "--first-parent",
                "--follow",
                "--no-merges",
                "--merges",
                "--max-count",
                "-n",
                "--since",
                "--until",
                "--after",
                "--before",
                "--author",
                "--grep",
                "--abbrev-commit",
                "--no-abbrev-commit",
                "--full-history",
                "--simplify-merges",
                "--ancestry-path",
                "--cherry-pick",
                "--no-patch",
                "-s",
            }
        ),
        option_patterns=_rx(
            r"^-\d+$",
            r"^-n\d+$",
            r"^--max-count=\d+$",
            r"^--since=.+$",
            r"^--until=.+$",
            r"^--after=.+$",
            r"^--before=.+$",
            r"^--author=.+$",
            r"^--grep=.+$",
            r"^--color=(never|auto|always)$",
            r"^--decorate=(short|full|auto|no)$",
            r"^--pretty=(oneline|short|medium|full|fuller|raw)$",
        ),
        short_cluster_chars=frozenset("psn"),
        blocked_options=GIT_BLOCKED_OPTION_PATTERNS,
    ),
    "show": ExecutableRule(
        allowed_options=frozenset(
            {
                "--stat",
                "--numstat",
                "--shortstat",
                "--name-only",
                "--name-status",
                "--summary",
                "--patch",
                "-p",
                "--no-color",
                "--color",
                "--oneline",
                "--abbrev-commit",
                "--no-abbrev-commit",
                "--no-patch",
                "-s",
                "--pretty",
            }
        ),
        option_patterns=_rx(
            r"^--color=(never|auto|always)$",
            r"^--pretty=(oneline|short|medium|full|fuller|raw)$",
        ),
        short_cluster_chars=frozenset("ps"),
        blocked_options=GIT_BLOCKED_OPTION_PATTERNS,
    ),
}


def validate_git_subcommand_args(operation: str, args: list[str]) -> tuple[bool, str | None]:
    """Validate git arguments against the shared read-only allowlist."""
    rule = GIT_SAFE_SUBCOMMANDS.get(operation)
    if rule is None:
        return False, f"Blocked subcommand for git: {operation}"
    return rule.validate(args, f"git {operation}")


_TAR_BLOCKED_OPTIONS = _rx(
    r"^-I",
    r"^-F",
    r"^--checkpoint-action(=|$)",
    r"^--to-command(=|$)",
    r"^--use-compress-program(=|$)",
    r"^--rmt-command(=|$)",
    r"^--rsh-command(=|$)",
    r"^--info-script(=|$)",
    r"^--new-volume-script(=|$)",
    r"^--checkpoint(=|$)",
    r"^--volno-file(=|$)",
)


# Explicit command allowlist (binary + subcommands + options). Anything not
# listed here is rejected, regardless of the legacy denylist below.
EXECUTABLE_ALLOWLIST: dict[str, ExecutableRule] = {
    "ls": ExecutableRule(
        allowed_options=frozenset(
            {
                "--all",
                "--almost-all",
                "--long",
                "--human-readable",
                "--reverse",
                "--recursive",
                "--directory",
                "--color=never",
                "--full-time",
            }
        ),
        option_patterns=_rx(r"^--color=(never|auto)$"),
        short_cluster_chars=frozenset("alhrtS1dFAR"),
    ),
    "pwd": ExecutableRule(
        allowed_options=frozenset({"-L", "-P", "--logical", "--physical"}),
        max_positional=0,
    ),
    "echo": ExecutableRule(
        allowed_options=frozenset({"-n", "-e", "-E"}),
        short_cluster_chars=frozenset("neE"),
    ),
    "cat": ExecutableRule(
        allowed_options=frozenset(
            {
                "-n",
                "-b",
                "-s",
                "-v",
                "-e",
                "-t",
                "-A",
                "--number",
                "--number-nonblank",
                "--squeeze-blank",
                "--show-all",
                "--show-ends",
                "--show-tabs",
                "--show-nonprinting",
            }
        ),
        short_cluster_chars=frozenset("nbsvetAuE"),
    ),
    "head": ExecutableRule(
        allowed_options=frozenset(
            {
                "-n",
                "-c",
                "-q",
                "-v",
                "--lines",
                "--bytes",
                "--quiet",
                "--silent",
                "--verbose",
            }
        ),
        option_patterns=_rx(r"^-n\d+$", r"^-c\d+$", r"^--lines=\d+$", r"^--bytes=\d+$"),
    ),
    "tail": ExecutableRule(
        allowed_options=frozenset(
            {
                "-n",
                "-c",
                "-q",
                "-v",
                "--lines",
                "--bytes",
                "--quiet",
                "--silent",
                "--verbose",
            }
        ),
        option_patterns=_rx(r"^-n\d+$", r"^-c\d+$", r"^--lines=\d+$", r"^--bytes=\d+$"),
    ),
    "wc": ExecutableRule(
        allowed_options=frozenset(
            {
                "-l",
                "-w",
                "-c",
                "-m",
                "-L",
                "--lines",
                "--words",
                "--bytes",
                "--chars",
                "--max-line-length",
            }
        ),
        short_cluster_chars=frozenset("lwcmL"),
    ),
    "sort": ExecutableRule(
        allowed_options=frozenset(
            {
                "-n",
                "-r",
                "-u",
                "-f",
                "-b",
                "-i",
                "-k",
                "-t",
                "--numeric-sort",
                "--reverse",
                "--unique",
                "--ignore-case",
                "--key",
                "--field-separator",
            }
        ),
        option_patterns=_rx(r"^-k\d+(,\d+)?$", r"^--key=.+$", r"^-t.$", r"^--field-separator=.+$"),
        blocked_options=_rx(r"^-o", r"^--output(=|$)"),
        short_cluster_chars=frozenset("nrufbi"),
    ),
    "uniq": ExecutableRule(
        allowed_options=frozenset({"-c", "-d", "-u", "-i", "--count", "--repeated", "--unique", "--ignore-case"}),
        short_cluster_chars=frozenset("cdui"),
    ),
    "grep": ExecutableRule(
        allowed_options=frozenset(
            {
                "-i",
                "-v",
                "-w",
                "-x",
                "-n",
                "-r",
                "-R",
                "-l",
                "-L",
                "-c",
                "-E",
                "-F",
                "-G",
                "-H",
                "-h",
                "-s",
                "-q",
                "-e",
                "-f",
                "-A",
                "-B",
                "-C",
                "-m",
                "--ignore-case",
                "--invert-match",
                "--word-regexp",
                "--line-regexp",
                "--line-number",
                "--recursive",
                "--files-with-matches",
                "--files-without-match",
                "--count",
                "--extended-regexp",
                "--fixed-strings",
                "--basic-regexp",
                "--with-filename",
                "--no-filename",
                "--no-messages",
                "--quiet",
                "--regexp",
                "--file",
                "--after-context",
                "--before-context",
                "--context",
                "--max-count",
                "--color",
                "--include",
                "--exclude",
                "--exclude-dir",
            }
        ),
        option_patterns=_rx(
            r"^-[ABCm]\d+$",
            r"^--(after-context|before-context|context|max-count)=\d+$",
            r"^--(include|exclude|exclude-dir)=.+$",
            r"^--color=(never|auto)$",
        ),
    ),
    "rg": ExecutableRule(
        allowed_options=frozenset(
            {
                "-n",
                "-i",
                "-v",
                "-w",
                "-x",
                "-l",
                "-c",
                "-F",
                "-S",
                "-s",
                "-H",
                "-h",
                "-q",
                "-t",
                "-g",
                "-A",
                "-B",
                "-C",
                "-m",
                "--line-number",
                "--ignore-case",
                "--invert-match",
                "--word-regexp",
                "--fixed-strings",
                "--smart-case",
                "--files-with-matches",
                "--count",
                "--files",
                "--hidden",
                "--no-ignore",
                "--color",
                "--type",
                "--glob",
                "--max-count",
                "--after-context",
                "--before-context",
                "--context",
            }
        ),
        option_patterns=_rx(
            r"^-[ABCm]\d+$",
            r"^--(after-context|before-context|context|max-count)=\d+$",
            r"^--(type|glob)=.+$",
            r"^--color=(never|auto)$",
        ),
        blocked_options=_rx(r"^--pre(=|$)", r"^--pre-glob(=|$)", r"^--hostname-bin(=|$)"),
    ),
    "find": ExecutableRule(
        allowed_options=frozenset(
            {
                "-name",
                "-iname",
                "-type",
                "-maxdepth",
                "-mindepth",
                "-path",
                "-ipath",
                "-not",
                "-a",
                "-and",
                "-o",
                "-or",
                "-print",
                "-print0",
                "-empty",
                "-mtime",
                "-size",
                "-newer",
                "-perm",
                "-L",
                "-P",
                "-H",
                "-depth",
                "-true",
                "-false",
                "-regextype",
                "-regex",
                "-iregex",
            }
        ),
        blocked_options=_rx(
            r"^-(exec|execdir|ok|okdir|delete|fprint|fprint0|fprintf|fls|printf)$",
            r"^-fprint",
        ),
    ),
    "git": ExecutableRule(
        subcommands=GIT_SAFE_SUBCOMMANDS,
        blocked_options=GIT_BLOCKED_OPTION_PATTERNS,
    ),
    "tar": ExecutableRule(
        allowed_options=frozenset(
            {
                "-c",
                "-x",
                "-t",
                "-f",
                "-v",
                "-z",
                "-j",
                "-J",
                "-C",
                "--create",
                "--extract",
                "--get",
                "--list",
                "--file",
                "--verbose",
                "--gzip",
                "--bzip2",
                "--xz",
                "--directory",
            }
        ),
        option_patterns=_rx(r"^--(file|directory)=.+$"),
        short_cluster_chars=frozenset("ctxfvzjJC"),
        blocked_options=_TAR_BLOCKED_OPTIONS,
    ),
    "python": ExecutableRule(
        allowed_options=frozenset({"--version", "-V"}),
        max_positional=0,
    ),
    "python3": ExecutableRule(
        allowed_options=frozenset({"--version", "-V"}),
        max_positional=0,
    ),
}


class ExecutionPolicy:
    """
    Security policy for command execution and path access.

    Defense layers:
    1. Dangerous executable blocking (rm, sudo, nc, etc.)
    2. Shell metacharacter detection (|, &, ;, etc.)
    3. Path traversal prevention
    4. Workspace containment

    Thread-safe: All methods are stateless validations.
    """

    # Legacy denylist kept as defense-in-depth documentation. The effective
    # gate is EXECUTABLE_ALLOWLIST below: any binary not explicitly allowlisted
    # is rejected, including interpreters that used to slip past the denylist.
    BLOCKED_EXECUTABLES: set[str] = {
        # Network tools (potential exfiltration)
        "nc",
        "netcat",
        "ncat",
        "socat",
        "telnet",
        "ftp",
        "sftp",
        "scp",
        "curl",
        "wget",  # Block raw downloads in sandbox
        # Privilege escalation
        "sudo",
        "su",
        "doas",
        "runas",
        "pkexec",
        "gksudo",
        "kdesudo",
        # Destructive commands
        "dd",
        "mkfs",
        "fdisk",
        "parted",
        "shred",
        "wipe",
        # Code execution (potential payload download)
        "perl",
        "ruby",
        "php",
        "node",
        "powershell",
        "pwsh",
        "cmd.exe",
        "bash",
        "sh",
        "dash",
        "zsh",
        "ksh",
        "env",
        "xargs",
        "awk",
        "sed",
        "lua",
        # System manipulation
        "systemctl",
        "service",
        "init",
        "reboot",
        "shutdown",
        "halt",
        "crontab",
        "at",
        # Compiler/build (prevent malicious builds)
        "make",
        "gcc",
        "g++",
        "clang",
        "cargo",
        "go build",
        "npm run",
    }

    # Dangerous patterns in commands - ALWAYS blocked
    BLOCKED_PATTERNS: list[tuple[str, str]] = [
        # Recursive delete
        (r"\brm\s+(-[rf]+\s+)*(/|~|\$HOME)", "rm on root or home"),
        (r"\brm\s+-rf?\s+\*", "rm with wildcard"),
        (r"del\s+/[sq]\s+", "Windows recursive delete"),
        # Fork bombs
        (r":\(\)\{\s*:\|:&\s*\};:", "Fork bomb pattern"),
        (r"while\s+true.*do", "Infinite loop"),
        # Password/secret access
        (r"/etc/passwd", "Password file access"),
        (r"/etc/shadow", "Shadow file access"),
        (r"\.ssh/", "SSH directory access"),
        (r"\.aws/", "AWS credentials access"),
        (r"\.gnupg/", "GPG keys access"),
        # Path traversal - deep parent access
        (r"\.\.(/|\\)\.\.(/|\\)\.\.", "Deep path traversal"),
        # Parent directory write operations
        (r">\s*\.\.(/|\\)", "Write redirect to parent"),
        (r">>\s*\.\.(/|\\)", "Append redirect to parent"),
        # Git operations via bash (use git tool instead)
        (r"\bgit\s+(push|commit|add|reset|rebase|merge)\b", "Git write operation via bash"),
        # Environment manipulation
        (r"export\s+\w+=", "Environment variable export"),
        (r"\$\(.*\)", "Command substitution"),
        (r"`.*`", "Backtick command substitution"),
        # Network operations
        (
            r"\b\d{4,5}\b.*\b(0\.0\.0\.0|127\.0\.0\.1|localhost)\b|\b(0\.0\.0\.0|127\.0\.0\.1|localhost)\b.*\d{4,5}",
            "Local network binding",
        ),
        (r">/dev/tcp/", "Bash network redirect"),
        # History/log tampering
        (r"history\s+-[cd]", "History manipulation"),
        (r">\s*/var/log/", "Log file tampering"),
        (r"unset\s+HIST", "History variable unset"),
    ]

    # Shell metacharacters that require shell=True
    SHELL_METACHARACTERS: set[str] = {
        "|",  # Pipe
        "&",  # Background / AND
        ";",  # Command separator
        ">",  # Output redirect
        "<",  # Input redirect
        ">>",  # Append redirect
        "2>",  # Stderr redirect
        "&&",  # Conditional AND
        "||",  # Conditional OR
        "$(",
        ")",  # Command substitution
        "`",  # Backtick substitution
        "*",  # Glob wildcard
        "?",  # Glob single char
        "[",  # Glob charset
        "~",  # Home directory
        "$",  # Variable expansion
    }

    # Explicit allowlist: binary -> allowed subcommands/options.
    ALLOWED_EXECUTABLES: dict[str, ExecutableRule] = EXECUTABLE_ALLOWLIST

    # Backwards-compatible alias for callers that referenced the old attribute.
    ALLOWED_COMPLEX_EXECUTABLES: set[str] = set(EXECUTABLE_ALLOWLIST)

    def __init__(self, workspace_path: Path):
        """
        Initialize ExecutionPolicy.

        Args:
            workspace_path: Root workspace directory for containment
        """
        self.workspace_path = workspace_path.resolve()
        # Pre-compile blocked patterns for performance
        self._compiled_patterns = [
            (re.compile(pattern, re.IGNORECASE), desc) for pattern, desc in self.BLOCKED_PATTERNS
        ]

    def validate_command(self, command: str) -> tuple[bool, str | None]:
        """
        Validate a shell command for security.

        Args:
            command: Shell command string

        Returns:
            Tuple of (is_valid, error_message)
            If valid, error_message is None
        """
        if not command or not command.strip():
            return False, "Empty command"

        command = command.strip()

        # Check blocked patterns first (fastest rejection)
        for pattern, description in self._compiled_patterns:
            if pattern.search(command):
                return False, f"[SECURITY] Blocked pattern: {description}"

        # Analyze command structure
        analysis = self.analyze_command(command)

        if analysis.command_type == CommandType.BLOCKED:
            return False, f"[SECURITY] Blocked: {analysis.blocked_reason}"

        return True, None

    def _blocked(
        self,
        executable: str,
        arguments: list[str],
        reason: str,
        requires_shell: bool = False,
    ) -> CommandAnalysis:
        return CommandAnalysis(
            command_type=CommandType.BLOCKED,
            executable=executable,
            arguments=arguments,
            requires_shell=requires_shell,
            blocked_reason=reason,
        )

    def _tokenize(self, command: str) -> list[tuple[str, bool]] | None:
        """
        Tokenize a command and tag unquoted shell operators.

        Returns None when the command cannot be parsed.
        """
        lexer = shlex.shlex(command, posix=True, punctuation_chars="|&;<>()")
        lexer.whitespace_split = True
        lexer.commenters = ""
        tokens: list[tuple[str, bool]] = []
        try:
            for token in lexer:
                is_operator = bool(token) and all(char in "|&;<>()" for char in token)
                tokens.append((token, is_operator))
        except ValueError:
            return None
        return tokens

    def _validate_segment(self, tokens: list[str]) -> tuple[str, list[str], str | None]:
        """Validate one command segment against the allowlist."""
        executable = tokens[0]
        lowered = executable.lower()

        if "/" in executable or "\\" in executable:
            return executable, tokens[1:], f"Blocked executable path: {executable}"

        executable_name = Path(lowered).name
        if executable_name in self.BLOCKED_EXECUTABLES:
            return executable, tokens[1:], f"Blocked executable: {executable_name}"

        rule = self.ALLOWED_EXECUTABLES.get(executable_name)
        if rule is None:
            return executable, tokens[1:], f"Blocked executable (not in allowlist): {executable_name}"

        is_valid, error = rule.validate(tokens[1:], executable_name)
        if not is_valid:
            return executable, tokens[1:], error

        return executable, tokens[1:], None

    def analyze_command(self, command: str) -> CommandAnalysis:
        """
        Analyze command to determine execution strategy.

        Only commands explicitly present in EXECUTABLE_ALLOWLIST are accepted.
        Pipelines (`|`) are accepted when every segment passes the allowlist;
        any other shell operator is rejected.

        Args:
            command: Shell command string

        Returns:
            CommandAnalysis with type and parsed components
        """
        command = command.strip()

        tokens = self._tokenize(command)
        if tokens is None:
            return self._blocked("", [], "Malformed command (unparseable)", requires_shell=True)
        if not tokens:
            return self._blocked("", [], "Empty command")

        segments: list[list[str]] = [[]]
        has_pipeline = False
        for token, is_operator in tokens:
            if is_operator:
                if token != "|":
                    return self._blocked(
                        "",
                        [],
                        f"Shell operator not allowed: {token}",
                        requires_shell=True,
                    )
                if not segments[-1]:
                    return self._blocked("", [], "Empty command segment", requires_shell=True)
                segments.append([])
                has_pipeline = True
            else:
                segments[-1].append(token)

        if not segments[-1]:
            return self._blocked("", [], "Empty command segment", requires_shell=True)

        first_executable = ""
        first_arguments: list[str] = []
        for index, segment in enumerate(segments):
            if not segment:
                return self._blocked("", [], "Empty command segment", requires_shell=has_pipeline)
            executable, arguments, error = self._validate_segment(segment)
            if index == 0:
                first_executable = executable
                first_arguments = arguments
            if error:
                return self._blocked(executable, arguments, error, requires_shell=has_pipeline)

        if has_pipeline:
            return CommandAnalysis(
                command_type=CommandType.COMPLEX,
                executable=first_executable,
                arguments=first_arguments,
                requires_shell=True,
            )

        return CommandAnalysis(
            command_type=CommandType.SIMPLE,
            executable=first_executable,
            arguments=first_arguments,
            requires_shell=False,
        )

    def is_path_allowed(self, path: Path, operation: str = "read") -> bool:
        """
        Check if a path is allowed for the given operation.

        Args:
            path: Path to check
            operation: "read" or "write"

        Returns:
            True if path is allowed
        """
        try:
            resolved = path.resolve()
        except (OSError, ValueError):
            return False

        # Check if path is within workspace FIRST (workspace is always allowed)
        try:
            resolved.relative_to(self.workspace_path)
            is_in_workspace = True
        except ValueError:
            is_in_workspace = False

        # Normalize path for cross-platform comparison
        path_str = str(resolved).replace("\\", "/").lower()
        original_str = str(path).replace("\\", "/").lower()

        # Block .env files (even in workspace for safety)
        if path_str.endswith(".env") or "/.env" in path_str:
            return False

        # If in workspace, allow (except .env checked above)
        if is_in_workspace:
            return True

        # Block sensitive directories (cross-platform) - outside workspace
        dir_sensitive = [
            "/.ssh/",
            "/.aws/",
            "/.gnupg/",
        ]

        for sens in dir_sensitive:
            if sens in path_str or sens in original_str:
                return False

        # Block sensitive system paths (Unix) - outside workspace
        unix_sensitive = [
            "/etc/passwd",
            "/etc/shadow",
            "/etc/sudoers",
        ]

        for sens in unix_sensitive:
            if sens in path_str or sens in original_str:
                return False

        # For writes, must be within workspace (already checked above)
        # For reads outside workspace, allow (for evolution mode)
        return operation != "write"

    def sanitize_arguments(self, args: list[str]) -> list[str]:
        """
        Sanitize command arguments to prevent injection.

        Args:
            args: List of command arguments

        Returns:
            Sanitized argument list
        """
        sanitized = []
        for arg in args:
            # Remove null bytes
            arg = arg.replace("\x00", "")
            # Remove command substitution
            arg = re.sub(r"\$\([^)]*\)", "", arg)
            arg = re.sub(r"`[^`]*`", "", arg)
            sanitized.append(arg)
        return sanitized

    def get_safe_execution_args(self, command: str) -> tuple[list[str], bool] | None:
        """
        Get safe execution arguments for a command.

        Args:
            command: Shell command string

        Returns:
            Tuple of (args_list, use_shell) or None if blocked
        """
        is_valid, error = self.validate_command(command)
        if not is_valid:
            return None

        analysis = self.analyze_command(command)

        if analysis.command_type == CommandType.BLOCKED:
            return None

        if analysis.command_type == CommandType.SIMPLE:
            # Safe to use shell=False
            args = [analysis.executable] + self.sanitize_arguments(analysis.arguments)
            return (args, False)

        # Complex command - needs shell=True but was validated
        return ([command], True)


# =============================================================================
# V7.8 Phase 12.5: CodeValidator for Dynamic Tool Generation
# =============================================================================


@dataclass
class CodeValidationResult:
    """Result of code validation."""

    is_safe: bool
    violations: list[str] = field(default_factory=list)

    def __bool__(self) -> bool:
        return self.is_safe


class CodeValidator(ast.NodeVisitor):
    """
    AST-based Python code validator for dynamic tool generation.

    V7.8 Phase 12.5: Ensures generated tool code is safe to execute.

    Defense layers:
    1. Block dangerous module imports (os, subprocess, socket, etc.)
    2. Block dangerous function calls (eval, exec, compile, etc.)
    3. Block dangerous attribute access (__class__, __globals__, etc.)
    4. Block dangerous syntax patterns (lambda with banned ops, etc.)

    Thread-safe: All methods are stateless validations.

    Usage:
        validator = CodeValidator()
        result = validator.validate_code(python_code)
        if not result.is_safe:
            print(f"Blocked: {result.violations}")
    """

    # ==========================================================================
    # BLOCKED IMPORTS - Modules that provide dangerous capabilities
    # ==========================================================================
    BLOCKED_IMPORTS: set[str] = {
        # System access
        "os",
        "sys",
        "subprocess",
        "shutil",
        "pathlib",
        "platform",
        "sysconfig",
        # Network access
        "socket",
        "socketserver",
        "http",
        "http.client",
        "http.server",
        "urllib",
        "urllib.request",
        "urllib.parse",
        "ftplib",
        "smtplib",
        "poplib",
        "imaplib",
        "telnetlib",
        "ssl",
        "asyncio",
        # Code execution / dynamic imports
        "importlib",
        "runpy",
        "code",
        "codeop",
        "compileall",
        "py_compile",
        # Serialization (RCE vectors)
        "pickle",
        "cPickle",
        "marshal",
        "shelve",
        "dill",
        # Native code / FFI
        "ctypes",
        "cffi",
        "_ctypes",
        "ffi",
        # Multiprocessing (sandbox escape)
        "multiprocessing",
        "threading",
        "concurrent",
        "_thread",
        "thread",
        # Dangerous builtins access
        "builtins",
        "__builtins__",
        # File operations (use provided wrappers)
        "io",
        "tempfile",
        "glob",
        "fnmatch",
        # Introspection
        "inspect",
        "dis",
        "gc",
        "traceback",
        # Signals (process manipulation)
        "signal",
        "atexit",
        # Resource manipulation
        "resource",
        "pwd",
        "grp",
        "crypt",
        # Windows-specific dangerous modules
        "winreg",
        "msvcrt",
        "_winapi",
    }

    # ==========================================================================
    # BLOCKED FUNCTIONS - Dangerous built-in functions
    # ==========================================================================
    BLOCKED_FUNCTIONS: set[str] = {
        # Code execution
        "eval",
        "exec",
        "compile",
        "__import__",
        # File operations (must use provided safe wrappers)
        "open",
        "file",
        # User input (interactive)
        "input",
        "raw_input",
        # Namespace manipulation
        "globals",
        "locals",
        "vars",
        "dir",  # Can reveal internal structure
        # Attribute manipulation
        "getattr",
        "setattr",
        "delattr",
        "hasattr",
        # Type manipulation
        "type",
        "isinstance",
        "issubclass",
        "super",  # Can be used for attribute access
        # Object introspection
        "id",
        "hash",
        "repr",  # Can leak memory addresses
        "callable",
        "staticmethod",
        "classmethod",
        # Memory manipulation
        "memoryview",
        "bytearray",
        # System exit
        "exit",
        "quit",
        "breakpoint",
        # Help (can reveal internals)
        "help",
        "credits",
        "license",
        "copyright",
    }

    # ==========================================================================
    # BLOCKED ATTRIBUTES - Dangerous dunder/special attributes
    # ==========================================================================
    BLOCKED_ATTRIBUTES: set[str] = {
        # Class/type introspection
        "__class__",
        "__bases__",
        "__mro__",
        "__subclasses__",
        "__subclasshook__",
        # Object lifecycle
        "__init__",
        "__new__",
        "__del__",
        "__init_subclass__",
        # Code objects
        "__code__",
        "__globals__",
        "__builtins__",
        "__closure__",
        "__annotations__",
        # Import machinery
        "__import__",
        "__loader__",
        "__spec__",
        "__package__",
        "__path__",
        # Callable manipulation
        "__call__",
        "__func__",
        "__self__",
        # Descriptor protocol (can bypass restrictions)
        "__get__",
        "__set__",
        "__delete__",
        "__set_name__",
        # Attribute access hooks
        "__getattr__",
        "__setattr__",
        "__delattr__",
        "__getattribute__",
        # Container dunders that could be abused
        "__dict__",
        "__slots__",
        # Metaclass manipulation
        "__metaclass__",
        "__prepare__",
        # Module attributes
        "__file__",
        "__cached__",
        "__doc__",
        # Reduce/pickle (serialization)
        "__reduce__",
        "__reduce_ex__",
        "__getstate__",
        "__setstate__",
    }

    # ==========================================================================
    # ALLOWED SAFE BUILTINS - Whitelisted functions for tools
    # ==========================================================================
    ALLOWED_BUILTINS: set[str] = {
        # Math
        "abs",
        "round",
        "min",
        "max",
        "sum",
        "pow",
        "divmod",
        # Type conversion
        "int",
        "float",
        "str",
        "bool",
        "bytes",
        "list",
        "tuple",
        "dict",
        "set",
        "frozenset",
        # String operations
        "ord",
        "chr",
        "ascii",
        "bin",
        "hex",
        "oct",
        "format",
        # Iteration
        "range",
        "enumerate",
        "zip",
        "map",
        "filter",
        "reversed",
        "sorted",
        "iter",
        "next",
        # Length/membership
        "len",
        "any",
        "all",
        "slice",
        # Printing (output only)
        "print",
    }

    def __init__(self):
        """Initialize CodeValidator."""
        self._violations: list[str] = []

    def validate_code(self, code: str) -> CodeValidationResult:
        """
        Validate Python code for safety.

        Args:
            code: Python source code string

        Returns:
            CodeValidationResult with is_safe and violations list
        """
        self._violations = []

        # Step 1: Try to parse the code
        try:
            tree = ast.parse(code)
        except SyntaxError as e:
            return CodeValidationResult(is_safe=False, violations=[f"Syntax error: {e.msg} (line {e.lineno})"])

        # Step 2: Walk the AST and check for violations
        self.visit(tree)

        return CodeValidationResult(is_safe=len(self._violations) == 0, violations=self._violations.copy())

    def _add_violation(self, node: ast.AST, message: str) -> None:
        """Add a violation with line number."""
        line = getattr(node, "lineno", "?")
        self._violations.append(f"Line {line}: {message}")

    # ==========================================================================
    # AST Visitor Methods
    # ==========================================================================

    def visit_Import(self, node: ast.Import) -> None:
        """Check for blocked imports: import os, import subprocess"""
        for alias in node.names:
            module_name = alias.name.split(".")[0]  # Get root module
            if module_name in self.BLOCKED_IMPORTS:
                self._add_violation(node, f"Blocked import: {alias.name}")
        self.generic_visit(node)

    def visit_ImportFrom(self, node: ast.ImportFrom) -> None:
        """Check for blocked from-imports: from os import system"""
        if node.module:
            module_name = node.module.split(".")[0]
            if module_name in self.BLOCKED_IMPORTS:
                self._add_violation(node, f"Blocked import from: {node.module}")
        self.generic_visit(node)

    def visit_Call(self, node: ast.Call) -> None:
        """Check for blocked function calls."""
        func_name = None

        # Direct call: eval(...)
        if isinstance(node.func, ast.Name):
            func_name = node.func.id

        # Method call: obj.method(...) - check method name
        elif isinstance(node.func, ast.Attribute):
            func_name = node.func.attr

        if func_name and func_name in self.BLOCKED_FUNCTIONS:
            self._add_violation(node, f"Blocked function call: {func_name}()")

        # Check for __import__ specifically
        if func_name == "__import__":
            self._add_violation(node, "Blocked: __import__() - use allowed modules only")

        self.generic_visit(node)

    def visit_Attribute(self, node: ast.Attribute) -> None:
        """Check for blocked attribute access."""
        if node.attr in self.BLOCKED_ATTRIBUTES:
            self._add_violation(node, f"Blocked attribute access: .{node.attr}")
        self.generic_visit(node)

    def visit_Name(self, node: ast.Name) -> None:
        """Check for direct access to blocked names."""
        # Block direct access to __builtins__ etc.
        if node.id.startswith("__") and node.id.endswith("__") and node.id in self.BLOCKED_ATTRIBUTES:
            self._add_violation(node, f"Blocked name access: {node.id}")
        self.generic_visit(node)

    def visit_Global(self, node: ast.Global) -> None:
        """Block global statement - namespace manipulation."""
        self._add_violation(node, f"Blocked: global statement ({', '.join(node.names)})")
        self.generic_visit(node)

    def visit_Nonlocal(self, node: ast.Nonlocal) -> None:
        """Block nonlocal statement - namespace manipulation."""
        self._add_violation(node, f"Blocked: nonlocal statement ({', '.join(node.names)})")
        self.generic_visit(node)

    def visit_ClassDef(self, node: ast.ClassDef) -> None:
        """Check class definitions for dangerous patterns."""
        # Check for metaclass usage
        for keyword in node.keywords:
            if keyword.arg == "metaclass":
                self._add_violation(node, f"Blocked: metaclass in class {node.name}")

        # Check for dangerous method definitions
        for item in node.body:
            if isinstance(item, ast.FunctionDef) and item.name in {
                "__del__",
                "__getattr__",
                "__setattr__",
                "__getattribute__",
                "__reduce__",
                "__reduce_ex__",
            }:
                self._add_violation(item, f"Blocked: dangerous method {item.name}() in class {node.name}")

        self.generic_visit(node)

    def visit_FunctionDef(self, node: ast.FunctionDef) -> None:
        """Check function definitions."""
        # Block decorator usage (could bypass restrictions)
        if node.decorator_list:
            for decorator in node.decorator_list:
                if isinstance(decorator, ast.Name) and decorator.id in {"staticmethod", "classmethod", "property"}:
                    continue  # These are safe
                self._add_violation(decorator, f"Blocked: decorator on function {node.name}")
        self.generic_visit(node)

    def visit_AsyncFunctionDef(self, node: ast.AsyncFunctionDef) -> None:
        """Block async functions (require asyncio which is blocked)."""
        self._add_violation(node, f"Blocked: async function {node.name}")
        self.generic_visit(node)

    def visit_Await(self, node: ast.Await) -> None:
        """Block await expressions."""
        self._add_violation(node, "Blocked: await expression")
        self.generic_visit(node)

    def visit_With(self, node: ast.With) -> None:
        """Check with statements for dangerous patterns."""
        # Block file operations via with
        for item in node.items:
            if (
                isinstance(item.context_expr, ast.Call)
                and isinstance(item.context_expr.func, ast.Name)
                and item.context_expr.func.id == "open"
            ):
                self._add_violation(node, "Blocked: with open() - use provided file wrappers")
        self.generic_visit(node)

    def visit_Try(self, node: ast.Try) -> None:
        """Allow try/except but check for bare except."""
        for handler in node.handlers:
            if handler.type is None:
                # Bare except: can catch SystemExit etc.
                self._add_violation(handler, "Blocked: bare except clause (specify exception type)")
        self.generic_visit(node)

    def visit_Raise(self, node: ast.Raise) -> None:
        """Allow raise but check for SystemExit."""
        if (
            node.exc
            and isinstance(node.exc, ast.Call)
            and isinstance(node.exc.func, ast.Name)
            and node.exc.func.id in {"SystemExit", "KeyboardInterrupt"}
        ):
            self._add_violation(node, f"Blocked: raise {node.exc.func.id}")
        self.generic_visit(node)


# =============================================================================
# Singletons for easy access
# =============================================================================

_policy: ExecutionPolicy | None = None
_code_validator: CodeValidator | None = None


def get_execution_policy(workspace_path: Path | None = None) -> ExecutionPolicy:
    """Get or create the global ExecutionPolicy instance."""
    global _policy
    if _policy is None:
        if workspace_path is None:
            raise ValueError("workspace_path required for first initialization")
        _policy = ExecutionPolicy(workspace_path)
    return _policy


def get_code_validator() -> CodeValidator:
    """Get or create the global CodeValidator instance."""
    global _code_validator
    if _code_validator is None:
        _code_validator = CodeValidator()
    return _code_validator
