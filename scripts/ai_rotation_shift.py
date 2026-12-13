"""Test an offset within the five-session cycle, keeping evaluation dates fixed."""

import argparse
from pathlib import Path

from scripts.ai_main import run
from scripts.ai_rotation import NAMES, Rotation
from scripts.ai_rotation_study import study

if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("root", type=Path)
    parser.add_argument("delay", type=int, choices=range(1, 5))
    parser.add_argument("years", nargs="+")
    args = parser.parse_args()
    for y in args.years:
        run(
            y,
            args.root,
            trial=Rotation,
            names=NAMES[:-1],
            double="mix2",
            delay=args.delay,
        )
        study(args.root, y, args.delay)
