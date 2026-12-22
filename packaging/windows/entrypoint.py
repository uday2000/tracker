"""PyInstaller entry point for the Windows Chavanni CLI bundle."""

from __future__ import annotations

import sys


if __name__ == "__main__" and len(sys.argv) > 1 and sys.argv[1] == "--chavanni-ingest-child":
    # A frozen executable cannot run ``-c`` like a normal Python interpreter. The
    # limited reader uses this private entry point to execute its isolated worker.
    from chavanni.core.ingest.limited_child import _CHILD_CODE

    exec(compile(_CHILD_CODE, "<chavanni-ingest-child>", "exec"), {"__name__": "__main__"})
else:
    from chavanni.cli.main import main

    if __name__ == "__main__":
        main()
