import os
import re
import duckdb
from collections import defaultdict
from bitarray import bitarray, frozenbitarray
from .util import format_literal, order_prog, prog_is_recursive, rule_is_recursive, calc_prog_size

class SQLTester:
    """
    DuckDB-based tester for Popper.
    Converts background knowledge and examples to persistent SQL tables,
    then evaluates candidate programs using SQL queries.
    """
    def __init__(self, settings):
        self.settings = settings
        self.db_path = os.path.join(settings.kbpath, 'kb.duckdb')
        self.conn = duckdb.connect(self.db_path)

        # Load data into tables
        self._load_data()
        self.num_pos = self._count_pos()
        self.num_neg = self._count_neg()

        # Caches (mimic Tester)
        self.cached_pos_covered = {}
        self.cached_inconsistent = {}
        self.pos_examples_ = bitarray(self.num_pos)
        self.pos_examples_.setall(1)

    def _load_data(self):
        """Parse BK and examples, create DuckDB tables."""
        # Drop existing tables for a clean state
        self.conn.execute("DROP TABLE IF EXISTS pos_ex")
        self.conn.execute("DROP TABLE IF EXISTS neg_ex")
        # Drop BK tables – we'll recreate them
        # A robust implementation would read predicate names from bias file.
        # Here we infer from BK file.

        # Parse background knowledge
        facts = self._parse_prolog_facts(self.settings.bk_file)
        for pred, rows in facts.items():
            if not rows:
                continue
            arity = len(rows[0])
            cols = ', '.join(f'arg{i} TEXT' for i in range(arity))
            self.conn.execute(f"CREATE TABLE IF NOT EXISTS {pred} ({cols})")
            placeholders = ', '.join(['?'] * arity)
            self.conn.executemany(f"INSERT INTO {pred} VALUES ({placeholders})", rows)

        # Parse examples
        pos_ex, neg_ex = self._parse_examples(self.settings.ex_file)
        head_arity = len(self.settings.head_literal.arguments)
        # Positive examples table
        pos_cols = 'id INTEGER, ' + ', '.join(f'arg{i} TEXT' for i in range(head_arity))
        self.conn.execute(f"CREATE TABLE pos_ex ({pos_cols})")
        for i, args in enumerate(pos_ex):
            self.conn.execute(f"INSERT INTO pos_ex VALUES ({i}, " +
                              ', '.join(f"'{a}'" for a in args) + ")")
        # Negative examples table
        neg_cols = 'id INTEGER, ' + ', '.join(f'arg{i} TEXT' for i in range(head_arity))
        self.conn.execute(f"CREATE TABLE neg_ex ({neg_cols})")
        for i, args in enumerate(neg_ex):
            self.conn.execute(f"INSERT INTO neg_ex VALUES ({i}, " +
                              ', '.join(f"'{a}'" for a in args) + ")")

    def _parse_prolog_facts(self, filepath):
        """Simple parser for Prolog facts (predicate(args).)."""
        facts = defaultdict(list)
        with open(filepath, 'r') as f:
            for line in f:
                line = line.strip()
                if not line or line.startswith('%'):
                    continue
                m = re.match(r'(\w+)\(([^)]+)\)\.', line)
                if m:
                    pred = m.group(1)
                    args = [a.strip().strip("'") for a in m.group(2).split(',')]
                    facts[pred].append(args)
        return facts

    def _parse_examples(self, filepath):
        """Extract pos(...) and neg(...) lines."""
        pos_ex, neg_ex = [], []
        with open(filepath, 'r') as f:
            for line in f:
                line = line.strip()
                if line.startswith('pos('):
                    m = re.match(r'pos\((\w+)\(([^)]+)\)\)\.', line)
                    if m:
                        args = [a.strip().strip("'") for a in m.group(2).split(',')]
                        pos_ex.append(args)
                elif line.startswith('neg('):
                    m = re.match(r'neg\((\w+)\(([^)]+)\)\)\.', line)
                    if m:
                        args = [a.strip().strip("'") for a in m.group(2).split(',')]
                        neg_ex.append(args)
        return pos_ex, neg_ex

    def _count_pos(self):
        return self.conn.execute("SELECT COUNT(*) FROM pos_ex").fetchone()[0]

    def _count_neg(self):
        return self.conn.execute("SELECT COUNT(*) FROM neg_ex").fetchone()[0]

    def test_prog(self, prog):
        """
        Evaluate a program (set of rules) on positive examples.
        Returns: (pos_covered_bitarray, inconsistent_flag)
        """
        if not (self.settings.recursion_enabled or self.settings.pi_enabled):
            sql = self._program_to_sql(prog)
            if sql is None:
                # Empty program covers nothing
                pos_bits = bitarray(self.num_pos)
                pos_bits.setall(0)
                return frozenbitarray(pos_bits), False

            head_args = [f'arg{i}' for i in range(len(self.settings.head_literal.arguments))]
            join_cond = ' AND '.join(f"pos_ex.arg{i} = prog.arg{i}" for i in range(len(head_args)))
            query = f"""
                SELECT DISTINCT pos_ex.id
                FROM pos_ex
                INNER JOIN ({sql}) AS prog ON {join_cond}
            """
            covered_ids = [row[0] for row in self.conn.execute(query).fetchall()]

            pos_bits = bitarray(self.num_pos)
            pos_bits.setall(0)
            for idx in covered_ids:
                pos_bits[idx] = 1
            pos_covered = frozenbitarray(pos_bits)

            # Check inconsistency: does it cover any negative?
            inconsistent = False
            if self.num_neg > 0:
                neg_query = f"""
                    SELECT 1
                    FROM neg_ex
                    INNER JOIN ({sql}) AS prog ON {join_cond}
                    LIMIT 1
                """
                inconsistent = self.conn.execute(neg_query).fetchone() is not None

            self.cached_pos_covered[hash(prog)] = pos_covered
            return pos_covered, inconsistent
        else:
            # Recursion/PI not implemented in this benchmark version.
            # For a fair comparison, you may fall back to Prolog here.
            raise NotImplementedError("SQL tester does not support recursion/PI")

    def test_prog_noisy(self, prog, prog_size):
        """Noisy version (simplified)."""
        pos_covered, inconsistent = self.test_prog(prog)
        # For noisy mode we need neg_covered; we can compute it similarly.
        neg_covered = None
        if self.num_neg > 0:
            sql = self._program_to_sql(prog)
            if sql:
                head_args = [f'arg{i}' for i in range(len(self.settings.head_literal.arguments))]
                join_cond = ' AND '.join(f"neg_ex.arg{i} = prog.arg{i}" for i in range(len(head_args)))
                neg_query = f"""
                    SELECT DISTINCT neg_ex.id
                    FROM neg_ex
                    INNER JOIN ({sql}) AS prog ON {join_cond}
                """
                neg_ids = [row[0] for row in self.conn.execute(neg_query).fetchall()]
                neg_bits = bitarray(self.num_neg)
                neg_bits.setall(0)
                for idx in neg_ids:
                    neg_bits[idx] = 1
                neg_covered = frozenbitarray(neg_bits)
            else:
                neg_bits = bitarray(self.num_neg)
                neg_bits.setall(0)
                neg_covered = frozenbitarray(neg_bits)
        skipped = False
        skip_early_neg = False
        return pos_covered, neg_covered, inconsistent, skipped, skip_early_neg

    def test_prog_all_(self, prog):
        """Return pos_covered and neg_covered as lists of indices."""
        pos_covered, _ = self.test_prog(prog)
        pos_ids = [i for i, val in enumerate(pos_covered) if val]
        neg_ids = []
        if self.num_neg > 0:
            sql = self._program_to_sql(prog)
            if sql:
                head_args = [f'arg{i}' for i in range(len(self.settings.head_literal.arguments))]
                join_cond = ' AND '.join(f"neg_ex.arg{i} = prog.arg{i}" for i in range(len(head_args)))
                neg_query = f"""
                    SELECT DISTINCT neg_ex.id
                    FROM neg_ex
                    INNER JOIN ({sql}) AS prog ON {join_cond}
                """
                neg_ids = [row[0] for row in self.conn.execute(neg_query).fetchall()]
        return pos_ids, neg_ids

    def get_pos_covered(self, prog):
        """Return bitarray of covered positives (cached)."""
        k = hash(prog)
        if k in self.cached_pos_covered:
            return self.cached_pos_covered[k]
        pos_covered, _ = self.test_prog(prog)
        self.cached_pos_covered[k] = pos_covered
        return pos_covered

    def is_sat(self, prog):
        """Check if program covers at least min_coverage examples."""
        pos_covered, _ = self.test_prog(prog)
        return pos_covered.count(1) >= self.settings.min_coverage

    def is_body_sat(self, body):
        """Check if body is satisfiable."""
        # This is used in explanation; we approximate by checking if there is any tuple.
        # Not fully implemented for SQL, but we can return True to avoid breaking.
        return True

    def is_literal_redundant(self, body, literal):
        # Not needed for basic non-recursive benchmarks.
        return False

    def is_neg_reducible(self, body, literal):
        return False

    def has_redundant_literal(self, prog):
        return False

    def find_pointless_relations(self):
        # Not implemented; return empty set.
        return set()

    def test_prog_inconsistent(self, prog):
        _, inconsistent = self.test_prog(prog)
        return inconsistent

    def is_non_functional(self, prog):
        return False

    def janus_clear_cache(self):
        pass  # No cache to clear

    def _program_to_sql(self, prog):
        """Translate a set of rules to a single SQL query (UNION of subqueries)."""
        if not prog:
            return None
        head_pred = self.settings.head_literal.predicate
        head_vars = [f'V{i}' for i in self.settings.head_literal.arguments]
        subqueries = []
        for rule in prog:
            head, body = rule
            if head.predicate != head_pred:
                continue
            tables = []
            joins = []
            var_map = {}
            for lit in body:
                pred = lit.predicate
                arity = len(lit.arguments)
                alias = f"t{len(tables)}"
                tables.append(f"{pred} AS {alias}")
                for i, arg in enumerate(lit.arguments):
                    col = f"{alias}.arg{i}"
                    if arg in var_map:
                        prev_tbl, prev_col = var_map[arg]
                        joins.append(f"{prev_tbl}.{prev_col} = {col}")
                    else:
                        var_map[arg] = (alias, f"arg{i}")
            proj = []
            for var in head_vars:
                if var in var_map:
                    tbl, col = var_map[var]
                    proj.append(f"{tbl}.{col} AS {var}")
                else:
                    return None  # unbound variable in head
            from_clause = tables[0]
            if len(tables) > 1:
                from_clause += " " + " ".join(f"JOIN {t}" for t in tables[1:])
            if joins:
                from_clause += " ON " + " AND ".join(joins)
            subquery = f"SELECT DISTINCT {', '.join(proj)} FROM {from_clause}"
            subqueries.append(subquery)
        if not subqueries:
            return None
        if len(subqueries) == 1:
            return subqueries[0]
        return " UNION ".join(subqueries)
