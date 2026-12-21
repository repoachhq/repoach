"""Scan Python function bodies for configuration values that should be named."""

from __future__ import annotations

import ast
import logging
import re
from collections.abc import Iterable, Iterator
from dataclasses import dataclass
from pathlib import Path

_log = logging.getLogger(__name__)

DEFAULT_ROOTS: tuple[str, ...] = ("src", "scripts", "agents")
_URL_RE = re.compile(r"(?:https?|wss?)://|(?:localhost|127\.0\.0\.1)(?::\d+)?", re.I)
_CREDENTIAL_RE = re.compile(r"(?:password|passwd|secret|api[_-]?key|token)", re.I)
_VALUE_KEY_RE = re.compile(
    r"(?:timeout|port|limit|quota|max(?:imum)?|min(?:imum)?|retries|backoff)", re.I
)


@dataclass(frozen=True)
class Violation:
    """One hardcoded value found in application code."""

    path: Path
    line: int
    col: int
    kind: str
    snippet: str

    def format(self) -> str:
        """Return a compact diagnostic line."""
        return f"{self.path}:{self.line}:{self.col} [{self.kind}] {self.snippet}"


def _assignment_names(node: ast.Assign | ast.AnnAssign) -> set[str]:
    targets = node.targets if isinstance(node, ast.Assign) else [node.target]
    return {target.id for target in targets if isinstance(target, ast.Name)}


def _module_constants(tree: ast.Module) -> set[str]:
    names: set[str] = set()
    for node in tree.body:
        if isinstance(node, (ast.Assign, ast.AnnAssign)):
            names.update(name for name in _assignment_names(node) if name.isupper())
    return names


def scan_file(path: Path) -> list[Violation]:
    """Return hardcoded URL, credential, and configuration literal violations."""
    if "tests" in path.parts or "test" in path.parts:
        return []
    try:
        tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
    except (OSError, SyntaxError, UnicodeError) as exc:
        _log.warning("no_hardcoded_values.parse_failed", extra={"path": str(path)})
        return [Violation(path, 1, 1, "unparseable", f"parse failed: {type(exc).__name__}: {exc}")]

    module_constants = _module_constants(tree)
    parents: dict[ast.AST, ast.AST] = {}
    for parent in ast.walk(tree):
        for child in ast.iter_child_nodes(parent):
            parents[child] = parent

    out: list[Violation] = []
    docstrings = {
        node.body[0]
        for node in ast.walk(tree)
        if isinstance(node, (ast.Module, ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef))
        and node.body
        and isinstance(node.body[0], ast.Expr)
        and isinstance(node.body[0].value, ast.Constant)
        and isinstance(node.body[0].value.value, str)
    }
    for function in (
        n for n in ast.walk(tree) if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef))
    ):
        for node in ast.walk(function):
            if node in docstrings:
                continue
            if isinstance(node, ast.Constant) and parents.get(node) in docstrings:
                continue
            if isinstance(node, ast.Assign) and node.value and node.value.__class__ is ast.Constant:
                names = _assignment_names(node)
                if names & module_constants or any(name.isupper() for name in names):
                    continue
            if (
                isinstance(node, ast.AnnAssign)
                and node.value
                and node.value.__class__ is ast.Constant
                and any(name.isupper() for name in _assignment_names(node))
            ):
                continue
            if (
                isinstance(node, ast.Constant)
                and isinstance(node.value, str)
                and _URL_RE.search(node.value)
            ):
                out.append(
                    Violation(path, node.lineno, node.col_offset + 1, "url", repr(node.value))
                )
            parent = parents.get(node)
            if isinstance(parent, (ast.Assign, ast.AnnAssign)) and parent.value is node:
                names = _assignment_names(parent)
                if (
                    names
                    and any(_CREDENTIAL_RE.search(name) for name in names)
                    and isinstance(node.value, str)
                ):
                    out.append(
                        Violation(
                            path, node.lineno, node.col_offset + 1, "credential", repr(node.value)
                        )
                    )
            if isinstance(node, ast.Call):
                for keyword in node.keywords:
                    if (
                        keyword.arg
                        and _VALUE_KEY_RE.search(keyword.arg)
                        and isinstance(keyword.value, ast.Constant)
                        and isinstance(keyword.value.value, (int, float))
                    ):
                        out.append(
                            Violation(
                                path,
                                keyword.value.lineno,
                                keyword.value.col_offset + 1,
                                "configuration",
                                f"{keyword.arg}={keyword.value.value}",
                            )
                        )
    return list(dict.fromkeys(out))


def iter_python_files(roots: Iterable[Path]) -> Iterator[Path]:
    """Yield application Python files below *roots*."""
    for root in roots:
        if root.is_dir():
            yield from sorted(root.rglob("*.py"))


def scan(roots: Iterable[Path]) -> list[Violation]:
    """Scan all application Python files below *roots*."""
    return [violation for path in iter_python_files(roots) for violation in scan_file(path)]


def summarise(violations: Iterable[Violation]) -> dict[str, int]:
    """Bucket violations by kind."""
    counts: dict[str, int] = {"total": 0, "files": 0}
    files: set[Path] = set()
    for violation in violations:
        counts[violation.kind] = counts.get(violation.kind, 0) + 1
        counts["total"] += 1
        files.add(violation.path)
    counts["files"] = len(files)
    return counts
