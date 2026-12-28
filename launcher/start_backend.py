"""Give the Windows GUI Python process log streams before starting Elementley."""

import os
import sys
import traceback
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path


def main():
    root = Path(os.environ["PAPER_LIBRARY_HOME"])
    root.mkdir(parents=True, exist_ok=True)
    with (root / "launcher-service.log").open("w", encoding="utf-8", buffering=1) as log:
        with redirect_stdout(log), redirect_stderr(log):
            try:
                sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
                from paper_library.__main__ import main as start_service

                sys.argv = ["elementley", "--no-browser"]
                start_service()
            except Exception:
                traceback.print_exc(file=log)
                return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
