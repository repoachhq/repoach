"""Growth bound on the forge closure readers' instrumented character reads.

SP-RECORDER-REDACTS-BY-CLASS C15; ``_CountedStr`` names the reads that are counted.
"""

from __future__ import annotations

from collections.abc import Callable, Iterator
from typing import SupportsIndex

import pytest

from repoach.forge import closure


class _CountedStr(str):
    """Count characters read through the instrumented string operations.

    ``__getitem__`` counts indexing and slicing, while ``__iter__``, ``find``, ``rfind`` and
    ``count`` count their reads. Reads through ``re``, ``in``, ``startswith`` or ``split`` are
    invisible, as are operations on the plain ``str`` returned by a slice.
    """

    ops: int

    def __new__(cls, value: str) -> _CountedStr:
        obj = super().__new__(cls, value)
        obj.ops = 0
        return obj

    def __getitem__(self, key: SupportsIndex | slice) -> str:
        if isinstance(key, slice):
            self.ops += len(range(*key.indices(len(self))))
        else:
            self.ops += 1
        return super().__getitem__(key)

    def __iter__(self) -> Iterator[str]:
        for char in super().__iter__():
            self.ops += 1
            yield char

    def find(
        self, sub: str, start: SupportsIndex | None = None, end: SupportsIndex | None = None
    ) -> int:
        lo, hi, _ = slice(start, end).indices(len(self))
        pos = super().find(sub, lo, hi)
        self.ops += (pos - lo + len(sub)) if pos != -1 else max(0, hi - lo)
        return pos

    def rfind(
        self, sub: str, start: SupportsIndex | None = None, end: SupportsIndex | None = None
    ) -> int:
        lo, hi, _ = slice(start, end).indices(len(self))
        pos = super().rfind(sub, lo, hi)
        self.ops += (hi - pos) if pos != -1 else max(0, hi - lo)
        return pos

    def count(
        self, sub: str, start: SupportsIndex | None = None, end: SupportsIndex | None = None
    ) -> int:
        lo, hi, _ = slice(start, end).indices(len(self))
        self.ops += max(0, hi - lo)
        return super().count(sub, lo, hi)


_LINEARITY_BOUND = 8.0


def _urls(n: int) -> str:
    return " ".join(f"http://a{i}.b{i}.io/x/y" for i in range(n))


def _diff(n: int) -> str:
    return ("+" + "x.y.z 1.2.3 a.b.c.io " * 20) * n


def _ipv4(n: int) -> str:
    return " ".join("version = 1.2.3.4/x" for _ in range(n))


def _ipv6(n: int) -> str:
    return " ".join("http://[2001:db8::1]/x" for _ in range(n))


def _ops_ratio(reader: Callable[[str], object], make: Callable[[int], str], n: int = 200) -> float:
    """Instrumented character-read growth ratio between inputs of size ``n`` and ``4n``.

    The size-``n`` run must count at least ``n`` operations, one per repeated unit of the input,
    so a handful of instrumented reads cannot stand for a measurement of the reader.
    """
    counts = []
    for size in (n, 4 * n):
        closure._url_userinfo_spans.cache_clear()
        closure._userinfo_begins.cache_clear()
        sample = _CountedStr(make(size))
        reader(sample)
        counts.append(sample.ops)
    assert counts[0] >= n, (counts[0], n)
    return counts[1] / counts[0]


def _judge(text: str) -> object:
    return closure.judge(text, closure.Known(()))


def test_the_readers_are_linear_in_the_text() -> None:
    """C15 (0.20, 0.35): bounded read growth; 5 000 URLs and a 1 MB diff judge correctly.

    From ``n`` to ``4n``, the character reads of the host readers that ``_CountedStr``
    instruments grow by less than ``_LINEARITY_BOUND``. Uncounted reads are not bounded.
    """
    none = closure.Known(())

    def public_urls(n: int) -> str:
        return " ".join(f"https://example.com/a{i}/b" for i in range(n))

    for label, reader, make in (
        ("hosts(urls)", closure.hosts, _urls),
        ("judge(urls)", _judge, _urls),
        ("judge(public)", _judge, public_urls),
        ("hosts(diff)", closure.hosts, _diff),
        ("judge(diff)", _judge, _diff),
        ("hosts(ipv4)", closure.hosts, _ipv4),
        ("pub(ipv6)", closure.public_addresses, _ipv6),
    ):
        ratio = _ops_ratio(reader, make)
        assert ratio < _LINEARITY_BOUND, (label, ratio)
    many = _urls(5000)
    assert len(closure.hosts(many)) == 5000
    assert closure.judge(many, none) == closure.Refusal("unknown host")
    diff = _diff(5000)
    assert closure.hosts(diff) == [] and closure.judge(diff, none) is None
    for text, expected in (
        ("1://acme.zz", []),
        ("x+y-z.q://acme.zz", ["acme.zz"]),
        ("a ://acme.zz", []),
        ("://acme.zz", []),
        ("+.-://acme.zz", []),
        ("é://acme.zz", []),
        ("svn+ssh://acme.zz", ["acme.zz"]),
        ("a@acme.zz", ["acme.zz"]),
        ("=@acme.zz", []),
        ("x //8.8.8.8/y", ["8.8.8.8"]),
        ("x /8.8.8.8/y", []),
        ("version 8.8.8.8:80", []),
        ("Version: 8.8.8.8:80", []),
        ("Version:8.8.8.8:80", []),
        ("aversion=8.8.8.8:80", []),
        ("versio 8.8.8.8:80", ["8.8.8.8"]),
        ("pkg  >=\t 8.8.8.8:80", []),
        ("8.8.8.8:80", ["8.8.8.8"]),
    ):
        assert [h.host for h in closure.hosts(text)] == expected, text
    assert closure._scheme_before("http", 4) and not closure._scheme_before("1", 1)
    for text, expected in (
        ("a+://acme.zz", ["acme.zz"]),
        ("s3://bucket.kvncloud.io/x", ["bucket.kvncloud.io"]),
        ("s3://acme.zz", ["acme.zz"]),
        ("h2c://acme.zz", ["acme.zz"]),
        ("x9://acme.zz", ["acme.zz"]),
        ("/8.8.8.8/x", []),
        ("== 8.8.8.8:80", []),
        ("//[fd00::1]/x", ["[fd00::1]"]),
        ("//8.8.8.8/x", ["8.8.8.8"]),
    ):
        assert [h.host for h in closure.hosts(text)] == expected, text
    assert closure.public_addresses("//[2a00:1450:4001::1]/x") == []
    assert closure.public_addresses("[2a00:1450:4001::1]/x") == ["[2a00:1450:4001::1]"]
    assert closure.Host("h.io", False, 0, 4).literal is False
    assert not closure._scheme_before("", 0) and closure._scheme_before("x", 1)


def test_a_quadratic_prefix_copying_reader_fails_the_linearity_bound(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """C15 (0.35, AC10): a prefix-copying quadratic ``_led`` or ``_version_context`` exceeds the 4n bound.

    The ``_led`` mutant is also measured through ``judge``, which proves that its measurement
    sees the reads of the readers it calls.
    """
    real_led, real_vc = closure._led, closure._version_context

    def quad_led(text: str, start: int) -> bool:
        _ = text[:start]
        return real_led(text, start)

    def quad_vc(text: str, start: int, end: int) -> bool:
        _ = text[:start]
        return real_vc(text, start, end)

    with monkeypatch.context() as patch:
        patch.setattr(closure, "_led", quad_led)
        assert _ops_ratio(closure.hosts, _urls) >= _LINEARITY_BOUND
        assert _ops_ratio(closure.public_addresses, _ipv6) >= _LINEARITY_BOUND
        assert _ops_ratio(_judge, _urls) >= _LINEARITY_BOUND
    with monkeypatch.context() as patch:
        patch.setattr(closure, "_version_context", quad_vc)
        assert _ops_ratio(closure.hosts, _ipv4) >= _LINEARITY_BOUND


def _count_prefix(text: str, start: int) -> None:
    text.count("/", 0, start)


def _find_prefix(text: str, start: int) -> None:
    text.find("\0", 0, start)


def _rfind_prefix(text: str, start: int) -> None:
    text.rfind("\0", 0, start)


def _iterate_prefix(text: str, start: int) -> None:
    for _ in zip(range(start), text, strict=False):
        pass


@pytest.mark.parametrize("scan", [_count_prefix, _find_prefix, _rfind_prefix, _iterate_prefix])
def test_a_quadratic_prefix_scanning_reader_fails_the_linearity_bound(
    monkeypatch: pytest.MonkeyPatch, scan: Callable[[str, int], None]
) -> None:
    """C15 (0.35, AC10): a ``_led`` that rescans its prefix exceeds the 4n bound.

    One case per counted scan (``count``, ``find``, ``rfind``, iteration), so a method that
    stops counting its reads fails its own case. The searched NUL is absent from the input,
    which makes ``find`` and ``rfind`` read the whole prefix.
    """
    real_led = closure._led

    def quad_led(text: str, start: int) -> bool:
        scan(text, start)
        return real_led(text, start)

    monkeypatch.setattr(closure, "_led", quad_led)
    assert _ops_ratio(closure.hosts, _urls) >= _LINEARITY_BOUND
