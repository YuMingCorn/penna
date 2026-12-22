---
name: How to run tests in tern-bench
description: Test command for the tern-bench repo is nox -s tests, which runs the Python 3.10 and 3.12 matrix
type: feedback
---
In the tern-bench repo, run tests with `nox -s tests`, not bare pytest.
The nox session installs the scorer plugins first, then runs the suite on Python 3.10 and 3.12.
**Why:** bare pytest skips the plugin install and fails with misleading import errors.
**How to apply:** use `nox -s tests` whenever the working directory is tern-bench.
