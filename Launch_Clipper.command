#!/bin/bash
# Double-click launcher for Studio Clipper on macOS
cd "$(cd "$(dirname "$0")" && pwd)"
source .venv/bin/activate
python3 studio_app.py
