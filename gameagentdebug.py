"""Run GameAgentDebug on a local game project."""

from pathlib import Path
import sys


if __name__ == "__main__":
    sys.path.insert(0, str(Path(__file__).resolve().parent / "lab"))
    from run_gameplay_agent import main

    raise SystemExit(main(project_only=True))
