"""Enable `python -m score2audio` invocation."""
from __future__ import annotations

import sys

from score2audio.cli import main

if __name__ == "__main__":
    sys.exit(main())
