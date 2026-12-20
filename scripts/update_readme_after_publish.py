"""Compatibility entry point for the former release-status documentation check."""
import argparse

from check_install_docs import main


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--check-source-version", action="store_true", required=True)
    parser.parse_args()
    raise SystemExit(main())
