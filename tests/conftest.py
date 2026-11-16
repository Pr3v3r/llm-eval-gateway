"""Pytest configuration for llm-eval-gateway tests."""

import sys
from pathlib import Path

# Ensure project root is importable (e.g. `import app`) in all environments.
ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))
