"""Deny-first permission layer for dangerous mode with forbidden-operation rules.

The evaluation order mirrors the cross-project consensus documented in
``.research/dangerous-mode-and-deny.md``: the critical command floor and
explicit deny rules are authoritative and always win, even when dangerous
mode would auto-approve the request. Dangerous mode then auto-approves every
effect tier, matching ``--dangerously-skip-permissions`` style bypass modes in
other agents, except for tools that write outside the workspace (see
``DANGEROUS_STILL_ASK_TOOLS``).
"""

from __future__ import annotations

import re
import shlex
import unicodedata
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from enum import StrEnum
from typing import Self

from looplane.approvals import (
    ApprovalDecision,
    ApprovalPolicy,
    ApprovalRequest,
    ToolEffect,
)

_TIER_RANK: dict[ToolEffect, int] = {
    ToolEffect.READ: 0,
    ToolEffect.MODIFY: 1,
    ToolEffect.MODIFY_EXECUTE: 2,
    ToolEffect.EXECUTE: 2,
}


class ApprovalMode(StrEnum):
    """How far auto-approval reaches before the wrapped policy is consulted."""

    DEFAULT = "default"
    DANGEROUS = "dangerous"


class DangerousModeError(ValueError):
    """Raised when entering dangerous mode is refused or needs confirmation."""


# Dangerous mode auto-approves up to this tier (everything, once the deny floor passed).
DANGEROUS_AUTO_ALLOW_MAX_RANK = _TIER_RANK[ToolEffect.EXECUTE]
# Remote writes leave the disposable workspace, so they keep a human prompt.
DANGEROUS_STILL_ASK_TOOLS = frozenset({"publish_changes"})

# Writes to these locations can run code later (git hooks, shell startup files,
# MCP/agent configs) or grant the agent new permissions (``.looplane`` policy),
# so they still ask even when dangerous mode or an allow rule would auto-approve.
# Mirrors claude-code ``filesystem.ts#DANGEROUS_FILES``/``#DANGEROUS_DIRECTORIES``
# plus codex ``PROTECTED_METADATA_PATH_NAMES``.
PROTECTED_PATH_NAMES = (
    ".git",
    ".looplane",
    ".claude",
    ".codex",
    ".agents",
    ".vscode",
    ".idea",
    ".ssh",
    ".aws",
    ".mcp.json",
    ".claude.json",
    ".gitconfig",
    ".gitmodules",
    ".bashrc",
    ".bash_profile",
    ".zshrc",
    ".zprofile",
    ".zshenv",
    ".profile",
    ".envrc",
    ".ripgreprc",
)
_PROTECTED_PATH_PATTERN = re.compile(
    r"(?:^|[\s/'\"=:;&|<>(])("
    + "|".join(re.escape(name) for name in PROTECTED_PATH_NAMES)
    + r")(?=$|[\s/'\";&|<>)])",
    re.IGNORECASE,
)
_PATCH_PATH_PATTERN = re.compile(
    r"^(?:diff --git a/(\S+) b/(\S+)|(?:\+\+\+|---) (?:[ab]/)?(\S+))", re.M
)


def protected_path_in(text: str) -> str | None:
    """Return the first protected path component mentioned in ``text``."""

    match = _PROTECTED_PATH_PATTERN.search(text)
    return match.group(1) if match else None


_COMPOUND_SPLIT = re.compile(r"(?:\|\||&&|[;|])")
_COMPOUND_OPERATORS = frozenset({"&&", "||", ";", "|"})
SUSPICIOUS_COMMAND_TIMEOUT_DENY_SECONDS = 120.0


class CommandPolicyAction(StrEnum):
    """Pure command-policy outcome before the approval UI is consulted."""

    ALLOW = "allow"
    ASK = "ask"
    DENY = "deny"


@dataclass(frozen=True)
class CommandPolicyResult:
    """Auditable command classification result."""

    action: CommandPolicyAction
    reason: str
    subject: str = ""


def command_segments(command: str) -> tuple[str, ...]:
    """Split a shell command line into individual pipeline/compound segments.

    This is a lexical best-effort splitter. ``shlex`` handles quoted shell
    text; malformed shell input falls back to the conservative legacy regex
    splitter so critical deny checks still inspect each visible segment.
    """

    return tuple(segment for segment, _operator in _split_command_line(command))


def _split_command_line(command: str) -> tuple[tuple[str, str | None], ...]:
    try:
        lexer = shlex.shlex(command, posix=True, punctuation_chars=";&|")
        lexer.whitespace_split = True
        lexer.commenters = ""
        tokens = tuple(lexer)
    except ValueError:
        return tuple(
            (segment.strip(), None) for segment in _COMPOUND_SPLIT.split(command) if segment.strip()
        )

    segments: list[tuple[str, str | None]] = []
    current: list[str] = []
    pending_operator: str | None = None
    for token in tokens:
        if token in _COMPOUND_OPERATORS:
            if current:
                segments.append((" ".join(current), pending_operator))
                current = []
            pending_operator = token
            continue
        current.append(token)
    if current:
        segments.append((" ".join(current), pending_operator))
    return tuple(segments)


CRITICAL_COMMAND_PATTERNS: tuple[re.Pattern[str], ...] = tuple(
    re.compile(pattern, re.IGNORECASE)
    for pattern in (
        r"--no-preserve-root",
        r"\bsudo\s+(?:\S+\s+)*rm\b",
        r"\brm\s+(?:-{1,2}[a-z][a-z-]*\s+)*-\w*r\w*\s+(?:/|~|\$HOME)(?:\s|$)",
        r"\brm\s+[^;&|]{0,40}--recursive\s+(?:/|~|\$HOME)(?:\s|$)",
        r":\(\)\s*\{\s*:\s*\|\s*:\s*&",
        r"\bmkfs(?:\.[a-z0-9]+)?\b",
        r"\bdd\b[^;&|]*\bof=/dev/",
        r"\bshred\b",
        r"\bcryptsetup\b",
        r">\s*/etc/(?:passwd|shadow|sudoers)\b",
        r"\btee\s+[^;&|]*/etc/(?:passwd|shadow|sudoers)\b",
        r"\b(?:curl|wget)\b[^;&|]*\|\s*(?:sudo\s+)?(?:ba|z|da|k)?sh\b",
        r"\bbash\s+<\(",
        r"\beval\s+[^(]*\(\s*(?:curl|wget)",
        r"^\s*(?:sudo\s+)?(?:shutdown|reboot|poweroff|halt)(?:\s|$)",
        r"\bnc\b[^;&|]*\s-e\b",
        r"\bchmod\b[^;&|]*\s-[a-z]*r[a-z]*\s+[0-7]{3}\s+/(?:\s|$)",
    )
)


def find_critical_command_violation(segments: Sequence[str]) -> str | None:
    """Return the first critical pattern hit across compound-command segments.

    Cross-segment forms such as ``curl … | sh`` lose their pipe operator when
    split, so the re-joined whole command is checked alongside each segment.
    """

    candidates = (*segments, "| ".join(segments))
    for candidate in candidates:
        for pattern in CRITICAL_COMMAND_PATTERNS:
            if pattern.search(candidate):
                return f"{pattern.pattern} in {candidate!r}"
    return None


SUSPICIOUS_COMMAND_PATTERNS: tuple[tuple[str, re.Pattern[str]], ...] = tuple(
    (reason, re.compile(pattern, re.IGNORECASE))
    for reason, pattern in (
        ("privilege escalation", r"^\s*(?:sudo|su)(?:\s|$)"),
        ("git remote write", r"^\s*git\s+(?:push|reset\s+--hard|clean\s+-[^\s]*f)"),
        ("network download", r"^\s*(?:curl|wget)\b"),
        ("shell interpreter", r"^\s*(?:sh|bash|zsh|fish|python|python3|ruby|perl)\s+-c\b"),
        ("package installation", r"^\s*(?:npm|pnpm|yarn|pip|pipx|brew)\s+.*\binstall\b"),
        ("permission ownership change", r"^\s*(?:chmod|chown|chgrp)\b"),
        ("archive extraction", r"^\s*(?:tar|unzip|7z)\b"),
        ("home or absolute path removal", r"^\s*rm\b.*(?:\s/|\s~|\s\$HOME)"),
        ("shell redirection", r"(?:^|\s)(?:>|>>|<)\s*\S+"),
    )
)


_READ_ONLY_PROGRAMS = frozenset(
    {
        "basename",
        "cat",
        "cd",
        "cmp",
        "cut",
        "df",
        "diff",
        "dirname",
        "du",
        "echo",
        "egrep",
        "false",
        "fgrep",
        "file",
        "grep",
        "head",
        "jq",
        "ls",
        "nl",
        "pwd",
        "readlink",
        "realpath",
        "stat",
        "tail",
        "tr",
        "true",
        "uname",
        "wc",
        "which",
        "whoami",
    }
)
_READ_ONLY_GIT_SUBCOMMANDS = frozenset(
    {
        "blame",
        "cat-file",
        "describe",
        "diff",
        "grep",
        "log",
        "ls-files",
        "ls-tree",
        "rev-parse",
        "shortlog",
        "show",
        "status",
    }
)
_READ_ONLY_GIT_BRANCH_FLAGS = frozenset(
    {"-a", "-r", "-v", "-vv", "-l", "--all", "--remotes", "--list", "--verbose", "--show-current"}
)
# Long options that write files or run helpers. GNU tools and git accept any
# unambiguous prefix (``--outp`` == ``--output``), so these match by prefix.
_GIT_UNSAFE_LONG_FLAGS = (
    "--output",
    "--ext-diff",
    "--textconv",
    "--filters",
    "--open-files-in-pager",
    "--show-signature",
    "--paginate",
    "--exec",
    "--exec-path",
    "--config-env",
    "--upload-pack",
)
_RG_UNSAFE_LONG_FLAGS = ("--pre", "--hostname-bin", "--search-zip")
_SORT_UNSAFE_LONG_FLAGS = ("--output", "--compress-program")
_TREE_UNSAFE_LONG_FLAGS = ("--output",)
_DATE_UNSAFE_LONG_FLAGS = ("--set",)
_FILE_UNSAFE_LONG_FLAGS = ("--compile",)
_FIND_WRITE_FLAGS = frozenset(
    {"-exec", "-execdir", "-ok", "-okdir", "-delete", "-fls", "-fprint", "-fprint0", "-fprintf"}
)
# Programs whose flags can run code or write files: an unquoted glob could
# expand into such a flag through a crafted file name.
_GLOB_SENSITIVE_PROGRAMS = frozenset({"date", "file", "find", "git", "rg", "sort", "tree"})
_DEV_NULL_REDIRECT = re.compile(r"^[12]?>{1,2}/dev/null$")
_REDIRECT_OPERATOR = re.compile(r"^[12]?>{1,2}$")


def _short_flag_cluster_has(token: str, letter: str) -> bool:
    return token.startswith("-") and not token.startswith("--") and letter in token[1:]


def _long_flag_hits(token: str, unsafe: Sequence[str]) -> bool:
    """Whether ``token`` is, or abbreviates, one of the ``unsafe`` long options."""

    name = token.split("=", 1)[0]
    if not name.startswith("--") or name == "--":
        return False
    return any(flag.startswith(name) or name.startswith(flag) for flag in unsafe)


def _unsafe_shell_syntax(command: str) -> bool:
    """Quote-aware scan for syntax that changes the words after tokenizing.

    Rejects command/process substitution, any parameter expansion (``$VAR``,
    ``${..}``, ``$'..'``, ``$".."``) outside single quotes, unquoted brace
    expansion, control characters, and non-ASCII whitespace/format
    characters. Unquoted globs are reported separately via the return of
    :func:`_has_unquoted_glob` because they only matter for some programs.
    """

    state = ""
    index = 0
    while index < len(command):
        char = command[index]
        if (ord(char) < 32 and char != "\t") or ord(char) == 127:
            return True
        if ord(char) > 127 and (char.isspace() or unicodedata.category(char) in {"Cf", "Zs"}):
            return True
        if state == "'":
            if char == "'":
                state = ""
        elif char == "\\":
            index += 2
            continue
        elif char in "$`":
            return True
        elif state == '"':
            if char == '"':
                state = ""
        elif char in "'\"":
            state = char
        elif char in "{}" or command.startswith(("<(", ">(", "=("), index):
            return True
        index += 1
    return False


def _has_unquoted_glob(command: str) -> bool:
    state = ""
    index = 0
    while index < len(command):
        char = command[index]
        if state:
            if char == state:
                state = ""
            elif char == "\\" and state == '"':
                index += 1
        elif char == "\\":
            index += 1
        elif char in "'\"":
            state = char
        elif char in "*?[":
            return True
        index += 1
    return False


def _strip_null_redirects(tokens: Sequence[str]) -> list[str] | None:
    """Drop ``2>/dev/null`` / ``2>&1`` style redirects; None for any other redirect."""

    kept: list[str] = []
    index = 0
    while index < len(tokens):
        token = tokens[index]
        if _DEV_NULL_REDIRECT.match(token):
            index += 1
            continue
        if _REDIRECT_OPERATOR.match(token):
            following = list(tokens[index + 1 : index + 3])
            if following[:1] == ["/dev/null"]:
                index += 2
                continue
            if following in (["&", "1"], ["&", "2"]):
                index += 3
                continue
            return None
        if ">" in token or "<" in token or token == "&":
            return None
        kept.append(token)
        index += 1
    return kept


def _read_only_segment(tokens: Sequence[str]) -> bool:
    if not tokens or "=" in tokens[0]:
        return False
    program, args = tokens[0], list(tokens[1:])
    if program == "file":
        return not any(
            _short_flag_cluster_has(arg, "C") or _long_flag_hits(arg, _FILE_UNSAFE_LONG_FLAGS)
            for arg in args
        )
    if program in _READ_ONLY_PROGRAMS:
        return True
    if program == "find":
        return not any(arg in _FIND_WRITE_FLAGS for arg in args)
    if program == "rg":
        return not any(
            _short_flag_cluster_has(arg, "z") or _long_flag_hits(arg, _RG_UNSAFE_LONG_FLAGS)
            for arg in args
        )
    if program == "sort":
        return not any(
            _short_flag_cluster_has(arg, "o") or _long_flag_hits(arg, _SORT_UNSAFE_LONG_FLAGS)
            for arg in args
        )
    if program == "tree":
        # ``-R`` with ``-H`` writes 00Tree.html files into every directory.
        return not any(
            _short_flag_cluster_has(arg, "o")
            or _short_flag_cluster_has(arg, "R")
            or _long_flag_hits(arg, _TREE_UNSAFE_LONG_FLAGS)
            for arg in args
        )
    if program == "date":
        return not any(
            _short_flag_cluster_has(arg, "s") or _long_flag_hits(arg, _DATE_UNSAFE_LONG_FLAGS)
            for arg in args
        )
    if program == "git":
        if args[:1] == ["--no-pager"]:
            args = args[1:]
        if not args or any(
            _long_flag_hits(arg, _GIT_UNSAFE_LONG_FLAGS)
            or arg.startswith("-O")
            # ``%G?`` style pretty formats invoke gpg.
            or "%G" in arg
            for arg in args
        ):
            return False
        subcommand, rest = args[0], args[1:]
        if subcommand in _READ_ONLY_GIT_SUBCOMMANDS:
            return True
        if subcommand == "branch":
            return all(arg in _READ_ONLY_GIT_BRANCH_FLAGS for arg in rest)
        if subcommand == "remote":
            return all(arg in {"-v", "--verbose", "show", "get-url"} for arg in rest[:1])
        if subcommand in {"tag", "stash"}:
            return rest[:1] in ([], ["-l"], ["--list"], ["list"])
    return False


def is_read_only_command(command: str) -> bool:
    """Whether every segment of a shell command line only reads state.

    Conservative allowlist in the spirit of Codex's known-safe commands: a
    compound of read-only segments (``ls; cat x | head``) is as safe as each
    segment alone, so it should not be flagged merely for its operators.
    Anything unparseable or outside the allowlist is treated as not read-only.
    """

    if not command.strip() or _unsafe_shell_syntax(command):
        return False
    try:
        lexer = shlex.shlex(command, posix=True, punctuation_chars=";&|")
        lexer.whitespace_split = True
        # shlex would drop ``foo#; rm x`` as a comment while sh runs ``rm x``.
        lexer.commenters = ""
        tokens = list(lexer)
    except ValueError:
        return False
    segments: list[list[str]] = [[]]
    for token in tokens:
        if token in _COMPOUND_OPERATORS:
            segments.append([])
        elif token != "&" and set(token) <= {";", "&", "|"}:
            return False
        else:
            segments[-1].append(token)
    globbed = _has_unquoted_glob(command)
    for segment in segments:
        cleaned = _strip_null_redirects(segment)
        if cleaned is None or not _read_only_segment(cleaned):
            return False
        if globbed and cleaned[0] in _GLOB_SENSITIVE_PROGRAMS:
            return False
    return True


def classify_command_policy(
    command: str,
    *,
    timeout_seconds: float | None = None,
) -> CommandPolicyResult:
    """Classify one shell-shaped command as allow / ask / deny.

    The critical deny floor is intentionally checked before softer suspicious
    shapes. Suspicious commands require approval; when they also carry a large
    timeout budget, they are denied because a human prompt cannot bound the
    execution risk well enough.
    """

    command = command.strip()
    if not command:
        return CommandPolicyResult(CommandPolicyAction.DENY, "blank command")

    split = _split_command_line(command)
    segments = tuple(segment for segment, _operator in split)
    violation = find_critical_command_violation(segments)
    if violation is not None:
        return CommandPolicyResult(
            CommandPolicyAction.DENY,
            f"critical command floor: {violation}",
            command,
        )

    if is_read_only_command(command):
        return CommandPolicyResult(CommandPolicyAction.ALLOW, "read-only command", command)

    suspicious_reasons: list[str] = []
    if len(segments) > 1:
        suspicious_reasons.append("compound shell command")
    for segment, operator in split:
        if operator is not None:
            suspicious_reasons.append(f"shell operator {operator}")
        for reason, pattern in SUSPICIOUS_COMMAND_PATTERNS:
            if pattern.search(segment):
                suspicious_reasons.append(reason)

    if suspicious_reasons:
        unique_reasons = tuple(dict.fromkeys(suspicious_reasons))
        reason = "suspicious command shape: " + ", ".join(unique_reasons)
        if (
            timeout_seconds is not None
            and timeout_seconds > SUSPICIOUS_COMMAND_TIMEOUT_DENY_SECONDS
        ):
            return CommandPolicyResult(
                CommandPolicyAction.DENY,
                (
                    f"timeout-deny: {reason}; timeout_seconds={timeout_seconds:g} "
                    f"exceeds {SUSPICIOUS_COMMAND_TIMEOUT_DENY_SECONDS:g}"
                ),
                command,
            )
        return CommandPolicyResult(CommandPolicyAction.ASK, reason, command)

    return CommandPolicyResult(CommandPolicyAction.ALLOW, "no suspicious command shape", command)


class DenyRule:
    """One forbidden-operation rule parsed from ``Tool(content)`` syntax.

    Content forms follow the de-facto standard popularised by Claude Code:
    ``tool`` (whole tool), ``tool(prefix:*``, ``tool(with*wildcards)``, and
    ``tool(exact text)``. Only ``*`` is special; parens may be escaped with
    a backslash.
    """

    __slots__ = ("kind", "raw_spec", "tool_name", "value")
    invalid_label = "deny"

    def __init__(
        self,
        tool_name: str,
        kind: str,
        value: str | re.Pattern[str],
        *,
        raw_spec: str | None = None,
    ) -> None:
        self.tool_name = tool_name
        self.kind = kind
        self.value = value
        self.raw_spec = raw_spec or tool_name

    @classmethod
    def parse(cls, spec: str) -> Self:
        if not spec or spec != spec.strip() or "\x00" in spec:
            raise ValueError(f"invalid {cls.invalid_label} rule: {spec!r}")
        match = re.fullmatch(r"([A-Za-z][A-Za-z0-9_-]*)(?:\((.*)\))?", spec, re.DOTALL)
        if match is None:
            raise ValueError(f"invalid {cls.invalid_label} rule: {spec!r}")
        tool_name = match.group(1)
        raw = match.group(2)
        if raw is None:
            return cls(tool_name, "tool", "", raw_spec=spec)
        literal = _unescape(raw)
        if raw.endswith(":*") and not raw.endswith("\\:*"):
            return cls(tool_name, "prefix", literal[:-2], raw_spec=spec)
        if _has_unescaped_wildcard(raw):
            return cls(tool_name, "wildcard", _compile_wildcard(literal), raw_spec=spec)
        return cls(tool_name, "exact", literal, raw_spec=spec)

    def matches(self, tool_name: str, subjects: Sequence[str]) -> bool:
        if self.tool_name != tool_name:
            # ``mcp__server`` names every tool of that server (claude-code semantics).
            return (
                self.kind == "tool"
                and self.tool_name.startswith("mcp__")
                and self.tool_name.count("__") == 1
                and tool_name.startswith(self.tool_name + "__")
            )
        if self.kind == "tool":
            return True
        for subject in subjects:
            if self.kind == "exact":
                if subject == self.value:
                    return True
            elif self.kind == "prefix":
                if subject.startswith(str(self.value)):
                    return True
            elif isinstance(self.value, re.Pattern) and self.value.search(subject):
                return True
        return False


class AllowRule(DenyRule):
    """One positive operation rule parsed with the same syntax as deny rules."""

    invalid_label = "allow"


@dataclass(frozen=True)
class PermissionRuleSet:
    """Merged user/project policy sources in evaluation order."""

    deny_rules: tuple[DenyRule, ...] = ()
    allow_rules: tuple[AllowRule, ...] = ()


def merge_permission_rule_sources(
    *,
    user_deny_rules: Sequence[DenyRule] = (),
    org_deny_rules: Sequence[DenyRule] = (),
    project_deny_rules: Sequence[DenyRule] = (),
    user_allow_rules: Sequence[AllowRule] = (),
    org_allow_rules: Sequence[AllowRule] = (),
    project_allow_rules: Sequence[AllowRule] = (),
) -> PermissionRuleSet:
    """Merge user and project policy sources without changing evaluation policy."""

    return PermissionRuleSet(
        deny_rules=(*user_deny_rules, *org_deny_rules, *project_deny_rules),
        allow_rules=(*user_allow_rules, *org_allow_rules, *project_allow_rules),
    )


def _unescape(text: str) -> str:
    result: list[str] = []
    index = 0
    while index < len(text):
        character = text[index]
        if character == "\\" and index + 1 < len(text):
            result.append(text[index + 1])
            index += 2
            continue
        result.append(character)
        index += 1
    return "".join(result)


def _has_unescaped_wildcard(text: str) -> bool:
    index = 0
    while index < len(text):
        if text[index] == "\\":
            index += 2
            continue
        if text[index] == "*":
            return True
        index += 1
    return False


def _compile_wildcard(literal: str) -> re.Pattern[str]:
    parts: list[str] = []
    for character in literal:
        if character == "*":
            parts.append(".*")
        else:
            parts.append(re.escape(character))
    return re.compile("".join(parts), re.DOTALL)


class PermissionGuard:
    """Deny-first pre-decision layer consulted before any approval policy."""

    def __init__(
        self,
        *,
        mode: ApprovalMode = ApprovalMode.DEFAULT,
        deny_rules: Sequence[DenyRule] = (),
        allow_rules: Sequence[AllowRule] = (),
    ) -> None:
        self.mode = ApprovalMode(mode)
        self.deny_rules = tuple(deny_rules)
        self.allow_rules = tuple(allow_rules)

    @staticmethod
    def request_subjects(request: ApprovalRequest) -> tuple[str, ...]:
        """Text candidates derived from the request itself."""

        parts: list[str] = []
        if request.command is not None:
            joined = " ".join(request.command.argv)
            parts.append(joined)
            parts.extend(command_segments(joined))
        if request.tool_call is not None:
            parts.extend(
                str(value)
                for value in request.tool_call.arguments.values()
                if isinstance(value, str)
            )
        return tuple(parts)

    def forbidden_reason(
        self,
        request: ApprovalRequest,
        subjects: Sequence[str] | None = None,
    ) -> str | None:
        """Return why this request is unconditionally forbidden, if it is."""

        resolved = self.request_subjects(request) if subjects is None else tuple(subjects)
        for rule in self.deny_rules:
            tool_name = request.tool_call.name if request.tool_call is not None else ""
            if rule.matches(tool_name, resolved):
                return f"deny rule {rule.tool_name} ({rule.kind})"
        if request.effect in {ToolEffect.EXECUTE, ToolEffect.MODIFY_EXECUTE}:
            classification = self.command_policy(request, resolved)
            if classification.action is CommandPolicyAction.DENY:
                return classification.reason
        return None

    def command_policy(
        self,
        request: ApprovalRequest,
        subjects: Sequence[str] | None = None,
    ) -> CommandPolicyResult:
        """Return the command policy classification for an execution request."""

        if request.effect not in {ToolEffect.EXECUTE, ToolEffect.MODIFY_EXECUTE}:
            return CommandPolicyResult(
                CommandPolicyAction.ALLOW,
                f"non-execute effect: {request.effect.value}",
            )
        resolved = self.request_subjects(request) if subjects is None else tuple(subjects)
        if not resolved:
            return CommandPolicyResult(CommandPolicyAction.DENY, "execute request has no command")

        timeout = request.command.timeout_seconds if request.command is not None else None
        results = tuple(
            classify_command_policy(subject, timeout_seconds=timeout)
            for subject in resolved
            if subject.strip()
        )
        if not results:
            return CommandPolicyResult(CommandPolicyAction.DENY, "execute request has no command")
        for result in results:
            if result.action is CommandPolicyAction.DENY:
                return result
        for result in results:
            if result.action is CommandPolicyAction.ASK:
                return result
        return results[0]

    def approval_policy_reason(
        self,
        request: ApprovalRequest,
        subjects: Sequence[str] | None = None,
    ) -> str:
        """Return an approval-visible policy reason for ASK-classified commands."""

        reasons: list[str] = []
        classification = self.command_policy(request, subjects)
        if classification.action is CommandPolicyAction.ASK:
            reasons.append(classification.reason)
        protected = self.protected_write_reason(request)
        if protected is not None:
            reasons.append(protected)
        return "; ".join(reasons)

    @classmethod
    def protected_write_reason(cls, request: ApprovalRequest) -> str | None:
        """Why this side effect touches a protected path, or None.

        Best-effort text inspection in the spirit of claude-code's bypass-immune
        safety check: shell commands that are not read-only and mention a
        protected path, and file edits whose target is one.
        """

        if request.effect is ToolEffect.READ or request.tool_call is None:
            return None
        for text in cls._write_targets(request.tool_call.name, request.tool_call.arguments):
            name = protected_path_in(text)
            if name is not None:
                return f"protected path: {name}"
        return None

    @classmethod
    def _write_targets(cls, tool_name: str, arguments: Mapping[str, object]) -> list[str]:
        targets: list[str] = []
        if tool_name == "shell":
            command = arguments.get("command")
            if isinstance(command, str) and not is_read_only_command(command):
                targets.append(command)
        path = arguments.get("path")
        if isinstance(path, str) and tool_name != "shell":
            targets.append("/" + path)
        patch = arguments.get("patch")
        if isinstance(patch, str):
            for match in _PATCH_PATH_PATTERN.finditer(patch):
                targets.extend("/" + group for group in match.groups() if group)
        steps = arguments.get("steps")
        if tool_name == "tool_transaction" and isinstance(steps, Sequence):
            for step in steps:
                if not isinstance(step, Mapping):
                    continue
                step_args = step.get("args")
                if isinstance(step_args, Mapping):
                    targets.extend(cls._write_targets(str(step.get("op", "")), step_args))
        return targets

    def pre_decision(
        self,
        request: ApprovalRequest,
        subjects: Sequence[str] | None = None,
    ) -> ApprovalDecision | None:
        """Return DENY / ALLOW_ONCE without consulting the wrapped policy.

        None means "no opinion": continue with grant reuse, prompting, or the
        inner policy exactly as before.
        """

        reason = self.forbidden_reason(request, subjects)
        if reason is not None:
            return ApprovalDecision.DENY
        # Protected-path writes always reach a human, ahead of allow rules and
        # dangerous mode (claude-code permissions.ts step 1g ordering).
        if self.protected_write_reason(request) is not None:
            return None
        resolved = self.request_subjects(request) if subjects is None else tuple(subjects)
        tool_name = request.tool_call.name if request.tool_call is not None else ""
        for rule in self.allow_rules:
            if rule.matches(tool_name, resolved):
                return ApprovalDecision.ALLOW_ONCE
        if self._is_read_only_shell(request):
            return ApprovalDecision.ALLOW_ONCE
        if (
            self.mode is ApprovalMode.DANGEROUS
            and _TIER_RANK[request.effect] <= DANGEROUS_AUTO_ALLOW_MAX_RANK
            and tool_name not in DANGEROUS_STILL_ASK_TOOLS
        ):
            return ApprovalDecision.ALLOW_ONCE
        return None

    @staticmethod
    def _is_read_only_shell(request: ApprovalRequest) -> bool:
        if request.effect is not ToolEffect.EXECUTE or request.tool_call is None:
            return False
        if request.tool_call.name != "shell":
            return False
        command = request.tool_call.arguments.get("command")
        return isinstance(command, str) and is_read_only_command(command)


class GuardedApprovalPolicy:
    """Wrap an :class:`ApprovalPolicy` so every decision passes the guard first."""

    def __init__(self, inner: ApprovalPolicy, guard: PermissionGuard) -> None:
        self._inner = inner
        self._guard = guard

    @property
    def guard(self) -> PermissionGuard:
        return self._guard

    async def decide(self, request: ApprovalRequest) -> ApprovalDecision:
        pre_decision = self._guard.pre_decision(request)
        if pre_decision is not None:
            return pre_decision
        policy_reason = self._guard.approval_policy_reason(request)
        if policy_reason and request.policy_reason != policy_reason:
            request = request.model_copy(update={"policy_reason": policy_reason})
        return await self._inner.decide(request)


def plan_dangerous_mode_entry(
    *,
    accepted: bool,
    env_acknowledged: bool,
    is_tty: bool,
    is_root: bool,
    sandboxed: bool,
) -> str:
    """Gate entry into dangerous mode the way upstream agents do.

    Returns ``"granted"`` when the run may start immediately and ``"prompt"``
    when an interactive confirmation dialog must be shown first. Raises
    :class:`DangerousModeError` when entry is refused outright.
    """

    if is_root and not sandboxed:
        raise DangerousModeError(
            "--dangerous cannot be used with root/sudo privileges; run inside a sandbox "
            "and set LOOPLANE_SANDBOX=1 to override"
        )
    if accepted or env_acknowledged:
        return "granted"
    if not is_tty:
        raise DangerousModeError(
            "--dangerous requires interactive confirmation; re-run inside a terminal "
            "or set LOOPLANE_ACCEPT_DANGEROUS_MODE=1 to acknowledge it non-interactively"
        )
    return "prompt"
