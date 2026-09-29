#!/bin/sh
# CI: lint + offline tests. Runs inside python:<version>-slim with the checkout
# mounted read-only at /src (copied first, so nothing is written back to the
# runner's workspace).
set -eu
cp -r /src /app
cd /app
echo "arch: $(uname -m), $(python --version)"
pip install --quiet --disable-pip-version-check --root-user-action=ignore -e ".[dev]"
ruff check .
pytest -v --tb=short
