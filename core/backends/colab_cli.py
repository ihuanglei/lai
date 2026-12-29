"""Standalone CLI entry point for `lai colab <start|sync|stop|status|usage|logs>`."""

from __future__ import annotations

from core.backends.colab import main

if __name__ == "__main__":
    raise SystemExit(main())
