"""A tiny GitHub: the REST calls the ``github_repo`` metadata backend makes,
answered over HTTP from an in-memory git repository.

Lets several backends share one repo through the real PyGithub, with the
two behaviours that matter between instances: a commit that is not on top
of the branch head is refused, and an unchanged ref is answered with 304.
"""

import base64
import datetime
import hashlib
import json
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any, Dict, List, Optional, Tuple
from urllib.parse import parse_qs, unquote, urlsplit

START = datetime.datetime(2026, 1, 1, tzinfo=datetime.timezone.utc)


def _sha(kind: str, data: bytes) -> str:
    return hashlib.sha1(f"{kind} {len(data)}\0".encode() + data).hexdigest()


class FakeGithub:
    NAME = "owner/meta"
    BRANCH = "main"

    def __init__(self) -> None:
        self.lock = threading.RLock()
        self.blobs: Dict[str, bytes] = {}
        self.trees: Dict[str, Dict[str, str]] = {}
        self.commits: Dict[str, dict] = {}
        # Every request as (method, path, status).
        self.requests: List[Tuple[str, str, int]] = []
        self.down = False
        self.head = ""
        self.commit_files({}, "init")
        handler = type("Handler", (_Handler,), {"github": self})
        self.server = ThreadingHTTPServer(("127.0.0.1", 0), handler)
        self.server.daemon_threads = True
        self.url = f"http://127.0.0.1:{self.server.server_port}"
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()

    def close(self) -> None:
        self.server.shutdown()
        self.server.server_close()

    # -- git ---------------------------------------------------------------

    @property
    def files(self) -> Dict[str, str]:
        return self.trees[self.commits[self.head]["tree"]]

    def paths(self) -> List[str]:
        return sorted(self.files)

    def add_blob(self, data: bytes) -> str:
        sha = _sha("blob", data)
        self.blobs[sha] = data
        return sha

    def add_tree(self, files: Dict[str, str]) -> str:
        sha = _sha("tree", json.dumps(sorted(files.items())).encode())
        self.trees[sha] = dict(files)
        return sha

    def add_commit(self, tree: str, parents: List[str], message: str) -> str:
        date = START + datetime.timedelta(minutes=len(self.commits))
        sha = _sha("commit", f"{tree}{parents}{message}{date}".encode())
        self.commits[sha] = {
            "tree": tree,
            "parents": parents,
            "message": message,
            "date": date,
        }
        return sha

    def commit_files(self, files: Dict[str, str], message: str) -> str:
        parents = [self.head] if self.head else []
        self.head = self.add_commit(self.add_tree(files), parents, message)
        return self.head

    def edit(self, changes: Dict[str, Optional[str]], message: str = "edit") -> None:
        """Commit ``path -> content`` (``None`` deletes) from outside."""
        with self.lock:
            files = dict(self.files)
            for path, content in changes.items():
                if content is None:
                    files.pop(path)
                else:
                    files[path] = self.add_blob(content.encode())
            self.commit_files(files, message)

    def messages(self) -> List[str]:
        res, sha = [], self.head
        while sha:
            res.append(self.commits[sha]["message"])
            sha = next(iter(self.commits[sha]["parents"]), "")
        return res

    # -- REST ---------------------------------------------------------------

    def commit_json(self, sha: str) -> dict:
        commit = self.commits[sha]
        date = commit["date"].strftime("%Y-%m-%dT%H:%M:%SZ")
        who = {"name": "x", "email": "x@x", "date": date}
        return {
            "sha": sha,
            "url": f"{self.url}/repos/{self.NAME}/git/commits/{sha}",
            "message": commit["message"],
            "author": who,
            "committer": who,
            "tree": {
                "sha": commit["tree"],
                "url": f"{self.url}/repos/{self.NAME}/git/trees/{commit['tree']}",
            },
            "parents": [{"sha": p} for p in commit["parents"]],
        }

    def tree_json(self, ref: str) -> dict:
        if ref == self.BRANCH:
            ref = self.head
        sha = self.commits[ref]["tree"] if ref in self.commits else ref
        files = self.trees[sha]
        folders = set()
        for path in files:
            while "/" in path:
                path = path.rpartition("/")[0]
                folders.add(path)
        return {
            "sha": sha,
            "truncated": False,
            "tree": [
                {"path": p, "type": "tree", "mode": "040000", "sha": "0"}
                for p in sorted(folders)
            ]
            + [
                {"path": p, "type": "blob", "mode": "100644", "sha": s}
                for p, s in sorted(files.items())
            ],
        }

    def ref_json(self) -> dict:
        return {
            "ref": f"refs/heads/{self.BRANCH}",
            "url": f"{self.url}/repos/{self.NAME}/git/refs/heads/{self.BRANCH}",
            "object": {"sha": self.head, "type": "commit"},
        }

    def handle(
        self, method: str, target: str, etag: Optional[str], body: dict
    ) -> Tuple[int, Any, Dict[str, str]]:
        parts = urlsplit(target)
        query = {k: v[0] for k, v in parse_qs(parts.query).items()}
        base = f"/repos/{self.NAME}"
        path = unquote(parts.path)
        assert path.startswith(base), path
        path = path[len(base) :]

        if path == "":
            return (
                200,
                {
                    "full_name": self.NAME,
                    "name": "meta",
                    "url": f"{self.url}{base}",
                    "created_at": "2026-01-01T00:00:00Z",
                    "pushed_at": "2026-01-01T00:00:00Z",
                    "updated_at": "2026-01-01T00:00:00Z",
                },
                {},
            )
        if path in (f"/git/ref/heads/{self.BRANCH}", f"/git/refs/heads/{self.BRANCH}"):
            if method == "PATCH":
                sha = body["sha"]
                if self.head not in self.commits[sha]["parents"]:
                    return 422, {"message": "Update is not a fast forward"}, {}
                self.head = sha
                return 200, self.ref_json(), {}
            tag = f'"{self.head}"'
            if etag == tag:
                return 304, None, {"ETag": tag}
            return 200, self.ref_json(), {"ETag": tag}
        if path == f"/branches/{self.BRANCH}":
            commit = {"sha": self.head, "commit": self.commit_json(self.head)}
            return 200, {"name": self.BRANCH, "commit": commit}, {}
        if path == "/git/trees" and method == "POST":
            files = dict(self.trees[body["base_tree"]]) if "base_tree" in body else {}
            for item in body["tree"]:
                if "content" in item:
                    files[item["path"]] = self.add_blob(item["content"].encode())
                elif item["sha"] is None:
                    files.pop(item["path"], None)
                else:
                    files[item["path"]] = item["sha"]
            return 201, {"sha": self.add_tree(files), "tree": []}, {}
        if path.startswith("/git/trees/"):
            return 200, self.tree_json(path.rpartition("/")[2]), {}
        if path == "/git/commits" and method == "POST":
            sha = self.add_commit(body["tree"], body["parents"], body["message"])
            return 201, self.commit_json(sha), {}
        if path.startswith("/git/commits/"):
            return 200, self.commit_json(path.rpartition("/")[2]), {}
        if path.startswith("/git/blobs/"):
            data = self.blobs[path.rpartition("/")[2]]
            content = base64.b64encode(data).decode()
            return 200, {"content": content, "encoding": "base64"}, {}
        if path == "/commits":
            return 200, self._history(query.get("path", "")), {}
        if path.startswith("/contents/"):
            return self._contents(method, path[len("/contents/") :], body)
        return 404, {"message": f"no route for {method} {path}"}, {}

    def _history(self, path: str) -> List[dict]:
        def below(sha: str) -> dict:
            files = self.trees[self.commits[sha]["tree"]]
            return {
                p: s for p, s in files.items() if p == path or p.startswith(path + "/")
            }

        res, sha = [], self.head
        while sha:
            parent = next(iter(self.commits[sha]["parents"]), "")
            if below(sha) != (below(parent) if parent else {}):
                res.append({"sha": sha, "commit": self.commit_json(sha)})
            sha = parent
        return res

    def _contents(
        self, method: str, path: str, body: dict
    ) -> Tuple[int, Any, Dict[str, str]]:
        files = dict(self.files)
        if method == "GET":
            if path not in files:
                return 404, {"message": "Not Found"}, {}
            entry = {"path": path, "name": path.rpartition("/")[2], "type": "file"}
            data = base64.b64encode(self.blobs[files[path]]).decode()
            return (
                200,
                {**entry, "sha": files[path], "content": data, "encoding": "base64"},
                {},
            )
        if method == "PUT":
            if path in files:
                return 422, {"message": "sha was not supplied"}, {}
            files[path] = self.add_blob(base64.b64decode(body["content"]))
        else:
            if files.get(path) != body["sha"]:
                return 409, {"message": "does not match"}, {}
            del files[path]
        sha = self.commit_files(files, body["message"])
        return 200, {"commit": self.commit_json(sha), "content": {"path": path}}, {}


class _Handler(BaseHTTPRequestHandler):
    github: FakeGithub
    protocol_version = "HTTP/1.1"

    def _serve(self) -> None:
        github = self.github
        length = int(self.headers.get("Content-Length") or 0)
        body = json.loads(self.rfile.read(length)) if length else {}
        with github.lock:
            status: int
            data: Any
            headers: Dict[str, str]
            if github.down:
                status, data, headers = 404, {"message": "gone"}, {}
            else:
                status, data, headers = github.handle(
                    self.command, self.path, self.headers.get("If-None-Match"), body
                )
            github.requests.append((self.command, self.path, status))
        raw = b"" if data is None else json.dumps(data).encode()
        self.send_response(status)
        for key, value in headers.items():
            self.send_header(key, value)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(raw)))
        self.end_headers()
        self.wfile.write(raw)

    do_GET = do_POST = do_PUT = do_PATCH = do_DELETE = _serve

    def log_message(self, *args: Any) -> None:
        pass
