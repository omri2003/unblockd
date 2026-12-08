"""Strict checker for a compressed doc: did the rewrite keep everything that carries meaning?

python check.py ORIGINAL COMPRESSED [--facts FACTS]   (exit 1 on any error)

The checker itself lives in the package (unblockd/doccheck.py, AI-71), so every board's workers have it as
`python -m unblockd.cli doc-check`; this file runs that one. Errors (the rewrite is refused): a heading, code block,
inline `code`, URL, path or number that is gone or changed; fewer rule words in a family (negation, limits, obligation)
than the original had; a line of FACTS missing. Warnings: more rule words than before, fewer list items.
"""
from __future__ import annotations

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[3]))  # the repo root, so the package imports without an install

from unblockd.doccheck import FAMILIES, check, facts_of, main, tokens  # noqa: E402,F401

if __name__ == "__main__":
	sys.exit(main(sys.argv[1:]))
