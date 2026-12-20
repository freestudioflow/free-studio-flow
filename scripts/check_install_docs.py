"""Check that public quickstarts follow published versions without release edits."""
from pathlib import Path
import re


ROOT = Path(__file__).resolve().parents[1]
INSTALL = "pip install --upgrade --pre free-studio-flow"
PIN = re.compile(r"free-studio-flow\s*==", re.IGNORECASE)


def main() -> int:
    for name in ("README.md", "docs/GETTING_STARTED.md", "skills/fsf/SKILL.md"):
        text = (ROOT / name).read_text(encoding="utf-8")
        if INSTALL not in text or PIN.search(text) or "pypi-release-status:" in text:
            raise SystemExit(f"{name} must use the version-independent PyPI quickstart")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
