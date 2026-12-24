"""deploy/vm/postgres/compare_clusters.py: what counts as a difference between two clusters."""
from __future__ import annotations

import importlib.util
from pathlib import Path

import pytest

_PATH = Path(__file__).resolve().parents[3] / "deploy/vm/postgres/compare_clusters.py"
_SPEC = importlib.util.spec_from_file_location("compare_clusters", _PATH)
assert _SPEC is not None and _SPEC.loader is not None
compare = importlib.util.module_from_spec(_SPEC)
_SPEC.loader.exec_module(compare)


def _check(body: str) -> str:
    return compare.flat_conjunctions(f"    CONSTRAINT ck CHECK ({body}),")


def test_nested_ands_equal_flat_ands() -> None:
    assert _check("(((a >= 1) AND (a <= 5)) AND (b > 0))") == _check("((a >= 1) AND (a <= 5) AND (b > 0))")


@pytest.mark.parametrize(("old", "new"), [
    ("((a) OR (b)) AND (c)", "(a) OR ((b) AND (c))"),
    ("((a > 1) AND (b > 1)) OR (c > 1)", "(a > 1) AND ((b > 1) OR (c > 1))"),
    ("(NOT ((a) AND (b))) AND (c)", "(NOT (a)) AND (b) AND (c)"),
    ("(a >= 1) AND (b > 0)", "(a >= 2) AND (b > 0)"),
    ("(a = '(x) AND (y)') AND (b)", "(a = '(x AND y)') AND (b)"),
    ("(a >= 1) AND (b > 0)", "(a >= 1)"),
])
def test_any_other_change_to_a_check_differs(old: str, new: str) -> None:
    assert _check(old) != _check(new)


def test_lines_without_a_check_are_untouched() -> None:
    line = "CREATE POLICY p ON t USING (((a) AND (b)) AND (c));"
    assert compare.flat_conjunctions(line) == line


def test_differences_name_the_section_and_side() -> None:
    same = {"rows": ["public.t|2|5|7"], "schema": ["x", "y"]}
    assert compare.differences(same, dict(same)) == []
    assert compare.differences(same, {**same, "rows": ["public.t|1|5|7"]}) == [
        "rows - public.t|2|5|7", "rows + public.t|1|5|7"]
    assert compare.differences(same, {**same, "schema": ["y", "x"]}) == [
        "schema order or repetition differs"]


def test_only_the_dump_version_lines_are_dropped() -> None:
    dump = "-- Dumped from database version 18.6\n-- Dumped by pg_dump version 19.0\n\nSET a = 1;\n"
    assert compare.without_versions(dump) == ["SET a = 1;"]


def test_a_changed_password_differs_without_being_printed() -> None:
    old, new = (compare.masked_passwords(f"ALTER ROLE r WITH LOGIN PASSWORD 'SCRAM-SHA-256${salt}';")
                for salt in ("aaa", "bbb"))
    assert old != new
    assert "SCRAM" not in old + new
    assert old == compare.masked_passwords("ALTER ROLE r WITH LOGIN PASSWORD 'SCRAM-SHA-256$aaa';")


def test_the_order_tables_come_back_in_is_not_a_difference(monkeypatch: pytest.MonkeyPatch) -> None:
    def read(rows: str) -> dict[str, list[str]]:
        cluster = compare.Cluster("c", "/s")
        monkeypatch.setattr(cluster, "_run", lambda program, *_a, stdin="", **_k: rows if "md5" in stdin else "public.a\n")
        return cluster.read()

    assert compare.differences(read("a|1|2|3\nb|4|5|6\n"), read("b|4|5|6\na|1|2|3\n")) == []
    assert compare.differences(read("a|1|2|3\n"), read("a|1|2|4\n")) != []
