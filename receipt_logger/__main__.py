"""Entry point for: python3 -m receipt_logger COMMAND ..."""

import sys

from .cli import main

if __name__ == "__main__":
    sys.exit(main())
