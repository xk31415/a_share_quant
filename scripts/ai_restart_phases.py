"""Additional timing sensitivity checks. Keep each phase in its own directory."""

import sys
from pathlib import Path
from scripts.ai_restart import replay
from scripts.ai_restart_study import study

if __name__ == "__main__":
    for year in sys.argv[2:] or ("2026", "2023"):
        for delay in (1, 3, 4):
            path = Path(sys.argv[1]) / f"phase{delay}"
            replay(path, year, delay)
            study(path, year, delay)
