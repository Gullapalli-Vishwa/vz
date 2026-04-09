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


def _parse_explain_output(explain_text):
    """Parse EXPLAIN output and return detected SEQ_SCAN tables."""
    seq_scan_tables = set()
    for line in explain_text.split('\n'):
        line = line.strip()
        if 'SEQ_SCAN' in line:
            # Extract table name from SEQ_SCAN line
            # Format usually: SEQ_SCAN(relation:"table_name")
            match = re.search(r'relation:\s*"?([^")\s]+)"?', line)
            if match:
                seq_scan_tables.add(match.group(1))
    return seq_scan_tables


def _extract_join_columns(sql):
    """Extract join column pairs from SQL ON clauses."""
    joins = []
    # Find all JOIN ... ON clauses
    pattern = r'JOIN\s+(?:(?:bk|main)\.)?"([^"]+)"\s+AS\s+(\w+)\s+ON\s+([^J]+?)(?=JOIN|$)'
    matches = re.findall(pattern, sql, re.IGNORECASE)
    for table_name, alias, on_clause in matches:
        # Parse ON clause to find column references
        # Example: "b0.arg0 = h.arg0 AND b0.arg1 = h.arg1"
        col_pairs = []
        on_conditions = re.findall(r'(\w+)\.arg(\d+)', on_clause)
        if on_conditions:
            # Extract unique column indices for this table alias
            cols_for_alias = set()
            for alias_ref, col_idx in on_conditions:
                if alias_ref == alias:
                    cols_for_alias.add(int(col_idx))
            col_pairs.extend(sorted(cols_for_alias))
        joins.append((table_name, col_pairs))
    return joins


def _find_duplicate_tables(sql):
    """Find tables that appear more than once in the SQL."""
    # Find all table references in FROM and JOIN clauses
    pattern = r'FROM\s+(?:(?:bk|main)\.)?"([^"]+)"\s+AS\s+(\w+)|JOIN\s+(?:(?:bk|main)\.)?"([^"]+)"\s+AS\s+(\w+)'
    matches = re.findall(pattern, sql)
    
    table_counts = {}
    table_aliases = {}
    
    for match in matches:
        if match[0]:  # FROM clause
            table_name = match[0]
            alias = match[1]
        else:  # JOIN clause
            table_name = match[2]
            alias = match[3]
        
        table_counts[table_name] = table_counts.get(table_name, 0) + 1
        if table_name not in table_aliases:
            table_aliases[table_name] = []
        table_aliases[table_name].append(alias)
    
    # Return tables that appear more than once
    duplicates = {t: aliases for t, aliases in table_aliases.items() if table_counts[t] > 1}
    return duplicates


def _build_cte_rewrite(sql):
    """Rewrite SQL with duplicate table joins as CTEs."""
    duplicates = _find_duplicate_tables(sql)
    
    if not duplicates:
        return sql
    
    # Extract header table and build the CTE list
    from_match = re.search(r'FROM\s+(?:(?:bk|main)\.)?"([^"]+)"\s+AS\s+(\w+)', sql)
    if not from_match:
        return sql
    
    cte_list = []
    
    # For each duplicate table, create a CTE
    for table_name, aliases in duplicates.items():
        if len(aliases) > 1:
            # Extract full table reference
            table_ref = _table_ref(table_name)
            cte_name = f'cte_{table_name}'
            cte_list.append(f'{cte_name} AS (SELECT * FROM {table_ref})')
    
    if not cte_list:
        return sql
    
    # Replace table references in the original SQL with CTE references
    result_sql = sql
    for table_name in duplicates:
        if len(duplicates[table_name]) > 1:
            cte_name = f'cte_{table_name}'
            table_ref = _table_ref(table_name)
            # Replace all occurrences of the full table reference with the CTE reference
            result_sql = result_sql.replace(table_ref, cte_name)
    
    # Prepend WITH clause
    with_clause = 'WITH ' + ', '.join(cte_list) + '\n'
    result_sql = with_clause + result_sql
    
    return result_sql


def _optimize_sql(conn, sql, table_stats):
    """
    Optimize SQL query by:
    1. Detecting sequential scans on large tables and creating indexes
    2. Rewriting multi-JOINs with duplicate tables as CTEs
    
    Args:
        conn: DuckDB connection
        sql: SQL query string
        table_stats: Dict of {table_name: row_count}
    
    Returns:
        Optimized SQL string
    """
    if not sql:
        return sql
    
    if table_stats is None:
        return sql
    
    # Skip optimization for queries without JOINs (simple queries on small data)
    if 'JOIN' not in sql.upper():
        return sql
    
    optimized_sql = sql
    
    # Check if query involves large tables that would benefit from optimization
    # Extract table names from the query
    table_refs = re.findall(r'(?:FROM|JOIN)\s+(?:(?:bk|main)\.)?"([^"]+)"', sql)
    has_large_table = any(table_stats.get(t, 0) > 5000 for t in table_refs)
    
    # Only run expensive EXPLAIN for queries with large tables
    if has_large_table:
        try:
            # Run EXPLAIN to detect sequential scans
            explain_result = conn.execute(f'EXPLAIN {sql}').fetchall()
            explain_text = '\n'.join(str(row[0]) for row in explain_result)
            
            seq_scan_tables = _parse_explain_output(explain_text)
            
            # For each table with sequential scan and > 1000 rows, create indexes
            for table_name in seq_scan_tables:
                row_count = table_stats.get(table_name, 0)
                if row_count > 1000:
                    # Extract join columns for this table
                    join_cols = _extract_join_columns(sql)
                    for t_name, cols in join_cols:
                        if t_name == table_name and cols:
                            # Create index on the join columns
                            col_str = ', '.join(f'arg{col}' for col in cols)
                            index_name = f'idx_{table_name}_{"_".join(str(c) for c in cols)}'
                            index_name = index_name[:63]  # DuckDB has a 64-char identifier limit
                            try:
                                table_ref = _table_ref(table_name)
                                conn.execute(f'CREATE INDEX IF NOT EXISTS {index_name} ON {table_ref} ({col_str})')
                            except Exception:
                                # Index creation might fail - continue anyway
                                pass
        except Exception:
            # If EXPLAIN fails, continue with original SQL
            pass
    
    # Try to rewrite with CTEs for duplicate table references only for complex queries
    # (queries with 3+ joins where the same table appears multiple times)
    if sql.upper().count('JOIN') >= 2:
        try:
            optimized_sql = _build_cte_rewrite(optimized_sql)
        except Exception:
            # If CTE rewrite fails, keep the original
            pass
    
    return optimized_sql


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
        
        # Compute table statistics for query optimization
        self.table_stats = self._compute_table_stats()

    def _compute_table_stats(self):
        """Compute row counts for all tables."""
        table_stats = {}
        for table_name in self.table_names:
            try:
                # Determine which schema the table is in
                if table_name.startswith('bk_'):
                    schema = 'bk'
                else:
                    schema = 'main'
                # Count rows
                result = self.conn.execute(f"SELECT COUNT(*) FROM {schema}.\"{table_name}\"").fetchone()
                if result:
                    table_stats[table_name] = result[0]
            except Exception:
                # If counting fails, assume small table
                table_stats[table_name] = 0
        return table_stats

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
            # Apply optimization if enabled
            optimized_query = query
            if self.settings.sql_optimize:
                optimized_query = _optimize_sql(self.conn, query, self.table_stats)
            
            # time individual DuckDB queries
            try:
                with self.settings.sql_stats.duration('Sql_Query'):
                    rows = self.conn.execute(optimized_query).fetchall()
            except Exception:
                # if stats missing, still execute
                rows = self.conn.execute(optimized_query).fetchall()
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
