import hashlib
import os
import re
from collections import defaultdict

import duckdb
from bitarray import bitarray, frozenbitarray


class SQLTester:
    META_TABLE = "__sql_tester_meta"
    SCHEMA_VERSION = "debug-v2"

    def __init__(self, settings):
        self.settings = settings
        self.db_path = os.path.join(settings.path, "kb.duckdb")
        self.debug = getattr(settings, "sql_debug", True)
        self.conn = duckdb.connect(self.db_path)

        self._dbg("=" * 80)
        self._dbg("SQLTester __init__")
        self._dbg(f"db_path={self.db_path}")
        self._dbg(f"bk_file={self.settings.bk_file}")
        self._dbg(f"ex_file={self.settings.ex_file}")
        self._dbg(f"head predicate={self.settings.head_literal.predicate}")
        self._dbg(f"head arguments={self.settings.head_literal.arguments}")
        self._dbg(f"recursion_enabled={self.settings.recursion_enabled}")
        self._dbg(f"pi_enabled={self.settings.pi_enabled}")

        self._load_data()
        self.num_pos = self._count_pos()
        self.num_neg = self._count_neg()

        self._dbg(f"num_pos={self.num_pos}")
        self._dbg(f"num_neg={self.num_neg}")
        self._debug_dump_tables()

        self.cached_pos_covered = {}
        self.cached_inconsistent = {}

        self.pos_examples_ = bitarray(self.num_pos)
        self.pos_examples_.setall(1)
        self._dbg("SQLTester init complete")
        self._dbg("=" * 80)

    # ------------------------------------------------------------------
    # Debug helpers
    # ------------------------------------------------------------------

    def _dbg(self, msg):
        if self.debug:
            print(f"[SQLTester] {msg}")

    def _debug_dump_tables(self):
        tables = [row[0] for row in self.conn.execute("SHOW TABLES").fetchall()]
        self._dbg(f"SHOW TABLES -> {tables}")
        for tbl in tables:
            try:
                cnt = self.conn.execute(f"SELECT COUNT(*) FROM {self._quote_ident(tbl)}").fetchone()[0]
                self._dbg(f"table={tbl} count={cnt}")
                rows = self.conn.execute(f"SELECT * FROM {self._quote_ident(tbl)} LIMIT 5").fetchall()
                self._dbg(f"sample rows from {tbl}: {rows}")
            except Exception as e:
                self._dbg(f"could not inspect table {tbl}: {e}")

    # ------------------------------------------------------------------
    # Persistent DB loading / rebuilding
    # ------------------------------------------------------------------

    def _load_data(self):
        bk_hash = self._file_hash(self.settings.bk_file)
        ex_hash = self._file_hash(self.settings.ex_file)
        head_pred = self.settings.head_literal.predicate
        head_arity = len(self.settings.head_literal.arguments)

        self._dbg("_load_data() starting")
        self._dbg(f"bk_hash={bk_hash}")
        self._dbg(f"ex_hash={ex_hash}")
        self._dbg(f"head_pred={head_pred}")
        self._dbg(f"head_arity={head_arity}")
        self._dbg(f"schema_version={self.SCHEMA_VERSION}")

        self._ensure_meta_table()

        metadata_ok = self._metadata_matches(bk_hash, ex_hash, head_pred, head_arity)
        tables_ok = self._required_tables_exist()
        self._dbg(f"metadata_ok={metadata_ok}")
        self._dbg(f"tables_ok={tables_ok}")

        if metadata_ok and tables_ok:
            self._dbg("Reusing persistent SQL tables")
            return

        self._dbg("Rebuilding persistent SQL tables from bk/ex files")
        self._rebuild_all_tables(bk_hash, ex_hash, head_pred, head_arity)

    def _ensure_meta_table(self):
        self.conn.execute(
            f"""
            CREATE TABLE IF NOT EXISTS {self.META_TABLE} (
                bk_hash TEXT,
                ex_hash TEXT,
                head_pred TEXT,
                head_arity INTEGER,
                schema_version TEXT
            )
            """
        )
        self._dbg(f"ensured meta table {self.META_TABLE}")

    def _metadata_matches(self, bk_hash, ex_hash, head_pred, head_arity):
        row = self.conn.execute(
            f"SELECT bk_hash, ex_hash, head_pred, head_arity, schema_version FROM {self.META_TABLE} LIMIT 1"
        ).fetchone()
        self._dbg(f"metadata row={row}")
        if row is None:
            return False
        expected = (bk_hash, ex_hash, head_pred, head_arity, self.SCHEMA_VERSION)
        self._dbg(f"metadata expected={expected}")
        return row == expected

    def _required_tables_exist(self):
        tables = {row[0] for row in self.conn.execute("SHOW TABLES").fetchall()}
        self._dbg(f"existing tables={sorted(tables)}")
        if "pos_ex" not in tables or "neg_ex" not in tables:
            self._dbg("missing pos_ex or neg_ex")
            return False

        facts = self._parse_prolog_facts(self.settings.bk_file)
        for pred in sorted(facts.keys()):
            if pred not in tables:
                self._dbg(f"missing BK table for predicate={pred}")
                return False
        return True

    def _rebuild_all_tables(self, bk_hash, ex_hash, head_pred, head_arity):
        tables = [row[0] for row in self.conn.execute("SHOW TABLES").fetchall()]
        self._dbg(f"dropping old tables (except meta): {tables}")
        for tbl in tables:
            if tbl != self.META_TABLE:
                self.conn.execute(f"DROP TABLE IF EXISTS {self._quote_ident(tbl)}")

        facts = self._parse_prolog_facts(self.settings.bk_file)
        self._dbg(f"parsed BK predicates={sorted(facts.keys())}")
        for pred, rows in sorted(facts.items()):
            if not rows:
                self._dbg(f"skipping empty predicate table {pred}")
                continue
            arity = len(rows[0])
            col_defs = ", ".join(f"arg{i} TEXT" for i in range(arity))
            self._dbg(f"creating BK table pred={pred} arity={arity} rows={len(rows)}")
            self._dbg(f"sample BK rows for {pred}: {rows[:5]}")
            self.conn.execute(f"CREATE TABLE {self._quote_ident(pred)} ({col_defs})")
            placeholders = ", ".join(["?"] * arity)
            self.conn.executemany(
                f"INSERT INTO {self._quote_ident(pred)} VALUES ({placeholders})",
                rows,
            )

        pos_ex, neg_ex = self._parse_examples(self.settings.ex_file)
        self._dbg(f"parsed pos examples count={len(pos_ex)}")
        self._dbg(f"parsed neg examples count={len(neg_ex)}")
        self._dbg(f"sample pos examples={pos_ex[:5]}")
        self._dbg(f"sample neg examples={neg_ex[:5]}")

        pos_cols = "id INTEGER, " + ", ".join(f"arg{i} TEXT" for i in range(head_arity))
        self.conn.execute(f"CREATE TABLE pos_ex ({pos_cols})")
        if pos_ex:
            placeholders = ", ".join(["?"] * (head_arity + 1))
            pos_rows = [[i] + list(args) for i, args in enumerate(pos_ex)]
            self._dbg(f"inserting pos_ex sample rows={pos_rows[:5]}")
            self.conn.executemany(
                f"INSERT INTO pos_ex VALUES ({placeholders})",
                pos_rows,
            )

        neg_cols = "id INTEGER, " + ", ".join(f"arg{i} TEXT" for i in range(head_arity))
        self.conn.execute(f"CREATE TABLE neg_ex ({neg_cols})")
        if neg_ex:
            placeholders = ", ".join(["?"] * (head_arity + 1))
            neg_rows = [[i] + list(args) for i, args in enumerate(neg_ex)]
            self._dbg(f"inserting neg_ex sample rows={neg_rows[:5]}")
            self.conn.executemany(
                f"INSERT INTO neg_ex VALUES ({placeholders})",
                neg_rows,
            )

        self.conn.execute(f"DELETE FROM {self.META_TABLE}")
        self.conn.execute(
            f"INSERT INTO {self.META_TABLE} VALUES (?, ?, ?, ?, ?)",
            [bk_hash, ex_hash, head_pred, head_arity, self.SCHEMA_VERSION],
        )
        self._dbg("metadata updated after rebuild")
        self._debug_dump_tables()

    # ------------------------------------------------------------------
    # Parsing
    # ------------------------------------------------------------------

    def _parse_prolog_facts(self, filepath):
        facts = defaultdict(list)
        with open(filepath, "r", encoding="utf-8") as f:
            for lineno, raw_line in enumerate(f, start=1):
                line = self._strip_comment(raw_line.strip())
                if not line:
                    continue
                m = re.match(r"^([A-Za-z_][A-Za-z0-9_]*)\((.*)\)\.$", line)
                if not m:
                    continue
                pred = m.group(1)
                args = [self._normalise_atom(x) for x in self._split_args(m.group(2))]
                facts[pred].append(args)
        self._dbg(f"_parse_prolog_facts: parsed {sum(len(v) for v in facts.values())} facts from {filepath}")
        for pred in sorted(facts.keys())[:10]:
            self._dbg(f"  pred={pred} rows={len(facts[pred])} sample={facts[pred][:3]}")
        return facts

    def _parse_examples(self, filepath):
        pos_ex, neg_ex = [], []
        with open(filepath, "r", encoding="utf-8") as f:
            for lineno, raw_line in enumerate(f, start=1):
                line = self._strip_comment(raw_line.strip())
                if not line:
                    continue

                pos_m = re.match(r"^pos\(([A-Za-z_][A-Za-z0-9_]*)\((.*)\)\)\.$", line)
                if pos_m:
                    pred = pos_m.group(1)
                    args = [self._normalise_atom(x) for x in self._split_args(pos_m.group(2))]
                    pos_ex.append(args)
                    if len(pos_ex) <= 5:
                        self._dbg(f"parsed pos line {lineno}: pred={pred} args={args}")
                    continue

                neg_m = re.match(r"^neg\(([A-Za-z_][A-Za-z0-9_]*)\((.*)\)\)\.$", line)
                if neg_m:
                    pred = neg_m.group(1)
                    args = [self._normalise_atom(x) for x in self._split_args(neg_m.group(2))]
                    neg_ex.append(args)
                    if len(neg_ex) <= 5:
                        self._dbg(f"parsed neg line {lineno}: pred={pred} args={args}")

        self._dbg(f"_parse_examples: pos={len(pos_ex)} neg={len(neg_ex)} from {filepath}")
        return pos_ex, neg_ex

    def _strip_comment(self, line):
        if not line:
            return line
        if "%" not in line:
            return line
        out = []
        in_quote = False
        for ch in line:
            if ch == "'":
                in_quote = not in_quote
                out.append(ch)
            elif ch == "%" and not in_quote:
                break
            else:
                out.append(ch)
        return "".join(out).strip()

    def _split_args(self, s):
        args = []
        current = []
        in_quote = False
        for ch in s:
            if ch == "'":
                in_quote = not in_quote
                current.append(ch)
            elif ch == "," and not in_quote:
                args.append("".join(current).strip())
                current = []
            else:
                current.append(ch)
        if current:
            args.append("".join(current).strip())
        return args

    def _normalise_atom(self, atom):
        atom = atom.strip()
        if len(atom) >= 2 and atom[0] == "'" and atom[-1] == "'":
            atom = atom[1:-1]
        return atom

    def _file_hash(self, filepath):
        h = hashlib.sha256()
        with open(filepath, "rb") as f:
            for chunk in iter(lambda: f.read(65536), b""):
                h.update(chunk)
        return h.hexdigest()

    def _quote_ident(self, ident):
        if not re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*", ident):
            raise ValueError(f"Unsafe SQL identifier: {ident}")
        return '"' + ident + '"'

    # ------------------------------------------------------------------
    # Counts
    # ------------------------------------------------------------------

    def _count_pos(self):
        return self.conn.execute("SELECT COUNT(*) FROM pos_ex").fetchone()[0]

    def _count_neg(self):
        return self.conn.execute("SELECT COUNT(*) FROM neg_ex").fetchone()[0]

    # ------------------------------------------------------------------
    # Public testing API
    # ------------------------------------------------------------------

    def test_prog(self, prog):
        if self.settings.recursion_enabled or self.settings.pi_enabled:
            raise NotImplementedError("SQL tester does not support recursion/PI")

        self._dbg("-" * 80)
        self._dbg(f"test_prog called with prog={prog}")

        cache_key = prog
        if cache_key in self.cached_pos_covered and cache_key in self.cached_inconsistent:
            self._dbg("cache hit for test_prog")
            self._dbg(f"cached pos_covered={list(self.cached_pos_covered[cache_key].search(1))}")
            self._dbg(f"cached inconsistent={self.cached_inconsistent[cache_key]}")
            return self.cached_pos_covered[cache_key], self.cached_inconsistent[cache_key]

        sql = self._program_to_sql(prog)
        self._dbg(f"generated sql={sql}")
        if sql is None:
            self._dbg("program translated to None; returning empty coverage")
            pos_bits = bitarray(self.num_pos)
            pos_bits.setall(0)
            pos_covered = frozenbitarray(pos_bits)
            inconsistent = False
            self.cached_pos_covered[cache_key] = pos_covered
            self.cached_inconsistent[cache_key] = inconsistent
            return pos_covered, inconsistent

        pos_ids = self._query_example_ids(sql, table_name="pos_ex")
        self._dbg(f"pos_ids={pos_ids}")
        pos_bits = bitarray(self.num_pos)
        pos_bits.setall(0)
        for idx in pos_ids:
            pos_bits[idx] = 1
        pos_covered = frozenbitarray(pos_bits)

        inconsistent = False
        if self.num_neg > 0 and pos_covered.any():
            inconsistent = self._has_negative_coverage(sql)
        self._dbg(f"inconsistent={inconsistent}")

        self.cached_pos_covered[cache_key] = pos_covered
        self.cached_inconsistent[cache_key] = inconsistent
        return pos_covered, inconsistent

    def test_prog_noisy(self, prog, prog_size):
        self._dbg(f"test_prog_noisy prog_size={prog_size}")
        pos_covered, inconsistent = self.test_prog(prog)

        neg_bits = bitarray(self.num_neg)
        neg_bits.setall(0)
        if self.num_neg > 0:
            sql = self._program_to_sql(prog)
            self._dbg(f"test_prog_noisy sql={sql}")
            if sql is not None:
                neg_ids = self._query_example_ids(sql, table_name="neg_ex")
                self._dbg(f"neg_ids={neg_ids}")
                for idx in neg_ids:
                    neg_bits[idx] = 1

        neg_covered = frozenbitarray(neg_bits)
        skipped = False
        skip_early_neg = False
        self._dbg(f"test_prog_noisy returning pos={list(pos_covered.search(1))} neg={list(neg_covered.search(1))}")
        return pos_covered, neg_covered, inconsistent, skipped, skip_early_neg

    def test_prog_all_(self, prog):
        self._dbg("test_prog_all_ called")
        sql = self._program_to_sql(prog)
        self._dbg(f"test_prog_all_ sql={sql}")
        if sql is None:
            return [], []
        pos_ids = self._query_example_ids(sql, table_name="pos_ex")
        neg_ids = self._query_example_ids(sql, table_name="neg_ex") if self.num_neg > 0 else []
        self._dbg(f"test_prog_all_ pos_ids={pos_ids} neg_ids={neg_ids}")
        return pos_ids, neg_ids

    def test_prog_all(self, prog):
        pos_ids, neg_ids = self.test_prog_all_(prog)
        pos_bits = bitarray(self.num_pos)
        pos_bits.setall(0)
        for idx in pos_ids:
            pos_bits[idx] = 1
        neg_bits = bitarray(self.num_neg)
        neg_bits.setall(0)
        for idx in neg_ids:
            neg_bits[idx] = 1
        return frozenbitarray(pos_bits), frozenbitarray(neg_bits)

    def get_pos_covered(self, prog):
        if prog in self.cached_pos_covered:
            return self.cached_pos_covered[prog]
        pos_covered, _ = self.test_prog(prog)
        return pos_covered

    def is_sat(self, prog):
        min_coverage = getattr(self.settings, "min_coverage", 1)
        cnt = self.get_pos_covered(prog).count(1)
        self._dbg(f"is_sat: covered={cnt} min_coverage={min_coverage}")
        return cnt >= min_coverage

    def test_prog_inconsistent(self, prog):
        _, inconsistent = self.test_prog(prog)
        return inconsistent

    # ------------------------------------------------------------------
    # Conservative pruning helpers / compatibility stubs
    # ------------------------------------------------------------------

    def is_body_sat(self, body):
        self._dbg(f"is_body_sat called with body={body} -> True")
        return True

    def is_literal_redundant(self, body, literal):
        self._dbg(f"is_literal_redundant called body={body} literal={literal} -> False")
        return False

    def is_neg_reducible(self, body, literal):
        self._dbg(f"is_neg_reducible called body={body} literal={literal} -> False")
        return False

    def diff_subs_single(self, literal):
        self._dbg(f"diff_subs_single called literal={literal} -> False")
        return False

    def has_redundant_literal(self, prog):
        self._dbg(f"has_redundant_literal called prog={prog} -> False")
        return False

    def find_pointless_relations(self):
        self._dbg("find_pointless_relations called -> empty set")
        return set()

    def is_non_functional(self, prog):
        self._dbg(f"is_non_functional called prog={prog} -> False")
        return False

    def janus_clear_cache(self):
        self._dbg("janus_clear_cache called -> no-op")
        pass

    # ------------------------------------------------------------------
    # Query helpers
    # ------------------------------------------------------------------

    def _query_example_ids(self, sql, table_name):
        head_arity = len(self.settings.head_literal.arguments)
        join_cond = " AND ".join(
            f"{table_name}.arg{i} = prog.arg{i}" for i in range(head_arity)
        )
        query = (
            f"SELECT DISTINCT {table_name}.id "
            f"FROM {table_name} "
            f"INNER JOIN ({sql}) AS prog ON {join_cond}"
        )
        self._dbg(f"_query_example_ids table={table_name} query={query}")
        rows = self.conn.execute(query).fetchall()
        self._dbg(f"_query_example_ids table={table_name} rows={rows}")
        return [row[0] for row in rows]

    def _has_negative_coverage(self, sql):
        head_arity = len(self.settings.head_literal.arguments)
        join_cond = " AND ".join(
            f"neg_ex.arg{i} = prog.arg{i}" for i in range(head_arity)
        )
        query = (
            f"SELECT 1 FROM neg_ex "
            f"INNER JOIN ({sql}) AS prog ON {join_cond} "
            f"LIMIT 1"
        )
        self._dbg(f"_has_negative_coverage query={query}")
        row = self.conn.execute(query).fetchone()
        self._dbg(f"_has_negative_coverage row={row}")
        return row is not None

    # ------------------------------------------------------------------
    # Program to SQL translation
    # ------------------------------------------------------------------

    def _program_to_sql(self, prog):
        if not prog:
            self._dbg("_program_to_sql got empty prog")
            return None

        head_pred = self.settings.head_literal.predicate
        subqueries = []
        self._dbg(f"_program_to_sql head_pred={head_pred}")

        for rule_idx, rule in enumerate(prog):
            head, body = rule
            self._dbg(f"rule[{rule_idx}] head={head} body={body}")
            if head is None or head.predicate != head_pred:
                self._dbg(f"rule[{rule_idx}] skipped because head predicate does not match target")
                continue

            body_list = list(body)
            if not body_list:
                self._dbg(f"rule[{rule_idx}] skipped because body is empty")
                continue

            head_vars = set(head.arguments)
            body_list.sort(
                key=lambda lit: (
                    -len(head_vars & set(lit.arguments)),
                    lit.predicate,
                    tuple(lit.arguments),
                )
            )
            self._dbg(f"rule[{rule_idx}] sorted body_list={body_list}")

            var_to_col = {}
            first_lit = body_list[0]
            from_clause = f"{self._quote_ident(first_lit.predicate)} AS t0"
            self._dbg(f"rule[{rule_idx}] first_lit={first_lit}")

            where_conditions = []
            first_seen = {}
            for i, var in enumerate(first_lit.arguments):
                col = f"t0.arg{i}"
                if var in first_seen:
                    where_conditions.append(f"t0.arg{first_seen[var]} = {col}")
                else:
                    first_seen[var] = i
                    var_to_col[var] = col
            self._dbg(f"rule[{rule_idx}] after first lit var_to_col={var_to_col}")
            self._dbg(f"rule[{rule_idx}] first-literal where_conditions={where_conditions}")

            join_clauses = []
            for idx, lit in enumerate(body_list[1:], start=1):
                alias = f"t{idx}"
                local_seen = {}
                on_conditions = []
                self._dbg(f"rule[{rule_idx}] joining lit={lit} alias={alias}")

                for i, var in enumerate(lit.arguments):
                    col = f"{alias}.arg{i}"
                    if var in local_seen:
                        on_conditions.append(f"{alias}.arg{local_seen[var]} = {col}")
                    elif var in var_to_col:
                        on_conditions.append(f"{var_to_col[var]} = {col}")
                        local_seen[var] = i
                    else:
                        var_to_col[var] = col
                        local_seen[var] = i

                if on_conditions:
                    join_clause = f"JOIN {self._quote_ident(lit.predicate)} AS {alias} ON " + " AND ".join(on_conditions)
                else:
                    join_clause = f"CROSS JOIN {self._quote_ident(lit.predicate)} AS {alias}"
                join_clauses.append(join_clause)
                self._dbg(f"rule[{rule_idx}] join_clause={join_clause}")
                self._dbg(f"rule[{rule_idx}] var_to_col now={var_to_col}")

            proj_cols = []
            bad_rule = False
            for col_idx, var in enumerate(head.arguments):
                if var not in var_to_col:
                    self._dbg(f"rule[{rule_idx}] bad rule: head var {var} is unbound")
                    bad_rule = True
                    break
                proj_cols.append(f"{var_to_col[var]} AS arg{col_idx}")
            if bad_rule:
                continue

            query = f"SELECT DISTINCT {', '.join(proj_cols)} FROM {from_clause}"
            if join_clauses:
                query += " " + " ".join(join_clauses)
            if where_conditions:
                query += " WHERE " + " AND ".join(where_conditions)

            self._dbg(f"rule[{rule_idx}] subquery={query}")
            subqueries.append(query)

        if not subqueries:
            self._dbg("_program_to_sql returning None because no subqueries were produced")
            return None
        if len(subqueries) == 1:
            self._dbg(f"_program_to_sql returning single subquery={subqueries[0]}")
            return subqueries[0]
        union_sql = " UNION ".join(f"({q})" for q in subqueries)
        self._dbg(f"_program_to_sql returning union sql={union_sql}")
        return union_sql
