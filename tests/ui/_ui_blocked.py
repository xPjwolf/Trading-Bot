"""Browser/UI tests are switched off until PR B3 (Phase 7). Every tests/ui/*.py file imports this module as its
first statement, so running any of them stops here (exit 2) before anything else is imported or started: no
playwright, no npm download, no change of folder, no fake key file."""
import os
import sys

try:
    sys.stdout.flush()
except Exception:
    pass
sys.stderr.write("Refused: Browser/UI tests are switched off until PR B3.\n")
sys.stderr.flush()
os._exit(2)
