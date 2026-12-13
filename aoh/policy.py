"""The permission policy: every tool call is evaluated here, whatever the engine.

Evaluation order (the README documents the same list):
  1. hard invariants in code, which no YAML can override: harness tools are allowed; nothing is
     written outside workspace/; .env files, data/, config/ and the Claude login are never read;
  2. `deny` rules from config/policy.yaml, first match wins;
  3. the other rules (allow / ask) in file order, first match wins;
  4. `default` (ask or deny, never allow, so an unknown tool is never silently allowed).
The worker's gate (gate.py) calls evaluate(), then asks the person if the answer is "ask".
Bash is checked on a best-effort basis: redirections and path-like words are inspected, but a
shell can hide a path (variables, subshells), so anything not clearly safe should end in "ask".
"""

from __future__ import annotations

import fnmatch
import os
import re
import shlex
from dataclasses import dataclass
from pathlib import Path

import yaml

from .config import Settings

HARNESS_PREFIX = "mcp__aoh__"
WRITE_TOOLS = {"Write", "Edit", "MultiEdit", "NotebookEdit"}
PATH_KEYS = ("file_path", "notebook_path", "path")
ACTIONS = ("allow", "ask", "deny")
RULE_KEYS = {"id", "tool", "action", "command", "path", "url", "lanes", "reason"}
SHELL_OPERATORS = {"|", "||", "&", "&&", ";", ";;", "(", ")"}
# Where output may go without it counting as a write: nothing is stored there.
NULL_TARGETS = {"/dev/null", "nul", "NUL"}


class PolicyError(ValueError):
    """config/policy.yaml is missing or invalid. The harness fails closed instead of guessing."""


@dataclass(frozen=True)
class Rule:
    id: str
    tool: str  # glob; "|" separates alternatives
    action: str  # allow | ask | deny
    command: re.Pattern | None = None  # regex searched in Bash.command
    path: str | None = None  # glob on the path, written as workspace/... for anything inside the workspace
    url: re.Pattern | None = None  # regex searched in WebFetch.url
    lanes: tuple[str, ...] = ()  # empty = every lane
    reason: str = ""


@dataclass(frozen=True)
class Decision:
    action: str  # allow | ask | deny
    rule_id: str  # which rule decided; written to tool_calls.rule for the audit trail
    reason: str = ""


def _compile(rule_id: str, key: str, text: object) -> re.Pattern:
    try:
        return re.compile(str(text))
    except re.error as exc:
        raise PolicyError(f"rule {rule_id!r}: {key} is not a valid regex: {exc}") from None


def parse_rules(data: object) -> tuple[str, str, list[Rule]]:
    """Validate the parsed YAML. Unknown keys are errors: a typo must not silently widen a rule."""
    if not isinstance(data, dict):
        raise PolicyError("policy.yaml must be a mapping with `default` and `rules`")
    default = str(data.get("default", "ask"))
    if default not in ("ask", "deny"):
        raise PolicyError(f"default must be 'ask' or 'deny', got {default!r} (an unknown tool is never silently allowed)")
    background_ask = str(data.get("background_ask", "wait"))
    if background_ask not in ("wait", "deny"):
        raise PolicyError(f"background_ask must be 'wait' or 'deny', got {background_ask!r}")
    rules, seen = [], set()
    for i, raw in enumerate(data.get("rules") or [], 1):
        if not isinstance(raw, dict):
            raise PolicyError(f"rule #{i} must be a mapping")
        rule_id = str(raw.get("id") or f"#{i}")
        if unknown := set(raw) - RULE_KEYS:
            raise PolicyError(f"rule {rule_id!r}: unknown key(s) {sorted(unknown)}")
        if rule_id in seen:
            raise PolicyError(f"rule id {rule_id!r} is used twice")
        seen.add(rule_id)
        if not raw.get("tool"):
            raise PolicyError(f"rule {rule_id!r}: `tool` is required")
        if raw.get("action") not in ACTIONS:
            raise PolicyError(f"rule {rule_id!r}: action must be one of {', '.join(ACTIONS)}")
        lanes = raw.get("lanes") or []
        if not isinstance(lanes, list) or not set(lanes) <= {"chat", "background"}:
            raise PolicyError(f"rule {rule_id!r}: lanes must be a list of chat / background")
        rules.append(
            Rule(
                id=rule_id, tool=str(raw["tool"]), action=raw["action"],
                command=_compile(rule_id, "command", raw["command"]) if raw.get("command") else None,
                path=str(raw["path"]) if raw.get("path") else None,
                url=_compile(rule_id, "url", raw["url"]) if raw.get("url") else None,
                lanes=tuple(lanes), reason=str(raw.get("reason") or ""),
            )
        )
    return default, background_ask, rules


class Policy:
    def __init__(self, settings: Settings, default: str, background_ask: str, rules: list[Rule]):
        self.default, self.background_ask, self.rules = default, background_ask, rules
        self.workspace = settings.workspace.resolve()
        # Never readable by the agent: its own rules and config, the database, the Claude login.
        home = Path.home()
        self.protected = [
            settings.data_dir.resolve(), settings.config_dir.resolve(),
            (home / ".claude").resolve(), (home / ".claude.json").resolve(),
        ]

    # --- paths ------------------------------------------------------------------

    def resolve(self, raw: str) -> Path:
        """Absolute, symlink-free, `..`-free form of a path. A relative path means relative to workspace/."""
        path = Path(os.path.expanduser(raw))
        return (path if path.is_absolute() else self.workspace / path).resolve()

    def inside_workspace(self, path: Path) -> bool:
        return path == self.workspace or self.workspace in path.parents

    def is_protected(self, path: Path) -> bool:
        if path.name.lower().startswith(".env"):
            return True
        return any(path == p or p in path.parents for p in self.protected)

    def label(self, path: Path) -> str:
        """How a rule's `path:` glob sees a path: workspace/<relative> inside the workspace, else absolute."""
        if self.inside_workspace(path):
            rel = path.relative_to(self.workspace).as_posix()
            return "workspace/" + ("" if rel == "." else rel)
        return path.as_posix()

    def tool_paths(self, tool: str, tool_input: dict) -> list[Path]:
        """The paths a file tool touches. Glob/Grep without a path work in the workspace itself."""
        raws = [str(tool_input[k]) for k in PATH_KEYS if tool_input.get(k)]
        if tool in ("Glob", "Grep") and not raws:
            raws = ["."]
        if tool == "Glob" and tool_input.get("pattern"):
            # A pattern such as ../data/*.db reaches outside the folder it is run in.
            prefix = re.split(r"[*?\[{]", str(tool_input["pattern"]), maxsplit=1)[0]
            if prefix:
                base = Path(raws[0]) if raws else Path(".")
                raws.append(str(base / prefix))
        return [self.resolve(r) for r in raws]

    # --- hard invariants -----------------------------------------------------------

    def _invariants(self, tool: str, tool_input: dict) -> Decision | None:
        if tool == "Bash":
            return self._bash_invariants(str(tool_input.get("command") or ""))
        paths = self.tool_paths(tool, tool_input)
        if tool in WRITE_TOOLS:
            if not paths:
                return Decision("deny", "invariant:write-outside-workspace", "A write needs a file path inside the workspace.")
            for path in paths:
                if not self.inside_workspace(path):
                    return Decision(
                        "deny", "invariant:write-outside-workspace",
                        f"Writing outside the workspace is never allowed ({path.as_posix()}).",
                    )
        for path in paths:
            if self.is_protected(path):
                return Decision(
                    "deny", "invariant:protected-path",
                    f"{path.name or path.as_posix()} is protected (.env files, data/, config/ and credentials are never read).",
                )
        return None

    def _bash_invariants(self, command: str) -> Decision | None:
        try:
            lexer = shlex.shlex(command, posix=True, punctuation_chars=True)
            lexer.whitespace_split = True
            tokens = list(lexer)
        except ValueError:  # unbalanced quotes: fall back to plain words; the rules still apply
            tokens = command.split()
        targets, expecting_target, in_tee = [], False, False
        for tok in tokens:
            if expecting_target:
                expecting_target = False
                if not tok.startswith("&") and tok not in SHELL_OPERATORS and tok not in NULL_TARGETS:
                    targets.append(tok)
                continue
            if re.fullmatch(r"\d*>>?|&>>?|>\|", tok):  # > >> 2> &> : the next word is a file
                expecting_target = True
            elif tok in SHELL_OPERATORS:
                in_tee = False
            elif tok == "tee":
                in_tee = True
            elif in_tee and not tok.startswith("-") and tok not in NULL_TARGETS:
                targets.append(tok)
        for tok in targets:
            if not self.inside_workspace(self.resolve(tok)):
                return Decision(
                    "deny", "invariant:write-outside-workspace",
                    f"Redirecting output outside the workspace is never allowed ({tok}).",
                )
        for tok in tokens:
            if tok in SHELL_OPERATORS or re.fullmatch(r"[<>&|;()]+|\d*[<>]+", tok):
                continue
            for word in {tok, tok.split("=", 1)[-1]}:  # also the value of --flag=value
                looks_like_path = (
                    "/" in word or "\\" in word or word.startswith(("~", "."))
                    or Path(word).name.lower().startswith(".env")
                )
                if looks_like_path and self.is_protected(self.resolve(word)):
                    return Decision(
                        "deny", "invariant:protected-path",
                        f"{word} is protected (.env files, data/, config/ and credentials are never read).",
                    )
        return None

    # --- rules ----------------------------------------------------------------------

    def _matches(self, rule: Rule, tool: str, tool_input: dict, lane: str) -> bool:
        if not any(fnmatch.fnmatchcase(tool, alt.strip()) for alt in rule.tool.split("|")):
            return False
        if rule.lanes and lane not in rule.lanes:
            return False
        if rule.command and not (isinstance(tool_input.get("command"), str) and rule.command.search(tool_input["command"])):
            return False
        if rule.url and not (isinstance(tool_input.get("url"), str) and rule.url.search(tool_input["url"])):
            return False
        if rule.path:
            paths = self.tool_paths(tool, tool_input)
            if not paths or not all(fnmatch.fnmatchcase(self.label(p), rule.path) for p in paths):
                return False
        return True

    def evaluate(self, tool: str, tool_input: dict, lane: str = "chat") -> Decision:
        if tool.startswith(HARNESS_PREFIX):
            return Decision("allow", "invariant:harness-tools")
        if (found := self._invariants(tool, tool_input)) is not None:
            return found
        for wanted in ("deny", "other"):  # every deny rule is tried before any allow / ask rule
            for rule in self.rules:
                if (rule.action == "deny") == (wanted == "deny") and self._matches(rule, tool, tool_input, lane):
                    return Decision(rule.action, rule.id, rule.reason)
        return Decision(self.default, "default", "")


def load_policy(settings: Settings) -> Policy:
    """Read config/policy.yaml. Raises PolicyError if it is missing or invalid."""
    path = settings.policy_path
    if not path.is_file():
        raise PolicyError(f"{path} not found, so no tool call can be judged")
    try:
        data = yaml.safe_load(path.read_text(encoding="utf-8"))
    except yaml.YAMLError as exc:
        raise PolicyError(f"{path} is not valid YAML: {exc}") from None
    default, background_ask, rules = parse_rules(data if data is not None else {})
    return Policy(settings, default, background_ask, rules)
