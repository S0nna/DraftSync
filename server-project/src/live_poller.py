#!/usr/bin/env python3
"""Compatibility entry point for the live poller."""
import sys

from live.poller import main


if __name__ == "__main__":
    try:
        main()
    except KeyboardInterrupt:
        print("\nStopped.", file=sys.stderr)
