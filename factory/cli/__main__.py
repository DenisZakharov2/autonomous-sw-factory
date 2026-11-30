"""Allow `python -m factory.cli` after the split into a package."""
from __future__ import annotations

import sys

from . import main

if __name__ == "__main__":
    sys.exit(main())
