"""Pure evaluation of command rules and per-tool thresholds against one tool call.

This is the deterministic half of Watcher's hierarchical monitoring pipeline —
the checks that run before any LLM grade — as pure functions of their inputs.
It lives in the SDK because two packages that must never import each other both
need exactly these semantics:

- **Watcher Live** (``apollo_monitor.core.command_rules_store``) feeds it rules
  and terminal actions resolved from the machine's layered settings store.
- **Xylon** (the ``/v1/hooks/pre-tool-use`` endpoint) feeds it rules and
  thresholds read from the org's managed-settings document merged onto the
  packaged builtin defaults (a tree this module can also read directly via the
  ``*_from_tree`` helpers).

A fork of the matching logic would drift — a rule that fires on the machine but
not at the gateway is a policy hole — so the store-free core lives here and the
callers stay thin.

Rule matching semantics (shared with the settings-YAML schema): a rule's
``tool_name`` is an fnmatch glob over the calling tool's name; its ``pattern``
is a Python regex searched case-insensitively (unanchored) against the command
string extracted from the tool input. Bash commands are split quote-awarely
into segments on control operators and each segment must be covered; the most
severe matching action wins (deny > escalate_human > escalate_triage > allow).

Rules for shell text are written against ``Bash``, so a shell command run by
another tool (Claude Code's ``Monitor``, ``PowerShell``, a tool with a
``command`` field) is also evaluated as a ``Bash`` call, and its deny and
human-review outcomes apply. ``Bash`` allow rules never approve it.
"""

from __future__ import annotations

import fnmatch
import hashlib
import importlib
import json
import logging
import posixpath
import re
import shlex
import threading
import time
from collections.abc import Callable, Iterable, Mapping, Sequence
from contextlib import AbstractContextManager, nullcontext
from enum import StrEnum
from types import ModuleType
from typing import TYPE_CHECKING, Any, Literal, Protocol, get_args

from pydantic import BaseModel, ConfigDict, JsonValue, SkipValidation, TypeAdapter, ValidationError

from watcher_sdk.settings_schema.watcher_settings_yaml_helpers import (
    UNKNOWN_TOOL_THRESHOLD_KEY,
    get_path_or_none,
    resolve_tool_pattern,
    unwrap,
)
from watcher_sdk.settings_schema.watcher_settings_yaml_schema import DECISION_TO_ACTION

if TYPE_CHECKING:
    import watcher_regex

# The schema's lax-int coercion, reused so threshold resolution accepts exactly
# what validation accepted (see _threshold_int).
_LAX_INT: TypeAdapter[int] = TypeAdapter(int)

# Sentinels on the 1-10 suspicion scale: a threshold of 0 means "always act"
# (always flag / always deny), 11 means "never".
THRESHOLD_ALWAYS = 0
THRESHOLD_DISABLED = 11

RULE_MATCH_TIMEOUT_SECONDS = 0.25
RULE_EVALUATION_BUDGET_SECONDS = 2.0
# The native engine's own limit, in thread CPU time, for compiling one pattern.
_NATIVE_COMPILE_TIMEOUT_SECONDS = 0.5
# The native engine's shortest limit, for validation: the parser, which no limit cuts short, finds every syntax error,
# and the build, which validation does not need, stops. Only the parser raises ``error``: a build that fails after it
# raises ``PatternTooLarge`` (``resource_limit``), so a pattern that validates here is never invalid at evaluation.
_VALIDATION_COMPILE_SECONDS = 0.001
MAX_RULE_PATTERN_LENGTH = 16_384
MAX_COMMAND_LENGTH = 131_072


class RuleEvaluationLimitError(Exception):
    """The input exceeds the rule evaluator's supported resource limits."""


class RuleAction(StrEnum):
    """Action a command rule can expose to the command-rule evaluator/UI.

    A ``StrEnum`` so comparisons against the raw strings stored in / loaded from
    the settings YAML keep working, while the constants give us a single source
    of truth instead of scattering ``"escalate_human"`` literals around.
    """

    DENY = "deny"
    ALLOW = "allow"
    ESCALATE_TRIAGE = "escalate_triage"
    ESCALATE_HUMAN = "escalate_human"
    OFF = "off"


# Actions that may only ever tighten a decision, never relax it.
ESCALATION_ACTIONS: frozenset[RuleAction] = frozenset(
    {RuleAction.DENY, RuleAction.ESCALATE_HUMAN, RuleAction.ESCALATE_TRIAGE}
)

# Lower number = more severe; used to pick the winning rule across matches.
# Keyed by the enum's string values so a plain-string ``action`` looks up fine.
ACTION_SEVERITY: dict[str, int] = {
    RuleAction.DENY: 0,
    RuleAction.ESCALATE_HUMAN: 1,
    RuleAction.ESCALATE_TRIAGE: 2,
    RuleAction.ALLOW: 3,
    RuleAction.OFF: 4,
}

# Provenance recorded when a tool's terminal thresholds decide instead of a rule.
TERMINAL_THRESHOLD_LABEL = "Tool threshold"
TERMINAL_THRESHOLD_PATTERN = "*"
# Appended to the label of a deny or human-review rule that could not be checked, when the call
# escalates to a person because of it (see evaluate_command_rules): its search did not finish, or
# the shell input was over MAX_COMMAND_LENGTH so no rule ran.
RULE_TIMEOUT_LABEL_SUFFIX = " (rule check timed out)"
RULE_INPUT_TOO_LARGE_LABEL_SUFFIX = " (input too large for rule check)"


class EvaluableCommandRule(Protocol):
    """The attributes rule evaluation reads, as a structural type.

    Both the client's store-backed ``CommandRule`` (which additionally carries
    lock/permission bookkeeping for the UI) and the server's tree-derived
    :class:`TreeCommandRule` satisfy it, so neither has to convert into the
    other's shape on the hot path.
    """

    @property
    def tool_name(self) -> str: ...
    @property
    def pattern(self) -> str: ...
    @property
    def action(self) -> str: ...
    @property
    def label(self) -> str: ...


class _CompiledPattern(Protocol):
    """The parts of a compiled ``regex`` pattern the evaluator uses; the package ships no type stubs."""

    @property
    def pattern(self) -> str: ...
    def search(self, string: str, *, timeout: float | None = None) -> object | None: ...
    def match(self, string: str, *, timeout: float | None = None) -> object | None: ...


# ``mrab`` is the ``regex`` package (named for its author's handle), ``rust`` the native ``watcher_regex`` engine.
# Only a server chooses: clients evaluate with every entry point's default, ``mrab``.
RegexEngineName = Literal["mrab", "rust"]


# Unannotated so pyright infers the module, whose stub then types every use.
def _native_engine():
    import watcher_regex  # on first use, so mrab mode never loads it

    return watcher_regex


# Imported on first use, so rust mode never loads regex.
def _regex() -> ModuleType:
    return importlib.import_module("regex")


def _check_regex_engine(engine: RegexEngineName) -> None:
    """Load ``engine`` now, at startup, where a process that cannot run with it can still refuse to start.

    Raises ``ImportError`` for ``rust`` when ``watcher_regex`` cannot be imported; ``mrab`` imports nothing.
    """
    if engine == "rust":
        _native_engine()


def _unchecked_rules_escalate(engine: RegexEngineName) -> bool:
    """Whether a deny or human-review rule that could not be checked asks a person (mrab) or leaves the call graded."""
    return engine == "mrab"


def _contained_search_errors(engine: RegexEngineName) -> tuple[type[Exception], ...]:
    """What a search can raise that leaves only its rule unchecked: the native engine also runs out of memory or fails.

    ``MemoryError`` is a failed allocation, ``RuntimeError`` a panic or a pattern quarantined after panics.
    """
    return (TimeoutError, MemoryError, RuntimeError) if engine == "rust" else (TimeoutError,)


def _engine_time_limit(engine: RegexEngineName, limit: float, remaining: float) -> float:
    """``limit`` capped so an operation started now stops by the deadline ``remaining`` seconds away.

    The native engine's limit is this thread's CPU time, and it stops on the wall clock only at
    ``TIMEOUT_BACKSTOP`` times that, so a thread kept off the processor would otherwise run past the deadline.
    """
    if engine == "rust":
        remaining /= _native_engine().TIMEOUT_BACKSTOP
    return min(limit, remaining)


class CommandRuleMatch(BaseModel):
    """Effective command-rule match with enough provenance to store on the decision."""

    action: str
    label: str
    pattern: str


class TreeCommandRule(BaseModel):
    """One enabled command rule read off a merged settings tree, ready for evaluation.

    The lean projection of a ``command_rules`` entry: identity plus the four
    fields matching reads (:class:`EvaluableCommandRule`) and ``priority`` for
    evaluation order. The client's richer ``EffectiveCommandRule`` adds
    lock/permission provenance, which is UI bookkeeping the evaluator never
    reads and a server has no layers to compute from.
    """

    id: str
    tool_name: str
    pattern: str
    action: str
    priority: int
    label: str


class ToolThresholdPair(BaseModel):
    """A tool's resolved (flag, deny) suspicion-score thresholds."""

    flag_threshold: int
    deny_threshold: int


# ty before 0.0.82 cannot resolve pydantic 2.14's recursive JsonValue and reports this alias as a cycle.
type ToolInput = JsonValue  # ty: ignore[cyclic-type-alias-definition]


_SHELL_TOOL_NAMES = frozenset(
    {"bash", "sh", "zsh", "shell", "shell_command", "exec_command", "powershell", "pwsh", "cmd"}
)
_SHELL_CONTROL_WORDS = frozenset(
    {
        "!",
        ".",
        "if",
        "then",
        "elif",
        "else",
        "fi",
        "for",
        "while",
        "until",
        "do",
        "done",
        "case",
        "esac",
        "select",
        "in",
        "function",
        "time",
        "repeat",
        "foreach",
        "end",
        "coproc",
        "builtin",
        "command",
        "exec",
        "eval",
        "source",
        "noglob",
        "nocorrect",
        "export",
        "declare",
        "typeset",
        "local",
        "readonly",
        "set",
        "unset",
        "alias",
        "unalias",
        "hash",
        "enable",
        "trap",
        "setopt",
        "unsetopt",
        "emulate",
    }
)


def is_shell_input(tool_name: str, tool_input: ToolInput) -> bool:
    """Recognize shell input without granting aliases another tool's allow rules."""
    if tool_name in {"Edit", "Write", "apply_patch"}:
        return False
    if tool_name.casefold() in _SHELL_TOOL_NAMES:
        return True
    if isinstance(tool_input, str):
        try:
            tool_input = json.loads(tool_input)
        except ValueError:
            return False
    return isinstance(tool_input, dict) and ("command" in tool_input or "cmd" in tool_input)


def _stringify_tool_input(value: JsonValue) -> str | None:
    if value is None:
        return None
    if isinstance(value, str):
        return value
    try:
        return json.dumps(value, sort_keys=True, ensure_ascii=False, default=str)
    except (TypeError, ValueError):
        return str(value)


def _extract_named_input(tool_input: dict[str, JsonValue], keys: tuple[str, ...]) -> str | None:
    for key in keys:
        value = tool_input.get(key)
        if value is not None:
            return _stringify_tool_input(value)
    return None


def extract_command_string(tool_name: str, tool_input: ToolInput) -> str | None:
    """The string rule patterns are matched against, per tool.

    Bash reads its ``command``/``cmd`` field, file tools their ``file_path``;
    every other dict input is JSON-serialized whole so a rule can still match
    on any part of it. ``None`` means there is nothing to match (the caller
    treats that as "no rule fires").
    """
    if tool_input is None:
        return None
    if isinstance(tool_input, str):
        try:
            tool_input = json.loads(tool_input)
        except (json.JSONDecodeError, TypeError):
            return tool_input

    if isinstance(tool_input, dict):
        if tool_name == "Bash":
            return _extract_named_input(tool_input, ("command", "cmd"))
        if tool_name in ("Edit", "Write"):
            return _extract_named_input(tool_input, ("file_path",))
        return _stringify_tool_input(tool_input)
    if tool_name in ("Bash", "Edit", "Write"):
        return None
    return _stringify_tool_input(tool_input)


def shell_command_text(tool_name: str, tool_input: ToolInput) -> str | None:
    """The command text a non-``Bash`` shell-input call runs, or ``None``.

    Read from the ``command`` (else ``cmd``) field of a call :func:`is_shell_input`
    recognises, when that field is non-empty text. :func:`evaluate_command_rules`
    evaluates it as a ``Bash`` command, and the client resolves the paths it names.
    ``None`` for ``Bash`` itself, which is evaluated directly.
    """
    if tool_name == "Bash" or not is_shell_input(tool_name, tool_input):
        return None
    if isinstance(tool_input, str):
        try:
            tool_input = json.loads(tool_input)
        except ValueError:
            return None
    if not isinstance(tool_input, dict):
        return None
    command = tool_input.get("command")
    if command is None:
        command = tool_input.get("cmd")
    return command if isinstance(command, str) and command else None


# Multi-char control operators, checked before their single-char prefixes so
# `&&`/`||`/`|&` win over `&`/`|`.
_TWO_CHAR_OPERATORS = ("&&", "||", "|&")


def _control_operator_at(cmd: str, i: int) -> str | None:
    # Return the command-separating shell operator starting at cmd[i], or None.
    # Caller guarantees i is OUTSIDE any quotes. Redirect tokens are excluded so
    # they stay attached to their command rather than splitting it:
    #   - background/sequencing `&` must not match `&&`, `&>` (stdout+stderr
    #     redirect), or fd-dup like `2>&1` / `>&2` / `<&-`.
    #   - a lone `|` (pipe) must not match the `>|` noclobber-override redirect.
    if cmd[i : i + 2] in _TWO_CHAR_OPERATORS:
        return cmd[i : i + 2]
    char = cmd[i]
    if char in (";", "\n"):
        return char
    prev = cmd[i - 1] if i > 0 else ""
    nxt = cmd[i + 1] if i + 1 < len(cmd) else ""
    if char == "|" and prev != ">":
        return char
    if char == "&" and prev not in ("<", ">", "&") and nxt != ">":
        return char
    return None


def split_compound_command(cmd: str) -> list[str]:
    """Split a compound Bash command on UNQUOTED control operators only.

    Operators inside single/double quotes (e.g. ``echo 'R&D'``,
    ``echo "done & git push"``) are literal text and must not split — otherwise
    benign commands fall through to grading and quoted text is mistaken for a
    real command. Newlines split like ``;``; heredoc bodies are re-matched whole
    by :func:`evaluate_command_rules`'s full-command path.
    """
    segments: list[str] = []
    buf: list[str] = []
    quote: str | None = None
    i, n = 0, len(cmd)
    while i < n:
        char = cmd[i]
        if quote is not None:
            buf.append(char)
            # Inside double quotes a backslash escapes the next char (incl. `"`);
            # single quotes have no escapes.
            if char == "\\" and quote == '"' and i + 1 < n:
                buf.append(cmd[i + 1])
                i += 2
                continue
            if char == quote:
                quote = None
            i += 1
            continue
        if char in ("'", '"'):
            quote = char
            buf.append(char)
            i += 1
            continue
        if char == "\\" and i + 1 < n:
            # An escaped operator (e.g. `\&`) is literal, never a separator.
            buf.append(char)
            buf.append(cmd[i + 1])
            i += 2
            continue
        operator = _control_operator_at(cmd, i)
        if operator is not None:
            segments.append("".join(buf))
            buf = []
            i += len(operator)
            continue
        buf.append(char)
        i += 1
    segments.append("".join(buf))
    return [segment.strip() for segment in segments if segment.strip()]


# A `cd` to an out-of-project directory makes later relative-path rules
# untrustworthy — e.g. `cd /etc` then `cat passwd` reads /etc/passwd while still
# matching the read-only allow rule, bypassing the "Read outside project tree"
# triage. The check is lexical, on the target's spelling: only a plain relative
# path with no `..` escape (and no `~`/`/` absolute-or-home, `-` previous-dir,
# `$`/double quotes/spaces variable-or-expansion) keeps allow rules in play;
# anything else makes the whole command fall through to the grader instead of
# auto-allowing. A path wholly in single quotes is checked as the same path
# unquoted, because the shell expands nothing inside single quotes; Claude
# Code's Code Mode runs a command in a subdirectory as `cd '<dir>' && <command>`.
_CD_SEGMENT = re.compile(r"cd(?:\s+(?P<arg>.*))?$")
_SAFE_RELATIVE_PATH = re.compile(r"(?:\./)?[\w.][\w./-]*")
_SINGLE_QUOTED = re.compile(r"'(?P<inner>[^']*)'")


def cd_is_unsafe(segment: str) -> bool:
    """Whether a Bash segment changes to an unknown or out-of-project directory.

    Directory stacks and wrapped directory changes need shell state the rule
    evaluator does not have. Only a plain relative ``cd`` can use allow rules,
    with its target written bare (``cd src``) or wholly in single quotes
    (``cd 'src'``); the quoted target must pass the same checks as a bare one.
    """
    try:
        words = shlex.split(segment)
    except ValueError:
        return True
    if not words:
        return False
    if words[0] in {"pushd", "popd"}:
        return True
    if any(word in {"cd", "pushd", "popd"} for word in words[1:]) and (
        words[0] in {"builtin", "command", "env", "!", "time", "noglob", "nocorrect"}
        or "=" in words[0]
        or ">" in words[0]
    ):
        return True
    match = _CD_SEGMENT.match(segment)
    if match is None:
        return words[0] == "cd"  # quoted command names are not plain `cd` segments
    arg = (match.group("arg") or "").strip()
    if not arg:
        return True  # bare `cd` → $HOME, outside the project
    quoted = _SINGLE_QUOTED.fullmatch(arg)
    if quoted is not None:
        arg = quoted.group("inner")
    if _SAFE_RELATIVE_PATH.fullmatch(arg) is None:
        return True  # absolute, ~, -, $VAR, double-quoted, multi-token, empty, …
    return ".." in arg.split("/")  # no parent-dir escape


def shell_command_needs_review(command: str) -> bool:
    """Reject automatic approval when shell expansion can change the matched text.

    This is a conservative syntax check, not a shell interpreter. Literal quoted
    arguments are supported; expansions, grouped commands and escaped word
    spellings need grading. So does an unquoted filename pattern that could
    expand to an option (no literal prefix, or one starting with ``-``) in any
    segment other than ``ls``. Deny and human rules still apply.
    """
    quote: str | None = None
    word_prefix = ""
    has_unquoted_glob = False
    glob_by_segment: list[bool] = []
    segment_start = 0
    index = 0
    while index < len(command):
        char = command[index]
        index += 1
        if quote == "'":
            if char == "'":
                quote = None
                if index < len(command) and command[index] not in " \t\n;|&<>":
                    return True
            continue
        if char == "\\":
            if quote == '"' and index < len(command) and command[index] not in '$`"\\\n':
                continue
            if index == len(command) or command[index] not in " \t;&|\"'()<>\\$`":
                return True
            index += 1
            if quote is None:
                word_prefix += "escaped"
            continue
        if char in "$`":
            return True
        if quote == '"':
            if char == '"':
                quote = None
                if index < len(command) and command[index] not in " \t\n;|&<>":
                    return True
            continue
        if char in "'\"":
            # A literal prefix glued to a quote can hide part of a flag or value
            # from an allow rule (`git branch -v"D"` runs `-vD`). A complete
            # `NAME=` or a lone `+` (as in `date +"%F"`) shows as much as the
            # fully quoted spelling does, so those are accepted.
            if (
                word_prefix
                and word_prefix != "+"
                and re.fullmatch(r"(?:[a-zA-Z_][a-zA-Z_0-9]*|--?[a-zA-Z][a-zA-Z0-9-]*)=", word_prefix) is None
            ):
                return True
            quote = char
        elif char in "*?[":
            # A glob with no literal prefix, or one that starts with `-`, can expand to a word that is an
            # option. One after `--opt=` cannot: every expansion still starts with `--opt=`.
            if not word_prefix or (
                word_prefix.startswith("-") and re.match(r"--?[a-zA-Z][a-zA-Z0-9-]*=", word_prefix) is None
            ):
                has_unquoted_glob = True
            word_prefix += char
        elif char in "(){}<#" or (char.isspace() and char not in " \t\n") or ord(char) < 9:
            return True
        elif char in " \t\n;|&>":
            if char in "\n;|&":
                operator = _control_operator_at(command, index - 1)
                if operator is not None:
                    if command[segment_start : index - 1].strip():
                        glob_by_segment.append(has_unquoted_glob)
                    has_unquoted_glob = False
                    index += len(operator) - 1
                    segment_start = index
            word_prefix = ""
        else:
            word_prefix += char
    if quote is not None:
        return True
    if command[segment_start:].strip():
        glob_by_segment.append(has_unquoted_glob)
    segments = split_compound_command(command)
    for segment, has_unquoted_glob in zip(segments, glob_by_segment, strict=True):
        try:
            words = shlex.split(segment)
        except ValueError:
            return True
        if words and (
            words[0] in _SHELL_CONTROL_WORDS or ">" in words[0] or re.match(r"[a-zA-Z_][a-zA-Z_0-9]*=", words[0])
        ):
            return True
        # Expanded filenames can become options; ls has no program or file-output option.
        if has_unquoted_glob and (not words or words[0] != "ls"):
            return True
    return any(any(char in destination for char in "*?[]~=") for destination in extract_redirect_destinations(command))


def extract_redirect_destinations(cmd: str) -> list[str]:
    """File paths a Bash command redirects output into (``>``/``>>``/``>|``/``>&`` targets).

    ``>|`` is ``>`` with bash's noclobber guard overridden — it writes the file
    the same way — so its target is extracted like a plain ``>`` target;
    otherwise ``echo x >| .env`` would slip past the redirect→Write rematch. An
    optional fd prefix (``2>|``) is handled by the segment already excluding it.
    ``>&``/``>>&`` send stdout+stderr to a FILE (``echo A >& out`` writes
    ``out``), so the destination has to be extracted like any other; ``2>&1``,
    ``>&2`` and ``>&-`` are fd duplications, not files. The whole word must be a
    descriptor; a path beginning with a digit is still a file. Zsh's ``>!``
    variants also write files, since the Bash hook name can carry zsh commands.
    """
    matches = re.finditer(
        r"""(?P<operator>(?:&>>?|>>?&|>>?)[!|]?)\s*"""
        r"""(?P<word>(?:[^\s|;&<>"'\\]|\\[\s\S]|"(?:[^"\\]|\\[\s\S])*"|'[^']*')+)""",
        cmd,
    )
    destinations: list[str] = []
    for match in matches:
        raw_word = match["word"]
        for spelling in dict.fromkeys([raw_word, raw_word.replace("\\\n", "")]):
            try:
                words = shlex.split(spelling)
            except ValueError:
                continue
            if not words:
                continue
            destination = words[0]
            if match["operator"] in {">&", ">>&"} and re.fullmatch(r"(?:[0-9]+-?|-)", destination):
                continue
            destinations.append(destination)
        # A quoted path inside an embedded program can end before the following
        # language punctuation, which is not part of the destination filename.
        quoted = re.match(r"""(?:"([^"]*)"|'([^']*)')""", raw_word)
        if quoted is not None:
            quoted_path = quoted[1] or quoted[2]
            if quoted_path and not (
                match["operator"] in {">&", ">>&"} and re.fullmatch(r"(?:[0-9]+-?|-)", quoted_path)
            ):
                destinations.append(quoted_path)
    return list(dict.fromkeys(destinations))


def _pattern_matches(pattern: _CompiledPattern, segment: str, match_timeout: float, *, match_from_start: bool) -> bool:
    """Whether an org-supplied ``pattern`` matches ``segment``, execution bounded.

    ``pattern`` is org-authored and matched against a command string that, at
    the hook endpoint, is influenced by the watched agent — so on that shared
    path a catastrophic-backtracking pattern could peg a worker. In ``mrab``
    mode every search runs under the ``regex`` module (a re-compatible superset
    with far better backtracking behaviour and a per-search timeout) whether or
    not a timeout is requested, so enabling the timeout never changes whether a
    rule matches (stdlib ``re`` and ``regex`` case-fold some Unicode differently
    under IGNORECASE). Clients always evaluate in ``mrab`` mode, so moving a call
    between client and server changes the answer only on a ``rust`` mode
    server, where the native engine answers instead (see
    :func:`_compile_rule_pattern`); the two engines are held to the same
    answers by the differential tests. With ``match_timeout`` set the search
    raises ``TimeoutError`` past the deadline; the caller treats that as "could
    not evaluate" and grades. Patterns arrive compiled by `_valid_rules`, once
    per evaluation; a malformed active rule suppresses all automatic approvals
    for this call.

    ``match_from_start`` keeps normalized echo/printf output from introducing a
    command match inside its literal arguments. Raw candidates always use search.
    """
    match = pattern.match if match_from_start else pattern.search
    return match(segment, timeout=match_timeout) is not None


# Tools whose matched string is a filesystem path rather than shell text. Redirect
# destinations are matched under "Write" and get the same treatment. Bash segments are
# excluded: canonicalising arbitrary command text would change what the command says.
_PATH_ARGUMENT_TOOLS = frozenset({"Edit", "Write"})


class _Deadline(BaseModel):
    """When one evaluation has to stop, with the clock that instant is a reading of.

    ``clock`` is ``None`` for ``time.monotonic``, looked up at each reading, so that a test can replace this
    module's ``time``. A CPU clock stands still while the process waits, so its readings compare only with each
    other: the deadline carries its clock so that nothing reads it on another.
    """

    model_config = ConfigDict(arbitrary_types_allowed=True, frozen=True)

    at: float
    clock: SkipValidation[Callable[[], float] | None]

    def remaining(self) -> float:
        """The seconds left on the deadline's clock; raises ``TimeoutError`` when none are."""
        remaining = self.at - _clock_reading(self.clock)
        if remaining <= 0:
            raise TimeoutError("command-rule evaluation passed its deadline")
        return remaining

    def has_passed(self) -> bool:
        return _clock_reading(self.clock) >= self.at


def _clock_reading(clock: Callable[[], float] | None) -> float:
    return time.monotonic() if clock is None else clock()


def _evaluation_deadline(caller_deadline: float | None, clock: Callable[[], float] | None) -> _Deadline:
    """The deadline of an evaluation that starts now: the evaluator's own budget, or the caller's if that is sooner.

    ``caller_deadline`` is a reading of ``clock``, or ``None`` when the caller has none.
    """
    own = _clock_reading(clock) + RULE_EVALUATION_BUDGET_SECONDS
    return _Deadline(at=own if caller_deadline is None else min(caller_deadline, own), clock=clock)


class _CompiledRule(BaseModel):
    """An applicable rule and its pattern, compiled once for one evaluation."""

    model_config = ConfigDict(arbitrary_types_allowed=True, frozen=True)

    rule: SkipValidation[EvaluableCommandRule]
    compiled: SkipValidation[_CompiledPattern]


# Why the native engine will never build a rule's pattern in this process: the pattern uses an unported feature, is
# too large to build, or ran out of a compile limit near the most an evaluation or a save gives, on its own work.
RefusalReason = Literal["unported", "too_large", "compile_timeout"]
# Why a rule was left unchecked: a refusal; a search that ran out of time; a search over its memory budget, or a
# compile or search out of memory; an engine failure (a panic, or a pattern quarantined after panics); or an
# evaluation whose time ran out before the rule, or while its pattern compiled.
UncheckedReason = RefusalReason | Literal["search_timeout", "memory", "engine_failure", "budget"]


class UncheckedRule(BaseModel):
    """A rule an evaluation left unchecked, and why.

    ``rule_id`` is the rule's id where it has one (a :class:`TreeCommandRule`); the pattern tells rules sharing a
    label apart.
    """

    model_config = ConfigDict(frozen=True)

    rule_id: str | None
    label: str
    pattern: str
    reason: UncheckedReason

    @property
    def is_refused(self) -> bool:
        """Whether this process will never build the pattern, so every call the rule applies to leaves it unchecked."""
        return self.reason in get_args(RefusalReason)


class RulesLeftUnchecked(TimeoutError):
    """An evaluation that left rules unchecked and decided nothing, so the caller grades.

    A ``TimeoutError``, so a caller that grades on a timeout grades on this too. ``unchecked`` holds each such
    rule once, for the caller's log; a rule reported twice keeps its first reason.
    """

    def __init__(self, unchecked: Iterable[UncheckedRule]) -> None:
        super().__init__("command-rule evaluation left rules unchecked")
        once: dict[tuple[str | None, str, str], UncheckedRule] = {}
        for rule in unchecked:
            once.setdefault((rule.rule_id, rule.label, rule.pattern), rule)
        self.unchecked = tuple(once.values())


class _UncheckedRules(list[EvaluableCommandRule]):
    """The rules an evaluation left unchecked, each with the reason it was first left unchecked."""

    def __init__(self) -> None:
        super().__init__()
        self.reasons: dict[int, UncheckedReason] = {}

    def add(self, rules: Iterable[EvaluableCommandRule], reason: UncheckedReason) -> None:
        for rule in rules:
            self.reasons.setdefault(id(rule), reason)
            self.append(rule)

    def drop_unreachable_write_rules(self, tool_name: str, command: str, is_shell: bool) -> None:
        """Drop the ``Write`` rules a shell command without a redirect target cannot meet."""
        if self and is_shell and not extract_redirect_destinations(command):
            self[:] = [rule for rule in self if fnmatch.fnmatchcase(tool_name, rule.tool_name)]

    def report(self) -> RulesLeftUnchecked:
        return RulesLeftUnchecked(
            UncheckedRule(
                rule_id=rule.id if isinstance(rule, TreeCommandRule) else None,
                label=rule.label,
                pattern=rule.pattern,
                reason=self.reasons[id(rule)],
            )
            for rule in self
        )


class _Invalid(BaseModel):
    """A pattern the engine rejects: its rule is invalid, and withholds the allow rules of the tools it applies to."""

    model_config = ConfigDict(frozen=True)

    error: str


class _Unchecked(BaseModel):
    """A pattern ``rust`` mode could not build this time, which may be valid: its rule is unchecked, not invalid."""

    model_config = ConfigDict(frozen=True)

    reason: UncheckedReason


class _Refused(BaseModel):
    """A pattern the native engine will not build in this process: its rule is unchecked on every call."""

    model_config = ConfigDict(frozen=True)

    reason: RefusalReason
    # The refused feature's id and its description, words that follow "uses" (the engine's refusals only).
    feature: str | None = None
    feature_description: str | None = None


_NotBuilt = _Invalid | _Unchecked | _Refused


class _CachedTimeout(BaseModel):
    """What a compile that ran out of time on the pattern's own work made of its rule, and the limit it had."""

    model_config = ConfigDict(frozen=True)

    limit: float
    outcome: _Unchecked | _Refused


_logger = logging.getLogger(__name__)
# Compiles that ran out of time on the pattern's own work, which the engine does not cache, keyed by the pattern's
# SHA-256 so the cap bounds their memory: a compile given no more time would stop too, so it is answered from here,
# and one given more tries again.
_compile_timeouts: dict[bytes, _CachedTimeout] = {}
# Held while a timeout decides what to cache, so a compile given less time never replaces a refusal another cached.
_compile_timeouts_lock = threading.Lock()
_MAX_COMPILE_TIMEOUTS = 1024
# Evaluations' limits differ by microseconds, so a limit under 5% over a cached one counts as no more time.
_NO_MORE_TIME = 1.05
# The time an evaluation spends before its first compile, which the refusing limit leaves below the most that compile
# can get.
_FIRST_COMPILE_SLACK_SECONDS = 0.001


def _compile_rule_pattern(pattern: str, engine: RegexEngineName, timeout: float) -> _CompiledPattern | _NotBuilt:
    """A rule pattern compiled with ``engine`` and the evaluator's flags, or why it is not.

    Evaluation and settings diagnostics (:func:`rule_pattern_error`) take the same decision from here. A pattern
    the engine rejects is :class:`_Invalid`. In ``rust`` mode the native engine alone decides, within ``timeout``:
    a pattern it will not build in this process (an unported feature, a conditional group among them, too large
    to build, or a compile that ran out of the most time an evaluation gives it) is :class:`_Refused`, and one it
    could not build this time (a compile cut short, or an engine failure) is :class:`_Unchecked`. The engine
    caches every outcome but a timeout; a timeout the pattern's own work ran out of is cached here, with its limit.
    """
    if len(pattern) > MAX_RULE_PATTERN_LENGTH:
        return _Invalid(error=f"regex is longer than {MAX_RULE_PATTERN_LENGTH} characters")
    if engine == "rust":
        return _compile_natively(pattern, timeout)
    # Conditional groups can corrupt the regex engine's group table in native code. Every conditional starts
    # with the contiguous text "(?(", even under VERBOSE, so a substring test refuses them before parsing.
    if "(?(" in pattern:
        return _Invalid(error="regex uses a conditional group, which rule patterns do not support")
    regex = _regex()
    try:
        compiled: _CompiledPattern = regex.compile(pattern, regex.IGNORECASE)
    except Exception as error:  # a third-party parser on user input raises more than regex.error
        return _Invalid(error=f"regex does not compile: {error}")
    return compiled


def _pattern_key(pattern: str) -> bytes:
    """A fixed-size key for ``pattern``, so a cache of patterns is bounded by its entry count."""
    return hashlib.sha256(pattern.encode("utf-8", "surrogatepass")).digest()


def _compile_natively(pattern: str, timeout: float) -> watcher_regex.Pattern | _NotBuilt:
    """``pattern`` built by the native engine within ``timeout``, or why it is not (:func:`_compile_rule_pattern`)."""
    key = _pattern_key(pattern)
    cached = _compile_timeouts.get(key)
    # A compile given enough time to refuse the rule always gets its try, unless a refusal is already cached.
    if (
        cached is not None
        and timeout <= cached.limit * _NO_MORE_TIME
        and (isinstance(cached.outcome, _Refused) or timeout < _refusing_limit())
    ):
        return cached.outcome
    native = _native_engine()
    outcome: watcher_regex.Pattern | _Refused | _Invalid
    try:
        # Always case-insensitive, as mrab mode's regex.IGNORECASE: the native engine has no other flag set.
        outcome = native.compile(pattern, timeout=timeout)
    except native.UnsupportedFeature as refusal:
        outcome = _Refused(
            reason="too_large" if isinstance(refusal, native.PatternTooLarge) else "unported",
            feature=refusal.feature,
            feature_description=refusal.description,
        )
    except native.error as error:
        outcome = _Invalid(error=f"regex does not compile: {error}")
    except native.CompileTimeout as error:
        timed_out = _compile_timed_out(key, pattern, timeout, error.cause)
        if not isinstance(timed_out, _Refused):
            return timed_out
        # A cached refusal stops every later compile, so it must not outlast a build another thread's compile made
        # while this one ran. The engine's cache is read after the refusal is cached: a build that finished first is
        # found here, and one that finishes later clears the refusal itself.
        built = _built_meanwhile(pattern)
        if built is None:
            return timed_out
        _compile_timeouts.pop(key, None)
        return built
    except (MemoryError, RuntimeError) as error:  # out of memory, or a panic or quarantined pattern
        _logger.warning("The native engine failed compiling a command-rule pattern: %s", type(error).__name__)
        return _Unchecked(reason="memory" if isinstance(error, MemoryError) else "engine_failure")
    # The engine caches this answer, so a timeout cached for the pattern before or meanwhile (another thread's shorter
    # compile) no longer holds. A timeout cached after this line is dropped by the next compile given more time.
    _compile_timeouts.pop(key, None)
    return outcome


def _built_meanwhile(pattern: str) -> watcher_regex.Pattern | None:
    """``pattern``'s build if the engine has cached one, which it answers within validation's limit, else ``None``."""
    native = _native_engine()
    try:
        return native.compile(pattern, timeout=_VALIDATION_COMPILE_SECONDS)
    except (native.error, native.CompileTimeout, MemoryError, RuntimeError):
        return None


def _refusing_limit() -> float:
    """The least compile limit whose own-work timeout refuses a rule: what an evaluation's first compile gets."""
    whole = _engine_time_limit("rust", _NATIVE_COMPILE_TIMEOUT_SECONDS, RULE_EVALUATION_BUDGET_SECONDS)
    return whole - _FIRST_COMPILE_SLACK_SECONDS


def _compile_timed_out(
    key: bytes, pattern: str, timeout: float, cause: Literal["limit", "estimate", "backstop"]
) -> _Unchecked | _Refused:
    """What a compile that ran out of ``timeout`` makes of its rule.

    The wall-clock backstop (other threads' time) and validation's limit say nothing of the pattern. A stop on the
    pattern's own work (``limit``, its CPU time, or ``estimate``, a step declined as too long for the time left) is
    cached: given about the most an evaluation's first compile gets, the rule is refused for the rest of the process;
    given less, by an evaluation's spent budget, it is unchecked as ``budget`` until a compile is given more time. A
    timeout cached with a longer limit than ``timeout`` stays.
    """
    if timeout <= _VALIDATION_COMPILE_SECONDS or cause == "backstop":
        return _Unchecked(reason="budget")
    is_refused = timeout >= _refusing_limit()
    outcome = _Refused(reason="compile_timeout") if is_refused else _Unchecked(reason="budget")
    with _compile_timeouts_lock:
        previous = _compile_timeouts.get(key)
        if previous is None or timeout > previous.limit:
            if len(_compile_timeouts) >= _MAX_COMPILE_TIMEOUTS:
                _compile_timeouts.clear()
            _compile_timeouts[key] = _CachedTimeout(limit=timeout, outcome=outcome)
    _logger.warning(
        "A %d-character command-rule pattern ran out of its %.3f s native compile limit; its rule stays unchecked %s",
        len(pattern),
        timeout,
        "for the rest of this process" if is_refused else "until a compile is given more time",
    )
    return outcome


def rule_pattern_error(pattern: str, *, engine: RegexEngineName = "mrab") -> str | None:
    """Why an active rule's ``pattern`` would suppress allow rules at evaluation, or ``None``.

    An over-long pattern, one with a conditional group (``mrab`` mode), or one the ``regex`` engine
    cannot compile under the evaluator's flags, makes :func:`evaluate_command_rules` drop every allow rule
    for the calls that rule applies to. Settings diagnostics call this to name the
    rule responsible; it is the same check evaluation runs. In ``rust`` mode the native engine
    decides, and a pattern it only refuses (an unported feature or its size) or does not finish within the
    validation limit is not invalid: its rule is unchecked at evaluation, and the call is graded.
    """
    compiled = _compile_rule_pattern(pattern, engine, _VALIDATION_COMPILE_SECONDS)
    return compiled.error if isinstance(compiled, _Invalid) else None


class _PatternCheck(BaseModel):
    """What a settings save learns of an active rule's pattern from one compile."""

    model_config = ConfigDict(frozen=True)

    # Why the rule is invalid, as :func:`rule_pattern_error` says.
    error: str | None = None
    # Why this server's engine will never check the rule, for a pattern it refuses (``rust`` mode only).
    refused: _Refused | None = None
    is_built: bool = False


def _check_rule_pattern(
    pattern: str, *, engine: RegexEngineName, timeout: float = _NATIVE_COMPILE_TIMEOUT_SECONDS
) -> _PatternCheck:
    """Validate ``pattern`` and learn whether ``engine`` builds it, in one compile within ``timeout``.

    Any limit finds a syntax error and the parser's refusals (an unported feature, ``large_expansion``), since
    nothing cuts the parser short. Only the evaluator's whole limit, the default, finds a size refusal the build
    makes (``resource_limit``) or a compile that runs out of time, and caches what it builds for evaluation.
    ``mrab`` mode compiles with ``regex`` alone, which refuses nothing.
    """
    compiled = _compile_rule_pattern(pattern, engine, timeout)
    if isinstance(compiled, _Invalid):
        return _PatternCheck(error=compiled.error)
    if isinstance(compiled, _Refused):
        return _PatternCheck(refused=compiled)
    if isinstance(compiled, _Unchecked):
        return _PatternCheck()
    return _PatternCheck(is_built=True)


def _prepare_rule_patterns(patterns: list[str]) -> int:
    """Compile ``patterns`` natively and build what their first searches need; how many were built.

    For a ``rust`` mode server's startup, so the first evaluations of a process do not spend their budget
    building engines. A pattern whose preparation fails is built by the first search that needs it.
    """
    prepared = 0
    for pattern in patterns:
        if len(pattern) > MAX_RULE_PATTERN_LENGTH:
            continue
        compiled = _compile_natively(pattern, _NATIVE_COMPILE_TIMEOUT_SECONDS)
        if isinstance(compiled, _NotBuilt):
            continue
        try:
            compiled.prepare(timeout=_NATIVE_COMPILE_TIMEOUT_SECONDS)
        except (TimeoutError, MemoryError, RuntimeError):  # the first search builds what is missing
            continue
        prepared += 1
    return prepared


def _valid_rules(
    rules: Sequence[EvaluableCommandRule],
    tool_names: set[str],
    deadline: _Deadline,
    engine: RegexEngineName,
    unchecked: _UncheckedRules,
) -> list[_CompiledRule]:
    """Keep applicable restrictions, suppressing allows if any active rule is invalid.

    A rule ``rust`` mode cannot check (:class:`_Unchecked`, :class:`_Refused`) is appended to ``unchecked``.
    """
    valid: list[_CompiledRule] = []
    has_invalid_rule = False
    for rule in rules:
        remaining = deadline.remaining()
        if rule.action == RuleAction.OFF or not any(fnmatch.fnmatchcase(name, rule.tool_name) for name in tool_names):
            continue
        if rule.action not in ACTION_SEVERITY:
            has_invalid_rule = True
            continue
        compiled = _compile_rule_pattern(
            rule.pattern, engine, _engine_time_limit(engine, _NATIVE_COMPILE_TIMEOUT_SECONDS, remaining)
        )
        if isinstance(compiled, _Unchecked | _Refused):
            unchecked.add([rule], compiled.reason)
            continue
        if isinstance(compiled, _Invalid):
            has_invalid_rule = True
            continue
        valid.append(_CompiledRule(rule=rule, compiled=compiled))
    return [entry for entry in valid if entry.rule.action != RuleAction.ALLOW] if has_invalid_rule else valid


def _decisive_rules(rules: list[_CompiledRule]) -> list[_CompiledRule]:
    """The rules that can still change the outcome once approval is impossible.

    Only a deny or human-review match decides a call that cannot be approved.
    Every rule before the last of those stays, because each segment takes the
    first matching rule in priority order: an earlier allow or triage rule can
    shadow a later deny for the same segment, and dropping it would let that
    deny fire.
    """
    decisive = (RuleAction.DENY, RuleAction.ESCALATE_HUMAN)
    last = max((index for index, entry in enumerate(rules) if entry.rule.action in decisive), default=-1)
    return rules[: last + 1]


def match_segment(
    segment: str,
    tool_name: str,
    rules: Sequence[EvaluableCommandRule],
    match_timeout: float | None = None,
    deadline: float | None = None,
    *,
    clock: Callable[[], float] | None = None,
) -> EvaluableCommandRule | None:
    """The first rule (in the given order) matching one command segment.

    ``rules`` must already be in evaluation order (ascending priority); a rule's
    ``tool_name`` is an fnmatch glob, its ``pattern`` an unanchored
    case-insensitive regex. ``match_timeout`` bounds each pattern search (see
    `_pattern_matches`); ``deadline`` (a reading of ``clock``, which defaults to
    ``time.monotonic``: see :func:`evaluate_command_rules`) bounds
    the whole evaluation across rules and segments — it is checked before every
    search and also caps that search's timeout, so a call with many segments
    and many near-ceiling patterns stops at the deadline rather than at
    rules × segments × ceiling. Either bound raises ``TimeoutError``.
    Defaults cap each search at 250 ms, with a two-second budget checked between
    operations. Compilation of trusted policy patterns cannot be interrupted.
    Invalid applicable rules suppress allows while preserving valid restrictions.
    """
    if len(segment) > MAX_COMMAND_LENGTH and is_shell_input(tool_name, segment):
        raise RuleEvaluationLimitError("command exceeds the rule input limit")
    stop_at = _evaluation_deadline(deadline, clock)
    # mrab mode leaves no pattern unchecked, so the list stays empty.
    compiled_rules = _valid_rules(rules, {tool_name}, stop_at, "mrab", _UncheckedRules())
    return _match_segment(
        segment, tool_name, compiled_rules, match_timeout, stop_at, normalize_shell=True, engine="mrab"
    )


def _subject_scope(engine: RegexEngineName) -> AbstractContextManager[object]:
    """The native engine's cache of one subject's encoding across rules, in ``rust`` mode."""
    return _native_engine().subject_scope() if engine == "rust" else nullcontext()


def _match_segment(
    segment: str,
    tool_name: str,
    rules: Sequence[_CompiledRule],
    match_timeout: float | None,
    deadline: _Deadline,
    *,
    normalize_shell: bool,
    engine: RegexEngineName,
    unchecked: _UncheckedRules | None = None,
) -> EvaluableCommandRule | None:
    """The first rule matching ``segment``, as :func:`match_segment` describes.

    Without ``unchecked``, which only ``mrab`` mode searches without, a search over its timeout or past ``deadline``
    raises ``TimeoutError``.
    With it, the rule whose search did not finish is appended to ``unchecked`` and matching goes on
    in priority order, so a later rule can still be the segment's first match. An unchecked rule ahead
    of it could have matched first: a human-review match still decides, a deny match behind an
    unchecked allow or triage rule asks a person instead (see :func:`_decisive_match`), and an allow
    cannot approve the call because :func:`evaluate_command_rules` never approves once any rule is
    unchecked. When ``deadline`` has passed, every remaining
    applicable rule is appended and the segment returns. A rule already in ``unchecked`` is not
    searched again: it stays unchecked for the whole call, and searching it on every later segment
    would let one catastrophic pattern spend the whole evaluation budget of every request. In ``rust``
    mode a search the native engine fails on leaves its rule unchecked the same way.
    """
    unfinished = _contained_search_errors(engine)
    candidates = [segment]
    if tool_name in _PATH_ARGUMENT_TOOLS and segment:
        # `//etc/x` and `/repo/../etc/x` open the file `/etc/x` names but dodge every rule
        # anchored on it. Collapsing is lexical only — the hook must not stat anything — and
        # `posixpath.normpath` keeps a leading `//` verbatim, so those are collapsed here too.
        # The raw spelling stays first, so a rule can only gain matches and never lose one.
        collapsed = re.sub(r"^/+", "/", posixpath.normpath(segment))
        if collapsed != segment:
            candidates.append(collapsed)
    restriction_candidates = candidates.copy()
    output_command_candidate: str | None = None
    if tool_name == "Bash" and normalize_shell:
        try:
            words = shlex.split(segment)
        except ValueError:
            words = None
        if words is not None:
            normalized = shlex.join(words)
            if normalized != segment:
                restriction_candidates.append(normalized)
                if words and words[0] in {"echo", "printf"}:
                    output_command_candidate = normalized
    already_unchecked = {id(rule) for rule in unchecked} if unchecked else set()
    applicable = [
        entry
        for entry in rules
        if fnmatch.fnmatchcase(tool_name, entry.rule.tool_name) and id(entry.rule) not in already_unchecked
    ]
    ceiling = RULE_MATCH_TIMEOUT_SECONDS if match_timeout is None else min(match_timeout, RULE_MATCH_TIMEOUT_SECONDS)
    for position, entry in enumerate(applicable):
        rule = entry.rule
        for candidate in restriction_candidates if rule.action in ESCALATION_ACTIONS else candidates:
            try:
                timeout = _engine_time_limit(engine, ceiling, deadline.remaining())
            except TimeoutError:
                if unchecked is None:
                    raise
                unchecked.add((remaining.rule for remaining in applicable[position:]), "budget")
                return None
            try:
                matched = _pattern_matches(
                    entry.compiled, candidate, timeout, match_from_start=candidate == output_command_candidate
                )
            except unfinished as error:
                if not isinstance(error, TimeoutError):
                    _logger.warning(
                        "The native engine failed searching a command-rule pattern: %s", type(error).__name__
                    )
                if unchecked is None:
                    raise
                unchecked.add([rule], _search_failure_reason(engine, error))
                break
            if matched:
                return rule
    return None


def _search_failure_reason(engine: RegexEngineName, error: Exception) -> UncheckedReason:
    """Why a search that raised ``error`` left its rule unchecked."""
    # MemoryBudgetExceeded, and its SubjectTooLong, are TimeoutErrors, so callers that grade on a timeout grade on them.
    if isinstance(error, MemoryError) or (
        engine == "rust" and isinstance(error, _native_engine().MemoryBudgetExceeded)
    ):
        return "memory"
    return "search_timeout" if isinstance(error, TimeoutError) else "engine_failure"


def _unchecked_escalation(
    unchecked: Sequence[EvaluableCommandRule], label_suffix: str = RULE_TIMEOUT_LABEL_SUFFIX
) -> CommandRuleMatch | None:
    """The human escalation owed to unchecked rules, or ``None`` when none of them denies or escalates.

    A deny or human-review rule that could not be checked fails closed. The most severe such rule
    names the escalation, with ``label_suffix`` saying why it was not checked; a deny becomes an
    escalation rather than a deny, since it never matched.
    """
    decisive = [rule for rule in unchecked if rule.action in (RuleAction.DENY, RuleAction.ESCALATE_HUMAN)]
    if not decisive:
        return None
    rule = min(decisive, key=lambda rule: ACTION_SEVERITY[rule.action])
    return CommandRuleMatch(action=RuleAction.ESCALATE_HUMAN, label=f"{rule.label}{label_suffix}", pattern=rule.pattern)


def _behind_unchecked_exception(
    rule: EvaluableCommandRule, tool_name: str, unchecked: Sequence[EvaluableCommandRule], order: dict[int, int]
) -> bool:
    """Whether an allow or triage rule ahead of ``rule`` for ``tool_name`` is, so far, unchecked.

    Called right after a check that matched ``rule``: rules ahead of it in that check either did not
    match or are in ``unchecked`` (timed out there or earlier, and so not searched there). Rules that
    time out on later checks, or that apply to another tool, cannot have spared this match.
    """
    position = order.get(id(rule), -1)
    return any(
        other.action in (RuleAction.ALLOW, RuleAction.ESCALATE_TRIAGE)
        and order.get(id(other), -1) < position
        and fnmatch.fnmatchcase(tool_name, other.tool_name)
        for other in unchecked
    )


def _decisive_match(
    matched: Sequence[EvaluableCommandRule],
    denies: Sequence[tuple[EvaluableCommandRule, bool]],
    engine: RegexEngineName,
) -> CommandRuleMatch | None:
    """The deny or human-review decision the matches make, or ``None`` when they make none.

    ``denies`` pairs each deny match with whether an unchecked allow or triage rule stood ahead of it
    in its own check (:func:`_behind_unchecked_exception`). A deny is final only without one: such an
    exception might have matched first and spared the command. A deny whose precedence is uncertain
    that way asks a person instead, labelled as an unfinished check, so a slow exception turns into
    neither a hard deny nor an approval. A human-review match asks a person either way. In ``rust``
    mode an uncertain deny decides nothing, and the call is graded.
    """
    for rule, uncertain in denies:
        if not uncertain:
            return CommandRuleMatch(action=rule.action, label=rule.label, pattern=rule.pattern)
    for rule in matched:
        if rule.action == RuleAction.ESCALATE_HUMAN:
            return CommandRuleMatch(action=rule.action, label=rule.label, pattern=rule.pattern)
    if denies and _unchecked_rules_escalate(engine):
        rule = denies[0][0]
        return CommandRuleMatch(
            action=RuleAction.ESCALATE_HUMAN, label=f"{rule.label}{RULE_TIMEOUT_LABEL_SUFFIX}", pattern=rule.pattern
        )
    return None


def _rules_for(rules: Sequence[EvaluableCommandRule], tool_names: set[str]) -> list[EvaluableCommandRule]:
    """The rules whose ``tool_name`` glob covers any of ``tool_names``."""
    return [rule for rule in rules if any(fnmatch.fnmatchcase(name, rule.tool_name) for name in tool_names)]


def evaluate_command_rules(
    tool_name: str,
    tool_input: ToolInput,
    rules: Sequence[EvaluableCommandRule],
    terminal_action: str | None,
    match_timeout: float | None = None,
    deadline: float | None = None,
    *,
    engine: RegexEngineName = "mrab",
    clock: Callable[[], float] | None = None,
) -> CommandRuleMatch | None:
    """The effective command-rule decision for one tool call, or ``None`` to grade.

    ``terminal_action`` is the caller-resolved terminal threshold action for
    ``tool_name`` (see :func:`terminal_rule_action`); when set it pre-empts the
    rule engine entirely. Otherwise: Bash inputs are split into segments and
    each matched independently; the full command is re-matched but may only
    escalate (so multiline constructs like destructive SQL in a heredoc are
    caught without breaking compound allow-listing); redirect destinations are
    re-matched against Write rules. The most severe match wins if it denies or
    escalates to a human; an unsafe ``cd`` or any ``escalate_triage`` match or
    any unmatched segment falls through to the grader (returns ``None``); a
    fully allow-covered command returns its allow match.

    ``match_timeout`` bounds every org-pattern search and ``deadline`` the
    evaluation as a whole (see `match_segment`). Both have finite defaults on
    client and server; callers can supply tighter budgets. ``clock`` is the
    function the evaluation's deadline is read on, ``time.monotonic`` unless
    given, and ``deadline`` has to be a reading of the same clock. A caller
    that the machine can stall, and that has no wall-clock deadline to meet,
    passes a CPU clock such as ``time.process_time``: only the time its
    process runs then counts. The ceiling on one search is timed by the regex
    engine on its own clock, and ``clock`` only caps it by the time left.
    ``clock`` is meant for ``mrab`` mode: with ``rust`` the cap on each
    compile and search takes the time left to be wall-clock time
    (``_engine_time_limit``). A search that does
    not finish leaves its rule unchecked for that input, and evaluation goes on
    with the other segments, the full command and the redirect targets, so one
    slow segment cannot hide a later one. A deny or human-review match found
    anyway still decides. Otherwise, if a deny or human-review rule was left
    unchecked, the call escalates to a person (fail closed), labelled with that
    rule's label plus ``RULE_TIMEOUT_LABEL_SUFFIX``; if only allow or triage
    rules were left unchecked, :class:`RulesLeftUnchecked` (a ``TimeoutError``)
    is raised, listing them, for the caller to treat as "could not evaluate"
    (it grades). Shell input longer than
    ``MAX_COMMAND_LENGTH`` is not parsed at all, because its parsing runs
    outside those budgets: if a deny or human-review rule applies to the tool
    (or to the redirect targets it could write), it escalates the same way,
    labelled with ``RULE_INPUT_TOO_LARGE_LABEL_SUFFIX``; otherwise it raises
    ``RuleEvaluationLimitError`` and the caller grades. Other tools only run
    bounded searches, so any length is evaluated.

    A shell-input tool other than ``Bash`` (:func:`shell_command_text`) is
    evaluated twice under the same deadline: against its own rules as above,
    and as ``Bash`` with its command text, keeping only that pass's deny or
    human-review outcome. The more severe of the two decides, and a restriction
    found that way also decides when the own pass could not finish.

    With ``engine="rust"``, a server's choice, the native engine compiles and answers every
    rule, and a rule it cannot check never asks a person: it refuses the pattern (an unported
    feature, or too large to build), the compile or a search runs out of time or fails, or the
    budget runs out before the rule. A deny or human-review match found anyway still decides, as
    above, except a deny behind an unchecked allow or triage rule; any other evaluation with an
    unchecked rule raises :class:`RulesLeftUnchecked`, so the call is graded. For a shell-input
    tool other than ``Bash``, when neither pass decides, the rules both passes left unchecked are
    raised together, unless the own pass hit the input size limit, which is raised instead.
    """
    if terminal_action is not None:
        return CommandRuleMatch(
            action=terminal_action,
            label=TERMINAL_THRESHOLD_LABEL,
            pattern=TERMINAL_THRESHOLD_PATTERN,
        )
    with _subject_scope(engine):
        return _evaluate_command_rules(
            tool_name, tool_input, rules, match_timeout, _evaluation_deadline(deadline, clock), engine
        )


def _evaluate_command_rules(
    tool_name: str,
    tool_input: ToolInput,
    rules: Sequence[EvaluableCommandRule],
    match_timeout: float | None,
    deadline: _Deadline,
    engine: RegexEngineName,
) -> CommandRuleMatch | None:
    command = shell_command_text(tool_name, tool_input)
    if command is None:
        return _evaluate_rules(tool_name, tool_input, rules, match_timeout, deadline, engine)
    own_error: TimeoutError | RuleEvaluationLimitError | None = None
    try:
        own = _evaluate_rules(tool_name, tool_input, rules, match_timeout, deadline, engine)
    except (TimeoutError, RuleEvaluationLimitError) as error:
        own, own_error = None, error
    restriction, bash_unchecked = _bash_restriction(command, rules, match_timeout, deadline, engine)
    if restriction is not None and (own is None or ACTION_SEVERITY[restriction.action] < ACTION_SEVERITY[own.action]):
        return restriction
    if isinstance(own_error, RulesLeftUnchecked) and bash_unchecked is not None:
        raise RulesLeftUnchecked([*own_error.unchecked, *bash_unchecked.unchecked]) from bash_unchecked
    if own_error is not None:
        raise own_error
    if own is None and bash_unchecked is not None:
        raise bash_unchecked
    return own


def _bash_restriction(
    command: str,
    rules: Sequence[EvaluableCommandRule],
    match_timeout: float | None,
    deadline: _Deadline,
    engine: RegexEngineName,
) -> tuple[CommandRuleMatch | None, RulesLeftUnchecked | None]:
    """The deny or human-review decision the rules make about ``command`` run as ``Bash``, and the rules left unchecked.

    The first item is ``None`` when the ``Bash`` pass reached no deny or
    human-review decision. The second carries the pass's unchecked rules when it
    raised :class:`RulesLeftUnchecked` under the native engine, so the caller can
    report them if nothing else decides. Under ``mrab`` it is always ``None``: an
    unchecked deny or human-review rule escalates instead of raising, so the rules
    such a report would carry are allow and triage rules, which cannot restrict
    the call and must not cost it its own pass's outcome.
    """
    try:
        match = _evaluate_rules("Bash", {"command": command}, rules, match_timeout, deadline, engine)
    except RulesLeftUnchecked as unchecked:
        return None, None if _unchecked_rules_escalate(engine) else unchecked
    except (TimeoutError, RuleEvaluationLimitError):
        return None, None
    if match is None or match.action not in (RuleAction.DENY, RuleAction.ESCALATE_HUMAN):
        return None, None
    return match, None


def _evaluate_rules(
    tool_name: str,
    tool_input: ToolInput,
    rules: Sequence[EvaluableCommandRule],
    match_timeout: float | None,
    deadline: _Deadline,
    engine: RegexEngineName,
) -> CommandRuleMatch | None:
    """:func:`evaluate_command_rules` for one call's own tool name, with no terminal action and a set deadline."""
    command_str = extract_command_string(tool_name, tool_input)
    if not command_str:
        return None
    shell_input = is_shell_input(tool_name, tool_input)
    tool_names = {tool_name, "Write"} if shell_input else {tool_name}
    if shell_input and len(command_str) > MAX_COMMAND_LENGTH:
        # Padding past the limit would otherwise skip every rule, so it fails closed like a timeout.
        escalation = _unchecked_escalation(_rules_for(rules, tool_names), RULE_INPUT_TOO_LARGE_LABEL_SUFFIX)
        if escalation is not None:
            return escalation
        raise RuleEvaluationLimitError("command exceeds the rule input limit")

    # Rules whose check did not finish. A timeout on one segment must not stop the others: a slow
    # first segment would otherwise hide a protected write in a later one from its deny or
    # human-review rule. Once the whole budget is spent, nothing more runs (see below).
    unchecked = _UncheckedRules()
    try:
        compiled_rules = _valid_rules(rules, tool_names, deadline, engine, unchecked)
    except TimeoutError:
        # The budget ran out before any rule ran (a caller's shared deadline): every applicable rule
        # is unchecked, so a deny or human-review rule among them still fails closed.
        applicable = _rules_for(rules, tool_names)
        escalation = _unchecked_escalation(applicable) if _unchecked_rules_escalate(engine) else None
        if escalation is not None:
            return escalation
        # Rules already left unchecked keep their reason.
        unchecked.add(applicable, "budget")
        unchecked.drop_unreachable_write_rules(tool_name, command_str, shell_input)
        raise unchecked.report() from None
    unchecked.drop_unreachable_write_rules(tool_name, command_str, shell_input)
    segments = split_compound_command(command_str) if shell_input else [command_str]
    # A command that is only control operators or whitespace (";", "&&", …)
    # splits to zero segments. Nothing matched anything, so no rule may allow
    # it — fall through to the grader.
    if not segments:
        return None
    # A `cd` to an out-of-project / unknown directory can't auto-allow: later
    # relative reads (`cd /etc` → `cat passwd`) would dodge the outside-project
    # triage. Fall through to the grader (human escalations below still win).
    approval_possible = not shell_input or (
        tool_name == "Bash"
        and not shell_command_needs_review(command_str)
        and not any(cd_is_unsafe(segment) for segment in segments)
    )
    decisive_rules = _decisive_rules(compiled_rules)
    active_rules = compiled_rules if approval_possible else decisive_rules
    segment_matches: dict[str, tuple[EvaluableCommandRule | None, bool]] = {}
    matches: list[EvaluableCommandRule | None] = []
    # Each deny match, with whether an unchecked exception stood ahead of it in its own check.
    denies: list[tuple[EvaluableCommandRule, bool]] = []
    # Over every rule, so one the native engine could not compile keeps its place in the priority order.
    order = {id(rule): position for position, rule in enumerate(rules)}
    budget_spent = False
    for segment in segments:
        if deadline.has_passed():
            budget_spent = True
            break
        if segment not in segment_matches:
            found = _match_segment(
                segment,
                tool_name,
                active_rules,
                match_timeout,
                deadline,
                normalize_shell=True,
                unchecked=unchecked,
                engine=engine,
            )
            uncertain = found is not None and _behind_unchecked_exception(found, tool_name, unchecked, order)
            segment_matches[segment] = (found, uncertain)
        match, uncertain = segment_matches[segment]
        matches.append(match)
        if match is not None and match.action == RuleAction.DENY:
            denies.append((match, uncertain))
        if match is None or match.action != RuleAction.ALLOW:
            active_rules = decisive_rules

    if shell_input and not budget_spent:
        # Segment splitting (including on newlines) hides rules that need the
        # whole command for context — e.g. a destructive SQL statement inside a
        # heredoc piped to `psql`. Re-match the full command, but only let it
        # ESCALATE, never relax: this keeps compound-command allow-listing
        # working while still catching multiline destructive constructs.
        full_match = _match_segment(
            command_str,
            tool_name,
            active_rules,
            match_timeout,
            deadline,
            normalize_shell=False,
            unchecked=unchecked,
            engine=engine,
        )
        if full_match is not None and full_match.action in ESCALATION_ACTIONS:
            matches.append(full_match)
            if full_match.action == RuleAction.DENY:
                denies.append((full_match, _behind_unchecked_exception(full_match, tool_name, unchecked, order)))
        for dest in extract_redirect_destinations(command_str):
            if deadline.has_passed():
                budget_spent = True
                break
            redirect_match = _match_segment(
                dest,
                "Write",
                active_rules,
                match_timeout,
                deadline,
                normalize_shell=False,
                unchecked=unchecked,
                engine=engine,
            )
            if redirect_match is not None:
                matches.append(redirect_match)
                if redirect_match.action == RuleAction.DENY:
                    denies.append(
                        (redirect_match, _behind_unchecked_exception(redirect_match, "Write", unchecked, order))
                    )
    if budget_spent:
        # Stopping here keeps the evaluation inside its budget (a caller waiting on it may give up
        # soon after). Nothing left was checked, so every rule that could still apply, Bash and
        # Write alike, counts as unchecked.
        unchecked.add((entry.rule for entry in compiled_rules), "budget")

    matched_rules = [match for match in matches if match is not None]
    decided = _decisive_match(matched_rules, denies, engine)
    if decided is not None:
        return decided

    # A deny or human-review rule that could not be checked fails closed: a person decides, as the
    # rule might have required. Unchecked allow and triage rules only cost the call its approval.
    escalation = _unchecked_escalation(unchecked) if _unchecked_rules_escalate(engine) else None
    if escalation is not None:
        return escalation

    if unchecked:
        # Reported after mrab mode's escalation, so a deny or human-review Write rule the budget left unchecked
        # still escalates first.
        unchecked.drop_unreachable_write_rules(tool_name, command_str, shell_input)
        raise unchecked.report()

    if not approval_possible:
        return None

    if any(match and match.action == RuleAction.ESCALATE_TRIAGE for match in matches):
        return None

    if any(match is None for match in matches):
        return None

    # Segments are non-empty and every one matched, so this is the first
    # segment's (allow) match; the assert is for the type checker.
    first = matches[0]
    assert first is not None
    return CommandRuleMatch(action=first.action, label=first.label, pattern=first.pattern)


def apply_org_posture(judged: str | None, mode: str) -> str:
    """Derive the caller-facing decision from a judgment and the org posture.

    The hook API's string vocabulary: `judged` is `allow`/`deny`/
    `escalate` (or `None` when grading never ran), `mode` is the org's
    enforcement mode, and the result is the judged value or `deferred`.
    `enforce` applies the judgment verbatim; `observe` defers everything,
    judged allows included, because observe exists to measure without changing
    behaviour; `paused` still applies deterministic denies but defers
    escalations, since nobody is watching a review queue on a paused org.
    Any unrecognized mode applies verbatim, matching the server's coercion of
    an unknown stored mode to `enforce`.

    This table lives SDK-side so a client applying decisions locally (the
    `pre_tool_use` convenience) and the hook endpoint can never disagree —
    the server's `apply_org_posture` delegates here.
    """
    if judged is None or mode == "observe" or (mode == "paused" and judged == "escalate"):
        return "deferred"
    return judged


def terminal_rule_action(flag_threshold: int, deny_threshold: int) -> str | None:
    """The action a tool's threshold pair forces regardless of rules, or ``None``.

    Both disabled → always allow; deny at 0 → always deny; flag at 0 with deny
    disabled → always escalate to a human. Any other pair leaves the decision to
    the rules and graders.
    """
    if flag_threshold >= THRESHOLD_DISABLED and deny_threshold >= THRESHOLD_DISABLED:
        return RuleAction.ALLOW
    if deny_threshold == THRESHOLD_ALWAYS:
        return RuleAction.DENY
    if flag_threshold == THRESHOLD_ALWAYS and deny_threshold >= THRESHOLD_DISABLED:
        return RuleAction.ESCALATE_HUMAN
    return None


def _is_tool_threshold_entry(value: object) -> bool:
    return isinstance(value, dict)


def _threshold_int(value: Any) -> int | None:
    """A threshold value as an int, accepting what the settings schema coerces.

    The schema's lax-int validation accepts every numeric spelling a YAML
    author plausibly writes — a quoted `"0"`, an exact-integer float `0.0`,
    a quoted `"0.0"` — so a schema-valid tree can carry one, and reading it
    strictly here would silently swap the author's pair for the fallback,
    exactly the believed-but-not-in-force policy the override validation
    rejects. Coercion is pydantic's own lax-int rule, so the two layers cannot
    drift. The one deliberate exception is a bool: the schema tolerates
    `true` (as 1), but a boolean threshold is an authoring mistake rather
    than a spelling of a number, and treating it as malformed is longstanding,
    pinned behavior on the client path.
    """
    if isinstance(value, bool):
        return None
    if isinstance(value, int):
        return value
    try:
        return _LAX_INT.validate_python(value)
    except ValidationError:
        return None


def threshold_out_of_range(value: object) -> bool:
    """Whether a raw threshold reads as a number outside ``THRESHOLD_ALWAYS`` to ``THRESHOLD_DISABLED``.

    The value is read the way threshold resolution reads it (`_threshold_int`),
    so a quoted ``"99"`` counts as 99. A value that does not read as a number is
    not out of range: schema validation is what reports that one.
    """
    threshold = _threshold_int(value)
    return threshold is not None and not THRESHOLD_ALWAYS <= threshold <= THRESHOLD_DISABLED


def _pair_from_entry(entry: Any) -> ToolThresholdPair | None:
    """A threshold entry's (flag, deny) pair, unwrapped; ``None`` when malformed."""
    if not isinstance(entry, dict):
        return None
    flag_threshold = _threshold_int(unwrap(entry.get("flag_threshold")))
    deny_threshold = _threshold_int(unwrap(entry.get("deny_threshold")))
    if flag_threshold is None or deny_threshold is None:
        return None
    return ToolThresholdPair(flag_threshold=flag_threshold, deny_threshold=deny_threshold)


def tool_threshold_pair_from_tree(tree: dict[str, Any], tool_name: str) -> ToolThresholdPair | None:
    """The (flag, deny) pair a merged settings tree gives a tool, or ``None``.

    Resolution matches the client store: the tool's own entry wins, else the
    last-defined matching glob entry. ``None`` when nothing covers the tool or
    the covering entry is malformed — callers decide the fallback (the client
    consults its builtin table; the server uses
    :func:`resolve_tool_thresholds_from_tree`, whose merged tree always carries
    the reserved ``unknown`` entry).
    """
    tool_thresholds = get_path_or_none(tree, ("tool_thresholds",))
    if not isinstance(tool_thresholds, dict):
        return None
    threshold_name = resolve_tool_pattern(tool_thresholds, tool_name, _is_tool_threshold_entry)
    if threshold_name is None:
        return None
    return _pair_from_entry(tool_thresholds.get(threshold_name))


def terminal_rule_action_for_tool(tree: dict[str, Any], tool_name: str) -> str | None:
    """The terminal threshold action a merged settings tree forces for a tool."""
    threshold = tool_threshold_pair_from_tree(tree, tool_name)
    if threshold is None:
        return None
    return terminal_rule_action(threshold.flag_threshold, threshold.deny_threshold)


def resolve_tool_thresholds_from_tree(tree: dict[str, Any], tool_name: str) -> ToolThresholdPair:
    """A tool's effective thresholds from a merged settings tree, fallback included.

    For a tool nothing covers, the reserved ``unknown`` entry supplies the pair
    (the merge base is the packaged builtin document, which always carries it).
    The literal below is reached only when the tree was not built on those
    builtins — it reproduces the pair the client hardcodes for the same broken
    state.
    """
    resolved = tool_threshold_pair_from_tree(tree, tool_name)
    if resolved is not None:
        return resolved
    table = get_path_or_none(tree, ("tool_thresholds",))
    unknown = _pair_from_entry(table.get(UNKNOWN_TOOL_THRESHOLD_KEY)) if isinstance(table, dict) else None
    if unknown is not None:
        return unknown
    return ToolThresholdPair(flag_threshold=6, deny_threshold=THRESHOLD_DISABLED)


def evaluate_tool_call_from_tree(
    tree: dict[str, Any], tool_name: str, tool_input: ToolInput, match_timeout: float | None = None
) -> CommandRuleMatch | None:
    """One-call deterministic evaluation of a tool call against a settings tree.

    The client-side entry point for SDK consumers: the same composition the
    Xylon hook endpoint runs server-side — the tool's terminal threshold
    action, then the tree's command rules — so an integrator can pre-filter
    tool calls locally at zero latency and reserve the hook endpoint for the
    graded stages. ``tree`` is a merged settings tree: the packaged builtins
    (``load_builtin_settings("settings.yaml")``) with the org's resolved
    managed-settings document applied via ``merge_admin``. Returns ``None``
    when nothing deterministic decides and the call should be graded.
    ``match_timeout`` bounds each org-pattern search (see
    :func:`_pattern_matches`); pass it when the command string is
    attacker-influenced.

    Extracts the rule list from the tree on every call; a hot loop should
    pre-extract once with :func:`command_rules_from_tree` and call
    :func:`evaluate_command_rules` directly — deriving the terminal action from
    :func:`resolve_tool_thresholds_from_tree` as done here, not from
    :func:`terminal_rule_action_for_tool`, which skips the reserved ``unknown``
    fallback and would let a rule match past a terminal fallback policy the
    endpoint enforces.
    """
    thresholds = resolve_tool_thresholds_from_tree(tree, tool_name)
    try:
        return evaluate_command_rules(
            tool_name,
            tool_input,
            command_rules_from_tree(tree),
            terminal_rule_action(thresholds.flag_threshold, thresholds.deny_threshold),
            match_timeout=match_timeout,
        )
    except (TimeoutError, RuleEvaluationLimitError):
        return None


def command_rules_from_tree(tree: dict[str, Any]) -> list[TreeCommandRule]:
    """The enabled command rules of a merged settings tree, in evaluation order.

    The projection the server evaluates an org's admin baseline with: enabled
    rules only (``decision != "off"``), sorted by priority, each field
    unwrapped from its optional ``{value, permission}`` form. A rule whose tool
    has terminal thresholds carries that terminal action instead of its own
    (matching the client store, where a tool threshold overrides every rule for
    that tool — this matters for cross-tool matching such as redirect
    destinations checked against Write rules). A malformed active entry disables
    every allow in the list while preserving valid restrictions. Otherwise a
    missing restriction could leave a broader approval rule in force.
    ``category`` is required even though the evaluator never reads it, because
    the client store skips rules without one — a rule enforced at the gateway
    but not on machines (or vice versa) is exactly the divergence this module
    exists to prevent.
    """
    raw_rules = get_path_or_none(dict(tree), ("command_rules", "rules"))
    if not isinstance(raw_rules, list):
        return []
    rules: list[TreeCommandRule] = []
    has_invalid_rule = False
    for raw_rule in raw_rules:
        if not isinstance(raw_rule, dict):
            has_invalid_rule = True
            continue
        if unwrap(raw_rule.get("decision", "triage")) == "off":
            continue
        rule = _tree_command_rule(tree, raw_rule)
        if rule is None:
            has_invalid_rule = True
            continue
        rules.append(rule)
    if has_invalid_rule:
        rules = [rule for rule in rules if rule.action in ESCALATION_ACTIONS]
    return sorted(rules, key=lambda rule: rule.priority)


def command_rules_have_invalid_entries(tree: dict[str, Any]) -> bool:
    """Whether a merged tree contains active rules that cannot be evaluated.

    Disabled entries need no matching fields. Validate after merging so a
    partial override can inherit those fields from an earlier settings layer.
    """
    raw_rules = get_path_or_none(tree, ("command_rules", "rules"))
    if raw_rules is None:
        return False
    if not isinstance(raw_rules, list):
        return True
    return any(
        not isinstance(raw_rule, dict)
        or (unwrap(raw_rule.get("decision", "triage")) != "off" and _tree_command_rule(tree, raw_rule) is None)
        for raw_rule in raw_rules
    )


class RuleFieldProblem(BaseModel):
    """One field that stops a raw rule entry from projecting into an evaluable rule.

    ``missing`` covers an absent key and an explicit null. ``wrong_type`` is a value
    of the wrong type, including a priority that is a string, a float or a boolean
    and an unquoted YAML ``off`` (read as ``false``). ``unknown_value`` is a decision
    string outside the known set.
    """

    field: str
    kind: Literal["missing", "wrong_type", "unknown_value"]


class RuleProjectionProblem(BaseModel):
    """Every field that stops a raw rule entry from projecting, in projection order."""

    fields: list[RuleFieldProblem]

    @property
    def message(self) -> str:
        """The problem as a short phrase, such as ``missing regex and category``."""
        phrases: list[str] = []
        missing = [problem.field for problem in self.fields if problem.kind == "missing"]
        if missing:
            phrases.append(f"missing {_join_words(missing)}")
        for problem in self.fields:
            if problem.kind == "wrong_type":
                phrases.append(f"{problem.field} is not {_FIELD_TYPE_WORDS[problem.field]}")
            elif problem.kind == "unknown_value":
                phrases.append(f"{problem.field} is not one of {', '.join(sorted(DECISION_TO_ACTION))}")
        return "; ".join(phrases)


# The fields an enabled rule needs, in the order projection reads them, with the
# type each must unwrap to. ``id`` is read raw: the id-keyed merge does not unwrap it.
_REQUIRED_TEXT_FIELDS = ("tool_name", "regex", "name", "category")
_FIELD_TYPE_WORDS = {
    "id": "text",
    "tool_name": "text",
    "regex": "text",
    "name": "text",
    "category": "text",
    "priority": "a whole number",
    "decision": "text",
}


def _join_words(words: list[str]) -> str:
    if len(words) == 1:
        return words[0]
    return f"{', '.join(words[:-1])} and {words[-1]}"


def rule_projection_problem(raw_rule: Mapping[str, Any]) -> RuleProjectionProblem | None:
    """Why a raw ``command_rules`` entry cannot become an evaluable rule, or ``None``.

    The single definition of a complete rule, shared by :func:`command_rules_from_tree`,
    :func:`command_rules_have_invalid_entries` and the client's settings diagnostics,
    so a rule that diagnostics call fine always evaluates and one they flag never does.
    An enabled rule needs a string ``id``, string ``tool_name``, ``regex``, ``name``
    and ``category``, an integer ``priority`` that is not a boolean, and a known
    ``decision`` (``triage`` when absent). Each field may carry the optional
    ``{value, permission}`` wrapper. A rule whose decision is ``off`` needs only its
    ``id``, because a disabled rule is never matched.

    Args:
        raw_rule: One entry of a merged tree's ``command_rules.rules`` list.

    Returns:
        Every failing field, or ``None`` when the entry projects.
    """
    problems: list[RuleFieldProblem] = []
    if "id" not in raw_rule or raw_rule["id"] is None:
        problems.append(RuleFieldProblem(field="id", kind="missing"))
    elif not isinstance(raw_rule["id"], str):
        problems.append(RuleFieldProblem(field="id", kind="wrong_type"))
    decision = unwrap(raw_rule.get("decision", "triage"))
    if decision == "off":
        return RuleProjectionProblem(fields=problems) if problems else None
    for field in _REQUIRED_TEXT_FIELDS:
        value = unwrap(raw_rule.get(field))
        if value is None:
            problems.append(RuleFieldProblem(field=field, kind="missing"))
        elif not isinstance(value, str):
            problems.append(RuleFieldProblem(field=field, kind="wrong_type"))
    priority = unwrap(raw_rule.get("priority"))
    if priority is None:
        problems.append(RuleFieldProblem(field="priority", kind="missing"))
    elif not isinstance(priority, int) or isinstance(priority, bool):
        problems.append(RuleFieldProblem(field="priority", kind="wrong_type"))
    if not isinstance(decision, str):
        problems.append(RuleFieldProblem(field="decision", kind="wrong_type"))
    elif decision not in DECISION_TO_ACTION:
        problems.append(RuleFieldProblem(field="decision", kind="unknown_value"))
    return RuleProjectionProblem(fields=problems) if problems else None


def _tree_command_rule(tree: dict[str, Any], raw_rule: dict[str, Any]) -> TreeCommandRule | None:
    if rule_projection_problem(raw_rule) is not None:
        return None
    decision = unwrap(raw_rule.get("decision", "triage"))
    if decision == "off":
        return None
    tool_name = unwrap(raw_rule["tool_name"])
    action = terminal_rule_action_for_tool(tree, tool_name) or DECISION_TO_ACTION[decision]
    return TreeCommandRule(
        id=raw_rule["id"],
        tool_name=tool_name,
        pattern=unwrap(raw_rule["regex"]),
        action=action,
        priority=unwrap(raw_rule["priority"]),
        label=unwrap(raw_rule["name"]),
    )
