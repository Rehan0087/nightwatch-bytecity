import os
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
os.environ.setdefault("NW_CACHE", str(ROOT / "tests" / ".test_cache.json"))
