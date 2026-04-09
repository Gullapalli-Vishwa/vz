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
        print("DEBUG: SQLTester.__init__ called")
        self.settings = settings
        self.db_path = os.path.join(settings.path, 'kb.duckdb')
        print(f"DEBUG: db_path = {os.path.abspath(self.db_path)}")
        self.conn = duckdb.connect(self.db_path)
        print("DEBUG: DuckDB connection established")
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
        if not (self.settings.recursion_enabled or self.settings.pi_enabled):
            sql = self._program_to_sql(prog)
            if sql is None:
                pos_bits = bitarray(self.num_pos)
                pos_bits.setall(0)
                return frozenbitarray(pos_bits), False

            print("DEBUG SQL:", sql)
            head_args = [f'arg{i}' for i in range(len(self.settings.head_literal.arguments))]
            join_cond_pos = ' AND '.join(f"pos_ex.arg{i} = prog.arg{i}" for i in range(len(head_args)))
            join_cond_neg = ' AND '.join(f"neg_ex.arg{i} = prog.arg{i}" for i in range(len(head_args)))

            query_pos = f"""
                SELECT DISTINCT pos_ex.id
                FROM pos_ex
                INNER JOIN ({sql}) AS prog ON {join_cond_pos}
            """
            covered_ids = [row[0] for row in self.conn.execute(query_pos).fetchall()]

            pos_bits = bitarray(self.num_pos)
            pos_bits.setall(0)
            for idx in covered_ids:
                pos_bits[idx] = 1
            pos_covered = frozenbitarray(pos_bits)

            inconsistent = False
            if self.num_neg > 0:
                query_neg = f"""
                    SELECT 1
                    FROM neg_ex
                    INNER JOIN ({sql}) AS prog ON {join_cond_neg}
                    LIMIT 1
                """
                inconsistent = self.conn.execute(query_neg).fetchone() is not None

            self.cached_pos_covered[hash(prog)] = pos_covered
            return pos_covered, inconsistent
        else:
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
        """
        Translate a Popper program into a SQL query using proper JOIN ... ON syntax.
        """
        if not prog:
            return None

        head_pred = self.settings.head_literal.predicate
        head_arity = len(self.settings.head_literal.arguments)
        subqueries = []

        for rule in prog:
            head, body = rule
            if head.predicate != head_pred:
                continue

            # Convert frozenset to list for ordered processing
            body_list = list(body)
            if not body_list:
                continue  # no body literals, rule cannot be satisfied (no facts in Popper)

            tables = []
            join_clauses = []
            var_to_col = {}

            # First literal
            first_lit = body_list[0]
            first_pred = first_lit.predicate
            tables.append(f"{first_pred} AS t0")
            for i, var in enumerate(first_lit.arguments):
                var_to_col[var] = f"t0.arg{i}"

            # Subsequent literals
            for idx, lit in enumerate(body_list[1:], start=1):
                pred = lit.predicate
                alias = f"t{idx}"
                on_conditions = []
                for i, var in enumerate(lit.arguments):
                    if var in var_to_col:
                        on_conditions.append(f"{var_to_col[var]} = {alias}.arg{i}")
                    else:
                        var_to_col[var] = f"{alias}.arg{i}"
                if on_conditions:
                    join_clauses.append(f"JOIN {pred} AS {alias} ON " + " AND ".join(on_conditions))
                else:
                    join_clauses.append(f"CROSS JOIN {pred} AS {alias}")

            # Build FROM clause
            from_clause = tables[0]
            if join_clauses:
                from_clause += " " + " ".join(join_clauses)

            # Project head variables
            proj_cols = []
            for var in range(head_arity):
                if var not in var_to_col:
                    # Head variable unbound → rule invalid for SQL
                    return None
                proj_cols.append(f"{var_to_col[var]} AS arg{var}")

            subquery = f"SELECT DISTINCT {', '.join(proj_cols)} FROM {from_clause}"
            subqueries.append(subquery)

        if not subqueries:
            return None
        if len(subqueries) == 1:
            return subqueries[0]
        return " UNION ".join(subqueries)
