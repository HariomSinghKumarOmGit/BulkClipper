#!/bin/bash
cd "$(dirname "$0")" || exit 1
if [ -x ".venv/bin/python3" ]; then
  exec .venv/bin/python3 cloud_runner.py "$@"
else
  exec python3 cloud_runner.py "$@"
fi
