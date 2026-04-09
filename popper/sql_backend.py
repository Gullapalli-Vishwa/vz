import os
import re
from pathlib import Path
from .util import rule_is_recursive

try:
    import duckdb
except ImportError:  # pragma: no cover
    duckdb = None

TERM_RE = re.compile(r"^\s*([a-zA-Z_][a-zA-Z0-9_]*)\s*\((.*)\)\s*\.\s*$")
TOP_RE = re.compile(r"^\s*(pos|neg)\s*\(\s*([a-zA-Z_][a-zA-Z0-9_]*)\s*\((.*)\)\s*\)\s*\.\s*$")


def _split_args(arg_string):
    args = []
    depth = 0
    current = ''
    for ch in arg_string:
        if ch == '(':
            depth += 1
            current += ch
        elif ch == ')':
            depth -= 1
            current += ch
        elif ch == ',' and depth == 0:
            args.append(current.strip())
            current = ''
        else:
            current += ch
    if current.strip():
        args.append(current.strip())
    return args


def _parse_term(line):
    m = TERM_RE.match(line)
    if not m:
        return None
    pred = m.group(1)
    args = m.group(2).strip()
    if args == '':
        return pred, []
    return pred, tuple(_split_args(args))


def _parse_example_line(line):
    m = TOP_RE.match(line)
    if not m:
        return None
    tag = m.group(1)
    pred = m.group(2)
    args = tuple(_split_args(m.group(3).strip())) if m.group(3).strip() != '' else ()
    return tag, pred, args


def _normalize_value(value):
    value = value.strip()
    if value == '':
        return ''
    if value.isdigit() or (value[0] == '-' and value[1:].isdigit()):
        return value
    return value


def _create_table(conn, table_name, arity, use_id=False):
    cols = []
    if use_id:
        cols.append('id INTEGER')
    cols.extend(f'arg{i} TEXT' for i in range(arity))
    conn.execute(f'CREATE TABLE IF NOT EXISTS "{table_name}" ({", ".join(cols)})')


def _insert_rows(conn, table_name, rows, use_id=False):
    if not rows:
        return
    arity = len(rows[0]) - (1 if use_id else 0)
    placeholders = ', '.join('?' for _ in range(arity + (1 if use_id else 0)))
    query = f'INSERT INTO "{table_name}" VALUES ({placeholders})'
    conn.executemany(query, rows)


def _ensure_duckdb_age(source_path, db_path):
    if not os.path.exists(db_path):
        return True
    return os.path.getmtime(db_path) < os.path.getmtime(source_path)


def convert_bk_to_duckdb(bk_path, db_path):
    if duckdb is None:
        raise RuntimeError('duckdb package is required for SQL backend')

    if not _ensure_duckdb_age(bk_path, db_path):
        return

    facts = {}
    with open(bk_path, 'r', encoding='utf-8') as f:
        for line in f:
            line = line.strip()
            if not line or line.startswith('%'):
                continue
            parsed = _parse_term(line)
            if parsed is None:
                continue
            pred, args = parsed
            facts.setdefault(pred, []).append(tuple(map(_normalize_value, args)))

    conn = duckdb.connect(database=db_path)
    for pred, rows in facts.items():
        arity = len(rows[0])
        table_name = f'bk_{pred}'
        _create_table(conn, table_name, arity)
        _insert_rows(conn, table_name, rows)
    conn.close()


def convert_exs_to_duckdb(exs_path, db_path):
    if duckdb is None:
        raise RuntimeError('duckdb package is required for SQL backend')

    if not _ensure_duckdb_age(exs_path, db_path):
        return

    examples = {}
    with open(exs_path, 'r', encoding='utf-8') as f:
        for line in f:
            line = line.strip()
            if not line or line.startswith('%'):
                continue
            parsed = _parse_example_line(line)
            if parsed is None:
                continue
            tag, pred, args = parsed
            key = (tag, pred)
            examples.setdefault(key, []).append(tuple(map(_normalize_value, args)))

    conn = duckdb.connect(database=db_path)
    for (tag, pred), arg_rows in examples.items():
        arity = len(arg_rows[0])
        table_name = f'{tag}_{pred}'
        _create_table(conn, table_name, arity, use_id=True)
        rows = [(i, *row) for i, row in enumerate(arg_rows)]
        _insert_rows(conn, table_name, rows, use_id=True)
    conn.close()


def ensure_duckdb_files(kbpath):
    if duckdb is None:
        return

    bk_path = os.path.join(kbpath, 'bk.pl')
    exs_path = os.path.join(kbpath, 'exs.pl')
    bk_db = os.path.join(kbpath, 'bk.duckdb')
    exs_db = os.path.join(kbpath, 'exs.duckdb')

    if os.path.exists(bk_path):
        convert_bk_to_duckdb(bk_path, bk_db)
    if os.path.exists(exs_path):
        convert_exs_to_duckdb(exs_path, exs_db)

    return bk_db, exs_db


def _get_table_names(conn, schema='main'):
    res = conn.execute("SELECT table_name FROM information_schema.tables WHERE table_schema = ?", [schema]).fetchall()
    return {row[0] for row in res}


def _table_ref(table_name):
    if table_name.startswith('bk_'):
        return f'bk."{table_name}"'
    return f'main."{table_name}"'


def _rule_is_supported(rule, table_names):
    head, body = rule
    if len(body) == 0:
        return (f'pos_{head.predicate}' in table_names) or (f'neg_{head.predicate}' in table_names)
    for literal in body:
        if f'bk_{literal.predicate}' not in table_names:
            return False
    return True


def _program_is_supported(prog, table_names):
    if any(rule_is_recursive(rule) for rule in prog):
        return False
    return all(_rule_is_supported(rule, table_names) for rule in prog)


def _build_sql_for_rule(rule, example_kind='pos'):
    head, body = rule
    head_table = f'{example_kind}_{head.predicate}'
    table_clauses = [f'{_table_ref(head_table)} AS h']
    var_column = {}
    for i, var in enumerate(head.arguments):
        var_column[var] = f'h.arg{i}'

    for idx, literal in enumerate(body):
        table_name = f'bk_{literal.predicate}'
        alias = f'b{idx}'
        table_clauses.append(f'JOIN {_table_ref(table_name)} AS {alias} ON')
        on_clauses = []
        for arg_idx, var in enumerate(literal.arguments):
            col = f'{alias}.arg{arg_idx}'
            if var in var_column:
                on_clauses.append(f'{col} = {var_column[var]}')
            else:
                var_column[var] = col
        duplicates = {}
        for arg_idx, var in enumerate(literal.arguments):
            if var in duplicates:
                on_clauses.append(f'{alias}.arg{duplicates[var]} = {alias}.arg{arg_idx}')
            else:
                duplicates[var] = arg_idx
        if not on_clauses:
            on_clauses.append('TRUE')
        table_clauses[-1] += ' ' + ' AND '.join(on_clauses)

    armor = ' '.join(table_clauses)
    query = f'SELECT DISTINCT h.id FROM {armor}'
    return query


class SQLTester:
    def __init__(self, settings):
        self.settings = settings
        if duckdb is None:
            raise RuntimeError('duckdb package is not installed')
        self.bk_db, self.exs_db = ensure_duckdb_files(settings.path)
        self.conn = duckdb.connect(database=self.exs_db or ':memory:')
        if self.bk_db and os.path.exists(self.bk_db):
            self.conn.execute(f"ATTACH '{self.bk_db}' AS bk")
        self.table_names = _get_table_names(self.conn, 'main') | _get_table_names(self.conn, 'bk')

    def _supported(self, prog):
        # record whether SQL supports this program
        try:
            with self.settings.sql_stats.duration('Sql_Supported_Check'):
                if self.settings.recursion_enabled or self.settings.pi_enabled:
                    return False
                return _program_is_supported(prog, self.table_names)
        except Exception:
            # if stats object missing or fails, fallback to default behaviour
            if self.settings.recursion_enabled or self.settings.pi_enabled:
                return False
            return _program_is_supported(prog, self.table_names)

    def _execute_ids(self, query):
        try:
            # time individual DuckDB queries
            try:
                with self.settings.sql_stats.duration('Sql_Query'):
                    rows = self.conn.execute(query).fetchall()
            except Exception:
                # if stats missing, still execute
                rows = self.conn.execute(query).fetchall()
        except Exception:
            return None
        return sorted(set(row[0] for row in rows))

    def test_prog_all(self, prog):
        try:
            with self.settings.sql_stats.duration('Sql_Test_Prog_All'):
                if not self._supported(prog):
                    return None
                all_pos = set()
                all_neg = set()
                for rule in prog:
                    pos_query = _build_sql_for_rule(rule, 'pos')
                    pos_ids = self._execute_ids(pos_query)
                    if pos_ids is None:
                        return None
                    all_pos.update(pos_ids)
                    neg_query = _build_sql_for_rule(rule, 'neg')
                    neg_ids = self._execute_ids(neg_query)
                    if neg_ids is None:
                        return None
                    all_neg.update(neg_ids)
                return sorted(all_pos), sorted(all_neg)
        except Exception:
            # fallback without timing if stats unavailable
            if not self._supported(prog):
                return None
            all_pos = set()
            all_neg = set()
            for rule in prog:
                pos_query = _build_sql_for_rule(rule, 'pos')
                pos_ids = self._execute_ids(pos_query)
                if pos_ids is None:
                    return None
                all_pos.update(pos_ids)
                neg_query = _build_sql_for_rule(rule, 'neg')
                neg_ids = self._execute_ids(neg_query)
                if neg_ids is None:
                    return None
                all_neg.update(neg_ids)
            return sorted(all_pos), sorted(all_neg)

    def test_prog_pos(self, prog):
        try:
            with self.settings.sql_stats.duration('Sql_Test_Prog_Pos'):
                if not self._supported(prog):
                    return None
                all_pos = set()
                for rule in prog:
                    pos_query = _build_sql_for_rule(rule, 'pos')
                    pos_ids = self._execute_ids(pos_query)
                    if pos_ids is None:
                        return None
                    all_pos.update(pos_ids)
                return sorted(all_pos)
        except Exception:
            if not self._supported(prog):
                return None
            all_pos = set()
            for rule in prog:
                pos_query = _build_sql_for_rule(rule, 'pos')
                pos_ids = self._execute_ids(pos_query)
                if pos_ids is None:
                    return None
                all_pos.update(pos_ids)
            return sorted(all_pos)

    def is_sat(self, prog):
        if not self._supported(prog):
            return None
        pos_ids = self.test_prog_pos(prog)
        return bool(pos_ids)
