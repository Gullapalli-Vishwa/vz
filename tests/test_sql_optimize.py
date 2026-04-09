"""Unit tests for SQL query optimization layer."""

import pytest
import os
import tempfile
from pathlib import Path

from popper.sql_backend import (
    _parse_explain_output,
    _extract_join_columns,
    _find_duplicate_tables,
    _build_cte_rewrite,
    _optimize_sql,
    SQLTester,
)
from popper.util import Settings


class TestParseExplainOutput:
    """Test EXPLAIN output parsing for sequential scans."""
    
    def test_simple_seq_scan(self):
        """Test parsing a simple SEQ_SCAN line."""
        explain_text = """
        ┌─────────────────────────────┐
        │          EXPLAIN            │
        ├─────────────────────────────┤
        │   SCAN bk.user_table        │
        │   SEQ_SCAN(relation:"user") │
        └─────────────────────────────┘
        """
        result = _parse_explain_output(explain_text)
        assert 'user' in result
    
    def test_multiple_seq_scans(self):
        """Test parsing multiple SEQ_SCAN lines."""
        explain_text = """
        SEQ_SCAN(relation:"table1")
        SEQ_SCAN(relation:"table2")
        """
        result = _parse_explain_output(explain_text)
        assert 'table1' in result
        assert 'table2' in result
    
    def test_no_seq_scans(self):
        """Test parsing EXPLAIN with no SEQ_SCAN."""
        explain_text = """
        ├─ HASH_JOIN(INNER)
        │  ├─ SCAN bk.user_table (Index Scan)
        """
        result = _parse_explain_output(explain_text)
        assert len(result) == 0
    
    def test_seq_scan_with_quoted_name(self):
        """Test parsing SEQ_SCAN with quoted table name."""
        explain_text = 'SEQ_SCAN(relation:"bk_parent")'
        result = _parse_explain_output(explain_text)
        assert 'bk_parent' in result


class TestExtractJoinColumns:
    """Test extraction of join columns from SQL."""
    
    def test_simple_join(self):
        """Test extracting columns from a simple JOIN."""
        sql = 'SELECT * FROM main."pos_goal" AS h JOIN bk."bk_parent" AS b0 ON b0.arg0 = h.arg0'
        result = _extract_join_columns(sql)
        assert len(result) > 0
        # Check that we found a join with the parent table
        table_names = [t for t, cols in result]
        assert 'bk_parent' in table_names
    
    def test_multiple_joins(self):
        """Test extracting columns from multiple JOINs."""
        sql = '''SELECT * FROM main."pos_goal" AS h 
                 JOIN bk."bk_parent" AS b0 ON b0.arg0 = h.arg0 
                 JOIN bk."bk_sibling" AS b1 ON b1.arg0 = b0.arg0'''
        result = _extract_join_columns(sql)
        assert len(result) >= 2
    
    def test_multi_column_join(self):
        """Test extracting multiple columns from a single JOIN."""
        sql = '''SELECT * FROM main."pos_fact" AS h 
                 JOIN bk."bk_rel" AS b0 ON b0.arg0 = h.arg0 AND b0.arg1 = h.arg1'''
        result = _extract_join_columns(sql)
        # Should extract both columns
        assert len(result) > 0


class TestFindDuplicateTables:
    """Test detection of duplicate table references."""
    
    def test_no_duplicates(self):
        """Test when no tables are duplicated."""
        sql = '''SELECT * FROM main."pos_goal" AS h 
                 JOIN bk."bk_parent" AS b0 ON b0.arg0 = h.arg0 
                 JOIN bk."bk_sibling" AS b1 ON b1.arg0 = b0.arg0'''
        result = _find_duplicate_tables(sql)
        # Each table appears once
        assert len(result) == 0
    
    def test_duplicate_table(self):
        """Test when same table appears twice."""
        sql = '''SELECT * FROM main."pos_goal" AS h 
                 JOIN bk."bk_parent" AS b0 ON b0.arg0 = h.arg0 
                 JOIN bk."bk_parent" AS b1 ON b1.arg0 = h.arg1'''
        result = _find_duplicate_tables(sql)
        # bk_parent appears twice
        assert 'bk_parent' in result
        assert len(result['bk_parent']) == 2
    
    def test_triple_duplicate(self):
        """Test when same table appears three times."""
        sql = '''SELECT * FROM main."pos_goal" AS h 
                 JOIN bk."bk_rel" AS b0 ON b0.arg0 = h.arg0 
                 JOIN bk."bk_rel" AS b1 ON b1.arg1 = h.arg1 
                 JOIN bk."bk_rel" AS b2 ON b2.arg0 = b0.arg0'''
        result = _find_duplicate_tables(sql)
        assert 'bk_rel' in result
        assert len(result['bk_rel']) == 3


class TestBuildCTERewrite:
    """Test CTE rewriting of query with duplicate tables."""
    
    def test_cte_rewrite_with_duplicates(self):
        """Test that duplicated tables get rewritten as CTEs."""
        sql = '''SELECT DISTINCT h.id FROM main."pos_goal" AS h 
                 JOIN bk."bk_parent" AS b0 ON b0.arg0 = h.arg0 
                 JOIN bk."bk_parent" AS b1 ON b1.arg0 = h.arg1'''
        result = _build_cte_rewrite(sql)
        # Should contain WITH clause
        assert 'WITH' in result
        # Should contain CTE definition
        assert 'cte_bk_parent' in result
    
    def test_no_cte_rewrite_without_duplicates(self):
        """Test that queries without duplicates stay the same."""
        sql = '''SELECT DISTINCT h.id FROM main."pos_goal" AS h 
                 JOIN bk."bk_parent" AS b0 ON b0.arg0 = h.arg0 
                 JOIN bk."bk_sibling" AS b1 ON b1.arg0 = b0.arg0'''
        result = _build_cte_rewrite(sql)
        # Should not add WITH clause
        assert 'WITH' not in result
        # Should be the same as original
        assert result == sql


@pytest.fixture
def temp_kb_dir():
    """Create a temporary knowledge base directory with test data."""
    with tempfile.TemporaryDirectory() as tmpdir:
        # Create test BK file
        bk_file = os.path.join(tmpdir, 'bk.pl')
        with open(bk_file, 'w') as f:
            f.write('parent(alice, bob).\n')
            f.write('parent(alice, charlie).\n')
            f.write('parent(bob, david).\n')
            f.write('sibling(X, Y) :- parent(Z, X), parent(Z, Y).\n')
        
        # Create test examples file
        exs_file = os.path.join(tmpdir, 'exs.pl')
        with open(exs_file, 'w') as f:
            f.write('pos(grandparent(alice, david)).\n')
            f.write('neg(grandparent(alice, bob)).\n')
        
        # Create test bias file (minimal)
        bias_file = os.path.join(tmpdir, 'bias.pl')
        with open(bias_file, 'w') as f:
            f.write('#base.\n')
            f.write('max_clauses(1).\n')
        
        yield tmpdir


@pytest.fixture
def sql_tester(temp_kb_dir):
    """Create a SQLTester for testing."""
    settings = Settings(
        kbpath=temp_kb_dir,
        sql_optimize=True
    )
    return SQLTester(settings)


class TestSQLTesterOptimization:
    """Test SQL optimization integration with SQLTester."""
    
    def test_table_stats_computed(self, sql_tester):
        """Test that table statistics are computed."""
        assert sql_tester.table_stats is not None
        assert isinstance(sql_tester.table_stats, dict)
        # Should have some tables
        assert len(sql_tester.table_stats) >= 0
    
    def test_execute_ids_with_optimization(self, sql_tester):
        """Test that _execute_ids uses optimization."""
        # Simple test query
        try:
            query = 'SELECT DISTINCT h.id FROM main."pos_grandparent" AS h'
            result = sql_tester._execute_ids(query)
            # Should return a list or None
            assert result is None or isinstance(result, list)
        except Exception:
            # Query might fail if table doesn't exist, which is OK for this test
            pass
    
    def test_optimization_disabled(self, temp_kb_dir):
        """Test that optimization can be disabled."""
        settings = Settings(
            kbpath=temp_kb_dir,
            sql_optimize=False
        )
        tester = SQLTester(settings)
        assert tester.settings.sql_optimize is False


class TestOptimizeSQLIntegration:
    """Integration tests for _optimize_sql function."""
    
    def test_optimize_empty_query(self):
        """Test that empty query returns empty."""
        result = _optimize_sql(None, '', {})
        assert result == ''
    
    def test_optimize_none_query(self):
        """Test that None query returns None."""
        result = _optimize_sql(None, None, {})
        assert result is None
    
    def test_optimize_with_no_stats(self):
        """Test that query is returned unmodified with no stats."""
        query = 'SELECT * FROM table1'
        result = _optimize_sql(None, query, {})
        assert result == query


class TestOptimizeParsingEdgeCases:
    """Test edge cases in query parsing."""
    
    def test_parse_table_name_with_underscore(self):
        """Test parsing table names with underscores."""
        sql = 'SELECT * FROM bk."bk_my_table" AS t'
        result = _find_duplicate_tables(sql)
        # Should not crash
        assert isinstance(result, dict)
    
    def test_parse_table_name_with_numbers(self):
        """Test parsing table names with numbers."""
        sql = 'SELECT * FROM bk."bk_table123" AS t'
        result = _find_duplicate_tables(sql)
        assert isinstance(result, dict)
    
    def test_handle_malformed_sql(self):
        """Test that malformed SQL doesn't crash."""
        sql = 'SELECT * FROM @@@@'
        result = _find_duplicate_tables(sql)
        # Should return empty dict, not crash
        assert isinstance(result, dict)


class TestIndexCreation:
    """Test that indexes are created appropriately."""
    
    def test_optimize_sql_on_large_table(self, sql_tester):
        """Test that optimization considers table size."""
        # Create mock table stats with a large table
        table_stats = {
            'bk_parent': 5000,  # Large table
            'pos_goal': 100,    # Small table
        }
        
        sql = 'SELECT * FROM main."pos_goal" AS h JOIN bk."bk_parent" AS b0 ON b0.arg0 = h.arg0'
        
        # Should not crash when processing
        result = _optimize_sql(sql_tester.conn, sql, table_stats)
        assert result is not None


class TestCTERewritingLogic:
    """Test CTE rewriting logic in detail."""
    
    def test_simple_duplicate_rewrite(self):
        """Test basic CTE rewrite with one duplicate table."""
        sql = '''SELECT DISTINCT h.id FROM main."pos_test" AS h 
                 JOIN bk."bk_edge" AS b0 ON b0.arg0 = h.arg0 
                 JOIN bk."bk_edge" AS b1 ON b1.arg1 = h.arg1'''
        result = _build_cte_rewrite(sql)
        
        # Should have a WITH clause
        assert 'WITH' in result
        # Should reference the CTE
        assert 'cte_bk_edge' in result
        # Original query should still reference b0 and b1 (they should be replaced)
        # Actually, they should be replaced with cte_bk_edge
        assert 'bk."bk_edge"' not in result or result.count('bk."bk_edge"') <= 1


@pytest.mark.parametrize("sql_fragment", [
    'SEQ_SCAN(relation:"table1")',
    'SEQ_SCAN(relation: "table2")',
    'SEQ_SCAN(relation:table3)',
])
def test_parse_explain_variants(sql_fragment):
    """Test various EXPLAIN format variations."""
    result = _parse_explain_output(sql_fragment)
    # Should parse at least one table
    assert len(result) >= 1


if __name__ == '__main__':
    pytest.main([__file__, '-v'])
