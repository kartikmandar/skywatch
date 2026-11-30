#!/usr/bin/env python3
"""Run Sky Watch with the checkout's existing configuration and archive."""

from pathlib import Path

from skywatch_app.cli import main


if __name__ == "__main__":
    main(source_dir=Path(__file__).resolve().parent)
