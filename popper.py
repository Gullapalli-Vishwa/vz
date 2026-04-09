#!/usr/bin/env python
import sys
from popper.util import Settings
from popper.loop import learn_solution

if __name__ == '__main__':
    if '--both' in sys.argv:
        sys.argv.remove('--both')

        print("\n=== RUNNING PROLOG BACKEND ===")
        settings_prolog = Settings(cmd_line=True)
        prog_prolog, score_prolog, stats_prolog = learn_solution(settings_prolog)
        if prog_prolog is not None:
            settings_prolog.print_prog_score(prog_prolog, score_prolog)
        else:
            print("PROLOG: NO SOLUTION")
        if '--stats' in sys.argv:
            print("\n--- Prolog Statistics ---")
            stats_prolog.show()

        print("\n=== RUNNING SQL (DUCKDB) BACKEND ===")
        sys.argv.append('--sql')
        settings_sql = Settings(cmd_line=True)
        prog_sql, score_sql, stats_sql = learn_solution(settings_sql)
        if prog_sql is not None:
            settings_sql.print_prog_score(prog_sql, score_sql)
        else:
            print("SQL: NO SOLUTION")
        if '--stats' in sys.argv:
            print("\n--- SQL Statistics ---")
            stats_sql.show()
    else:
        # Original single-run behaviour
        settings = Settings(cmd_line=True)
        prog, score, stats = learn_solution(settings)
        if prog is not None:
            settings.print_prog_score(prog, score)
        else:
            print('NO SOLUTION')
        if settings.show_stats:
            stats.show()
