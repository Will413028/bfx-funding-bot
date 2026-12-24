"""Prove two clusters hold the same roles, schema, grants and rows (host side, stdlib only).

Both are read with the client programs of one container (the newer major), so the two dumps
differ only where the clusters do. Rows are compared as a count and an order-free sum of md5
halves of each row's text, per table. Exit 1 lists every difference.
"""

from __future__ import annotations

import argparse
import hashlib
import re
import subprocess
import sys
from collections.abc import Iterator, Mapping, Sequence
from typing import Any

DATABASE = "bfx"
_IDENTIFIER = re.compile(r"[A-Za-z0-9_./-]+")
_TOKEN = re.compile(r"'(?:[^']|'')*'|\"[^\"]*\"|[()]|[^\s()'\"]+")
_PASSWORD = re.compile(r"PASSWORD '([^']*)'")
_VERSION_LINE = re.compile(r"-- Dumped (from|by) ")
# Both settings shape the text of a row.
_SESSION = "SET extra_float_digits = 1; SET timezone = 'UTC';"
_TABLES = """
SELECT format('%I.%I', n.nspname, c.relname) FROM pg_class c JOIN pg_namespace n ON n.oid = c.relnamespace
WHERE c.relkind IN ('r', 'm') AND n.nspname !~ '^pg_' AND n.nspname <> 'information_schema' ORDER BY 1
"""
_SEQUENCES = """
SELECT format('%I.%I', schemaname, sequencename), start_value, increment_by, last_value FROM pg_sequences ORDER BY 1
"""


def table_digest_sql(tables: Sequence[str]) -> str:
    """One row per table: name, row count, two order-free sums."""
    half = "sum(('x' || substr(md5(t::text), {start}, 16))::bit(64)::bigint::numeric)"
    return " UNION ALL ".join(
        f"SELECT '{name}', count(*), {half.format(start=1)}, {half.format(start=17)} FROM {name} t"
        for name in (table.replace("'", "''") for table in tables)
    )


def _parse(tokens: Iterator[str]) -> list[Any]:
    """Nested lists, one per parenthesis pair; a quoted string is one token."""
    items: list[Any] = []
    for token in tokens:
        if token == ")":
            break
        items.append(_parse(tokens) if token == "(" else token)
    return items


def _is_conjunction(items: list[Any]) -> bool:
    """``x AND y AND z`` where every operand is one parenthesised group."""
    return (len(items) >= 3 and len(items) % 2 == 1 and set(map(str, items[1::2])) == {"AND"}
            and all(isinstance(item, list) for item in items[::2]))


def _flat(items: list[Any]) -> list[Any]:
    items = [_flat(item) if isinstance(item, list) else item for item in items]
    if not _is_conjunction(items):
        return items
    merged: list[Any] = []
    for item in items[::2]:
        merged += [*(item if _is_conjunction(item) else [item]), "AND"]
    return merged[:-1]


def flat_conjunctions(line: str) -> str:
    """``(a AND b) AND c`` as ``a AND b AND c``: a cluster keeps the grouping the constraint was
    written with, a restore stores it flat. No other parenthesis moves."""
    if " CHECK (" not in line:
        return line
    head, body = line.split(" CHECK ", 1)
    return f"{head} CHECK {_flat(_parse(iter(_TOKEN.findall(body))))}"


def without_versions(dump: str) -> list[str]:
    return [flat_conjunctions(line) for line in dump.splitlines()
            if line.strip() and not _VERSION_LINE.match(line)]


def masked_passwords(line: str) -> str:
    """The verifier as a short digest: a changed one still differs, and is never printed."""
    return _PASSWORD.sub(
        lambda found: f"PASSWORD <{hashlib.sha256(found[1].encode()).hexdigest()[:12]}>", line)


def differences(old: Mapping[str, list[str]], new: Mapping[str, list[str]]) -> list[str]:
    """Lines of each section that only one side has; an order change is a difference too."""
    found = []
    for section, left in old.items():
        right = new[section]
        if left == right:
            continue
        only_old = [f"{section} - {line}" for line in left if line not in set(right)]
        only_new = [f"{section} + {line}" for line in right if line not in set(left)]
        found += only_old + only_new or [f"{section} order or repetition differs"]
    return found


class Cluster:
    def __init__(self, container: str, host: str) -> None:
        self._prefix = ("docker", "exec", "-i", "-u", "postgres", container)
        self._connection = ("-h", host, "-U", DATABASE)

    def _run(self, program: str, *arguments: str, stdin: str = "") -> str:
        return subprocess.run(  # noqa: S603
            (*self._prefix, program, *self._connection, *arguments),
            input=stdin, capture_output=True, text=True, check=True,
        ).stdout

    def _query(self, sql: str) -> list[str]:
        return self._run("psql", "-X", "-q", "-At", "-v", "ON_ERROR_STOP=1", "-d", DATABASE,
                         stdin=f"{_SESSION}\n{sql};\n").splitlines()

    def read(self) -> dict[str, list[str]]:
        tables = self._query(_TABLES)
        return {
            "roles": [masked_passwords(line) for line in without_versions(
                self._run("pg_dumpall", "--globals-only", "--restrict-key=bfx"))],
            "schema": without_versions(self._run(
                "pg_dump", "-d", DATABASE, "--schema-only", "--create", "--no-statistics",
                "--restrict-key=bfx")),
            "sequences": self._query(_SEQUENCES),
            # A parallel append returns the tables in the order its workers finish.
            "rows": sorted(self._query(table_digest_sql(tables))),
        }


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("container", help="container whose client programs read both clusters")
    parser.add_argument("--old-host", required=True, help="socket directory of the old cluster")
    parser.add_argument("--new-host", required=True, help="socket directory of the new cluster")
    args = parser.parse_args(argv)
    for value in (args.container, args.old_host, args.new_host):
        if not _IDENTIFIER.fullmatch(value):
            parser.error("invalid container or socket directory")
    try:
        old = Cluster(args.container, args.old_host).read()
        new = Cluster(args.container, args.new_host).read()
    except subprocess.CalledProcessError as error:
        print(f"compare_failed: {error.stderr.strip()[-2000:]}", file=sys.stderr)
        return 2
    found = differences(old, new)
    for line in found[:200]:
        print(line)
    print(f"tables={len(new['rows'])} schema_lines={len(new['schema'])} differences={len(found)}")
    return 1 if found or not new["rows"] else 0


if __name__ == "__main__":
    raise SystemExit(main())
