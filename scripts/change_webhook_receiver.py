"""Example receiver for the change webhook (``metadata.watch.webhook``).

Runs next to an rclone mount of tgdcfs. For every call it refreshes the
folders that changed in the mount, and nothing else; then it runs a command
of your choice, for example one that makes the media server scan them.
Only the standard library is needed::

    HOOK_TOKEN=secret python change_webhook_receiver.py \\
        --listen 127.0.0.1:8099 --rclone http://127.0.0.1:5572 \\
        --command '/usr/local/bin/scan-library'

The mount needs ``--rc`` (credentials for it: RCLONE_RC_USER and
RCLONE_RC_PASS). ``--strip`` removes a leading part of the folders for a
mount that does not start at the root (``--strip /media`` for a mount of
``remote:media``).

The command gets the JSON of the call on stdin. It must not restart tgdcfs:
every start is reported as a ``full`` change, so the two would never stop.

``vfs/refresh`` is used on purpose, never ``vfs/forget``: forgetting a
folder cuts off containers that bind-mount something below it.
"""

import argparse
import base64
import hmac
import json
import logging
import os
import queue
import shlex
import subprocess
import threading
import time
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any, Dict, List, Optional

logger = logging.getLogger("change-webhook")

# More folders than this are refreshed as one recursive walk.
MAX_FOLDERS = 200
MAX_BODY = 16 * 1024 * 1024
ATTEMPTS = 6
RETRY_SECONDS = 5.0


class Receiver:
    def __init__(self, rclone: str, strip: str = "", command: Optional[str] = None):
        self._rclone = rclone.rstrip("/")
        self._strip = strip.strip("/")
        self._command = shlex.split(command) if command else None
        # One call after the other: two refreshes of one mount, or two
        # scans, must not overlap.
        self.calls: "queue.Queue[Dict[str, Any]]" = queue.Queue()

    def work(self) -> None:
        while True:
            call = self.calls.get()
            try:
                self.handle(call)
            except Exception as ex:
                logger.error("Giving up on a change: %s", ex)
            finally:
                self.calls.task_done()

    def handle(self, call: Dict[str, Any]) -> None:
        folders = self.folders(call)
        if folders is None:
            self.refresh({"recursive": "true"})
        else:
            # Parents come first, so a new folder is known by its turn.
            for folder in folders:
                self.refresh({"dir": folder} if folder else {})
        logger.info(
            "Refreshed %s", "everything" if folders is None else f"{len(folders)}"
        )
        if self._command:
            # The operator's own command line, not built from the call.
            subprocess.run(  # noqa: S603
                self._command, input=json.dumps(call).encode(), check=True
            )

    def folders(self, call: Dict[str, Any]) -> Optional[List[str]]:
        """Paths inside the mount; ``None`` for all of it."""
        if call.get("full") or len(call.get("folders") or []) > MAX_FOLDERS:
            return None
        res = []
        for folder in call.get("folders") or []:
            path = str(folder).strip("/")
            if self._strip:
                if path != self._strip and not path.startswith(self._strip + "/"):
                    continue
                path = path[len(self._strip) :].strip("/")
            res.append(path)
        return res

    def refresh(self, parameters: Dict[str, str]) -> None:
        request = urllib.request.Request(  # noqa: S310 - the operator's address
            f"{self._rclone}/vfs/refresh",
            data=json.dumps(parameters).encode(),
            headers={"Content-Type": "application/json"},
        )
        if user := os.environ.get("RCLONE_RC_USER"):
            login = f"{user}:{os.environ.get('RCLONE_RC_PASS', '')}".encode()
            request.add_header(
                "Authorization", f"Basic {base64.b64encode(login).decode()}"
            )
        for attempt in range(ATTEMPTS):
            try:
                with urllib.request.urlopen(  # noqa: S310
                    request, timeout=1800
                ) as answer:
                    result = json.load(answer).get("result") or {}
                for path, outcome in result.items():
                    if outcome != "OK":
                        # Gone again since the call was made, most likely.
                        logger.warning("rclone on %r: %s", path, outcome)
                return
            except OSError as ex:
                if attempt + 1 == ATTEMPTS:
                    raise
                logger.warning("rclone does not answer, trying again: %s", ex)
                time.sleep(RETRY_SECONDS * (attempt + 1))


def make_server(host: str, port: int, token: str, receiver: Receiver) -> Any:
    class Handler(BaseHTTPRequestHandler):
        def do_POST(self) -> None:
            expected = f"Bearer {token}".encode()
            given = (self.headers.get("Authorization") or "").encode()
            if not hmac.compare_digest(given, expected):
                return self._answer(401)
            length = int(self.headers.get("Content-Length") or 0)
            if length > MAX_BODY:
                return self._answer(413)
            try:
                call = json.loads(self.rfile.read(length))
            except ValueError:
                return self._answer(400)
            if not isinstance(call, dict):
                return self._answer(400)
            # Answered at once; a recursive refresh takes minutes.
            receiver.calls.put(call)
            return self._answer(202)

        def _answer(self, status: int) -> None:
            self.send_response(status)
            self.send_header("Content-Length", "0")
            self.end_headers()

        def log_message(self, format: str, *args: Any) -> None:
            logger.debug(format, *args)

    return ThreadingHTTPServer((host, port), Handler)


def main() -> None:
    parser = argparse.ArgumentParser(description="Refresh an rclone mount on changes")
    parser.add_argument("--listen", default="127.0.0.1:8099")
    parser.add_argument("--rclone", default="http://127.0.0.1:5572")
    parser.add_argument("--strip", default="")
    parser.add_argument("--command")
    args = parser.parse_args()
    logging.basicConfig(level=logging.INFO, format="%(levelname)s %(message)s")
    token = os.environ.get("HOOK_TOKEN")
    if not token:
        parser.error("set HOOK_TOKEN to the token tgdcfs sends")
    receiver = Receiver(args.rclone, args.strip, args.command)
    threading.Thread(target=receiver.work, daemon=True).start()
    host, _, port = args.listen.rpartition(":")
    make_server(host, int(port), token, receiver).serve_forever()


if __name__ == "__main__":
    main()
