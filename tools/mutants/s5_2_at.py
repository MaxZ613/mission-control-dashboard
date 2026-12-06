"""Planted bugs of 5.2 AT (the --all-tests flag of tools/mutation_check.py). Prefix "at:". Run only against
tests/test_mutation_all_tests_at.py."""

T = "tools/mutation_check.py"

MUTANTS = [
    (T, "and not args.pytest_args and not args.all_tests:", "and not args.pytest_args:",
     "at: the flag does not allow a run with no test files"),
    (T, "and not args.pytest_args and not args.all_tests:", "and not args.pytest_args and False:",
     "at: a run with no test files and no flag is allowed"),
    (T, "    if args.all_tests and args.pytest_args:", "    if False:",
     "at: the flag with test files is allowed"),
    (T, "    if args.all_tests and args.full:", "    if False:",
     "at: the flag with --full is allowed"),
    (T, "or --full, or --all-tests \"", "or --full \"",
     "at: the refusal does not name the flag"),
]
