"""Shared test helpers.

Each module here holds helpers that other test files used to import from a test_*.py
file. The module name is the old test file's name without the test_ prefix, and its
docstring names that file. With the helpers here, deleting any single test_*.py file
cannot break the imports of the others.

Rerun `uv run python scripts/check_test_imports.py` after adding or deleting tests: it
exits 1 when one test file imports from another test_*.py file, or imports a tests
module that does not exist. Put new shared helpers in this package, not in a test file.
"""
