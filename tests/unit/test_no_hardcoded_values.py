"""Tests for the no-hardcoded-values scanner."""

from pathlib import Path

from repoach.lint.no_hardcoded_values import scan_file


def test_scanner_catches_urls_credentials_and_configuration_literals(tmp_path: Path) -> None:
    source = tmp_path / "service.py"
    source.write_text(
        '''def connect():
    """https://docs.example.invalid is documentation, not a value."""
    url = "https://internal.example.invalid/api"
    password = "default-password"
    client.open(timeout=30, port=8000, max_size=64)
''',
        encoding="utf-8",
    )

    violations = scan_file(source)

    assert {violation.kind for violation in violations} == {"url", "credential", "configuration"}
    assert len(violations) == 5


def test_scanner_allows_named_constants_and_docstrings(tmp_path: Path) -> None:
    source = tmp_path / "service.py"
    source.write_text(
        '''BASE_URL = "https://internal.example.invalid"
DEFAULT_TIMEOUT = 30

def connect():
    """Use https://docs.example.invalid and timeout=99 in this prose."""
    client.open(timeout=DEFAULT_TIMEOUT)
    return BASE_URL
''',
        encoding="utf-8",
    )

    assert scan_file(source) == []


def test_scanner_excludes_tests(tmp_path: Path) -> None:
    source = tmp_path / "tests" / "test_values.py"
    source.parent.mkdir()
    source.write_text('def test_value():\n    return "http://localhost:8000"\n', encoding="utf-8")

    assert scan_file(source) == []
