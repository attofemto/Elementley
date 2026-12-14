"""Start the Windows-local browser service."""

import argparse
import threading
import webbrowser

import uvicorn

from .api import create_app


def main():
    parser = argparse.ArgumentParser(description="Start Elementley")
    parser.add_argument("--no-browser", action="store_true", help="Do not open a browser window")
    args = parser.parse_args()
    if not args.no_browser:
        timer = threading.Timer(1, webbrowser.open, args=("http://127.0.0.1:8765",))
        timer.daemon = True
        timer.start()
    uvicorn.run(create_app(), host="127.0.0.1", port=8765, access_log=False)


if __name__ == "__main__":
    main()
