@echo off
rem Build the CogLink edge bundle for THIS machine. Platform is detected in Python.
cd /d "%~dp0"
uv run python tools\make_bundle.py --kind edge %*
