"""Console-safe modern web UI entry point."""
import sys

from utils import ensure_console_safe

ensure_console_safe()

from server.main import main


if __name__ == "__main__":
    sys.exit(main())
