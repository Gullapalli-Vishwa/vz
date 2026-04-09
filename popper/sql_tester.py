#!/usr/bin/env python3
"""
Standalone SQL Tester for Popper ILP with Persistent Database

Usage:
    popper ... --tester "python sql_tester.py" --tester-args "--bk bk.pl --db popper.db"

First run creates popper.db from bk.pl and exs.pl.
Subsequent runs reuse the existing database (unless --rebuild is given).
"""

import argparse
import os
import re
import sys
import time
from collections import defaultdict
from pathlib import Path

import duckdb

# ----------------------------------------------------------------------
# 1. Prolog Fact Parser
# ----------------------------------------------------------------------
def parse_prolog_facts(file_path: str) -> dict[str, list[tuple]]:
    """Parse ground facts from a Prolog file."""
    facts = defaultdict(list)
    fact_pattern = re.compile(r"^(\w+)\(([^)]+)\)\.\s*$")

    with open(file_path, "r") as f:
        for line in f:
            line = line.strip()
            if not line or line.startswith("%"):
                continue
            m = fact_pattern.match(line)
            if m:
                pred, args_str = m.groups()
                args = tuple(a.strip() for a in args_str.split(","))
                facts[pred].append(args)
    return dict(facts)


# ----------------------------------------------------------------------
# 2. Database Builder (with persistence)
# ----------------------------------------------------------------------
def build_database(bk_file: str, exs_file: str, db_path: str, rebuild: bool = False):
    """
    Connect to DuckDB. If rebuild=True or db_path doesn't exist, drop all tables
    and rebuild from bk_file.
    Returns: (connection, pos_examples, neg_examples)
    """
    # Determine if we need to rebuild
    db_exists = os.path.exists(db_path) and db_path != ":memory:"
    do_rebuild = rebuild or not db_exists

    con = duckdb.connect(db_path)
    con.execute("PRAGMA enable_optimizer=1;")

    if do_rebuild:
        print(f"[SQL Tester] Building database from {bk_file}...", file=sys.stderr)

        # Drop all existing tables (clean slate)
        tables = con.execute("SHOW TABLES").fetchall()
        for (table_name,) in tables:
            con.execute(f"DROP TABLE IF EXISTS {table_name}")

        # Parse BK and create tables
        bk_facts = parse_prolog_facts(bk_file)
        for pred, rows in bk_facts.items():
            if not rows:
                continue
            arity = len(rows[0])
            columns = ", ".join(f"arg{i+1} TEXT" for i in range(arity))
            con.execute(f"CREATE TABLE {pred} ({columns});")

            placeholders = ", ".join(["?"] * arity)
            con.executemany(f"INSERT INTO {pred} VALUES ({placeholders})", rows)

            # Index all columns for fast joins
            for i in range(1, arity + 1):
                con.execute(f"CREATE INDEX IF NOT EXISTS idx_{pred}_arg{i} ON {pred}(arg{i});")

        print(f"[SQL Tester] Database saved to {db_path}", file=sys.stderr)
    else:
        print(f"[SQL Tester] Using existing database {db_path}", file=sys.stderr)

    # Parse examples (always fresh from exs_file)
    exs_facts = parse_prolog_facts(exs_file)
    pos_examples = set()
    neg_examples = set()
    for polarity, examples in exs_facts.items():
        if polarity == "pos":
            pos_examples.update(examples)
        elif polarity == "neg":
            neg_examples.update(examples)

    return con, pos_examples, neg_examples


# ----------------------------------------------------------------------
# 3. Hypothesis Parser with Variable Tracking
# ----------------------------------------------------------------------
def parse_hypothesis(hyp_file: str) -> list[dict]:
    """Parse hypothesis file into structured clauses."""
    clauses = []
    clause_pattern = re.compile(r"^(\w+)\(([^)]+)\)\s*:-\s*(.+)\.$")
    literal_pattern = re.compile(r"(\w+)\(([^)]+)\)")

    with open(hyp_file, "r") as f:
        for line in f:
            line = line.strip()
            if not line:
                continue
            m = clause_pattern.match(line)
            if not m:
                continue
            head_pred, head_args_str, body_str = m.groups()
            head_args = [a.strip() for a in head_args_str.split(",")]

            body_literals = []
            for lit_match in literal_pattern.finditer(body_str):
                lit_pred = lit_match.group(1)
                lit_args = [a.strip() for a in lit_match.group(2).split(",")]
                body_literals.append((lit_pred, lit_args))

            clauses.append({
                "head": (head_pred, head_args),
                "body": body_literals
            })
    return clauses


# ----------------------------------------------------------------------
# 4. SQL Query Generator (with proper JOINs)
# ----------------------------------------------------------------------
def clause_to_sql(head: tuple[str, list[str]], body: list[tuple[str, list[str]]]) -> str:
    """Convert a Datalog clause to an optimized SQL query."""
    if not body:
        return f"SELECT * FROM {head[0]}"

    from_clause = f"FROM {body[0][0]} AS t0"
    joins = []
    join_conditions = []

    var_map = defaultdict(list)
    for i, (pred, args) in enumerate(body):
        alias = f"t{i}"
        for col_idx, var in enumerate(args, start=1):
            var_map[var].append((alias, f"arg{col_idx}"))

    for i in range(1, len(body)):
        alias = f"t{i}"
        prev_aliases = [f"t{j}" for j in range(i)]
        pred, args = body[i]
        for col_idx, var in enumerate(args, start=1):
            col = f"arg{col_idx}"
            for prev_alias, prev_col in var_map.get(var, []):
                if prev_alias in prev_aliases:
                    join_conditions.append(f"{prev_alias}.{prev_col} = {alias}.{col}")
                    break
            else:
                continue
            break
        joins.append(f"JOIN {pred} AS {alias}")

    where_clause = ""
    if join_conditions:
        where_clause = "WHERE " + " AND ".join(join_conditions)

    head_pred, head_vars = head
    select_cols = []
    for var in head_vars:
        if var in var_map:
            alias, col = var_map[var][0]
            select_cols.append(f"{alias}.{col} AS {var}")
        else:
            select_cols.append(f"NULL AS {var}")

    sql = f"""
        SELECT DISTINCT {', '.join(select_cols)}
        {from_clause}
        {' '.join(joins)}
        {where_clause}
    """
    return sql.strip()


# ----------------------------------------------------------------------
# 5. Accuracy Evaluation
# ----------------------------------------------------------------------
def evaluate_hypothesis(con: duckdb.DuckDBPyConnection,
                        clause: dict,
                        pos_examples: set,
                        neg_examples: set) -> float:
    """Run SQL and compute accuracy."""
    sql = clause_to_sql(clause["head"], clause["body"])
    try:
        result = con.execute(sql).fetchall()
        predicted = {tuple(map(str, row)) for row in result}
    except Exception as e:
        print(f"SQL Error: {e}", file=sys.stderr)
        return 0.0

    tp = len(predicted & pos_examples)
    fp = len(predicted - pos_examples)

    if tp + fp == 0:
        return 0.0
    return tp / (tp + fp)


# ----------------------------------------------------------------------
# 6. Main
# ----------------------------------------------------------------------
def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--hypothesis", required=True, help="Hypothesis file from Popper")
    parser.add_argument("--exs-file", required=True, help="Examples file (.pl)")
    parser.add_argument("--bk", required=True, help="Background knowledge file (.pl)")
    parser.add_argument("--db", default="popper.db", help="DuckDB database path (default: popper.db)")
    parser.add_argument("--rebuild", action="store_true", help="Force rebuild of the database")
    args = parser.parse_args()

    # Build or reuse database
    con, pos, neg = build_database(args.bk, args.exs_file, args.db, args.rebuild)

    # Parse hypothesis
    clauses = parse_hypothesis(args.hypothesis)
    if not clauses:
        print("0.0")
        sys.exit(0)

    clause = clauses[0]

    start = time.perf_counter()
    accuracy = evaluate_hypothesis(con, clause, pos, neg)
    elapsed = time.perf_counter() - start

    print(f"{accuracy:.6f}")
    print(f"[SQL eval took {elapsed:.4f}s]", file=sys.stderr)

    con.close()
    sys.exit(0)


if __name__ == "__main__":
    main()
