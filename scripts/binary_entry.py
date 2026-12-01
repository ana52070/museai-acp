"""Entry point for the frozen binary.

PyInstaller runs ``__main__.py`` as a top-level script, so the relative import in
``museai_acp/__main__.py`` (``from .cli import main``) cannot resolve. This shim
imports the package normally instead, which is why the build points at this file
rather than at the package's own ``__main__``.
"""

from __future__ import annotations

import sys

from museai_acp.cli import main

if __name__ == "__main__":
    sys.exit(main())
