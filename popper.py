#!/usr/bin/env python

from popper.util import Settings
from popper.loop import learn_solution

if __name__ == '__main__':
    settings = Settings(cmd_line=True)

    # determine run mode: use user flags if provided, else prompt interactively
    user_mode = getattr(settings, 'user_mode', None)
    if user_mode is None:
        print('Select evaluation mode:')
        print('  1) prolog   - run Prolog-only')
        print('  2) sql      - run SQL-only')
        print('  3) both     - run Prolog then SQL separately')
        choice = input('Enter choice (prolog/sql/both) [prolog]: ').strip().lower()
        if choice in ('2', 'sql', 's'):
            user_mode = 'sql'
        elif choice in ('3', 'both', 'b'):
            user_mode = 'both'
        else:
            user_mode = 'prolog'

    # run according to user_mode
    if user_mode == 'prolog':
        settings.run_mode = 'prolog'
        prog, score, stats = learn_solution(settings)
        if prog is not None:
            settings.print_prog_score(prog, score)
        else:
            print('NO SOLUTION')
        if settings.show_stats:
            stats.show()

    elif user_mode == 'sql':
        # run SQL-only: switch stats to sql_stats and mark run_mode
        settings.run_mode = 'sql'
        settings.stats = settings.sql_stats
        # reset any previous solution info
        settings.solution = None
        settings.best_prog_score = None
        prog, score, stats = learn_solution(settings)
        if prog is not None:
            settings.print_prog_score(prog, score)
        else:
            print('NO SOLUTION')
        if settings.show_stats:
            stats.show()

    elif user_mode == 'both':
        # Run Prolog first
        settings.run_mode = 'prolog'
        prog_p, score_p, stats_p = learn_solution(settings)
        if prog_p is not None:
            settings.print_prog_score(prog_p, score_p)
        else:
            print('NO SOLUTION')
        if settings.show_stats:
            stats_p.show()

        # Now run SQL-only independently
        settings.run_mode = 'sql'
        settings.stats = settings.sql_stats
        # reset solution/best score
        settings.solution = None
        settings.best_prog_score = None
        prog_s, score_s, stats_s = learn_solution(settings)
        if prog_s is not None:
            settings.print_prog_score(prog_s, score_s)
        else:
            print('NO SOLUTION (SQL)')
        if settings.show_stats:
            stats_s.show()

    else:
        print('Unknown mode selected')
