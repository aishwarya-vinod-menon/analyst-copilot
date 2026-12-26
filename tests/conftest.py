"""Make app/ and ingest/ importable from the tests, the same way the scripts import each other."""
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "app"))
sys.path.insert(0, str(ROOT / "ingest"))
