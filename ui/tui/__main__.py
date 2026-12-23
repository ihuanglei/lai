"""Entry point allowing `python -m ui.tui` to launch the Textual TUI frontend."""

from __future__ import annotations

import sys

from core.i18n import t


def main() -> None:
    try:
        import textual  # noqa: F401
    except ImportError:
        print(t("tui.missing_dep"), file=sys.stderr)
        sys.exit(1)

    from ui.tui.app import run_tui

    run_tui()


if __name__ == "__main__":
    main()
