#!/usr/bin/env python3
"""Rehearses every release, recovery and publishing path with nothing real at stake.

  python3 -m unittest discover -s scripts -p 'test_*.py' -v

GitHub is an in-process API stub backed by a disposable Git repository (refs, tags, ancestry); the registry is a
disposable `registry:3` container plus an in-process error stub. The scripts run as subprocesses with an environment
that holds no credentials and points only at loopback addresses, and every run's transcript is printed.
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import threading
import time
import unittest
import urllib.error
import urllib.request
import uuid
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs, urlsplit

SCRIPTS = Path(__file__).resolve().parent
REPO = "StephanMeijer/vivino-mcp"
CI_PATH = ".github/workflows/ci.yml"
CI_WORKFLOW_ID = 1001
REQUIRED_JOBS = ("quality", "image-smoke-amd64", "image-smoke-arm64")
SOURCE = "https://github.com/StephanMeijer/vivino-mcp"
REGISTRY_IMAGE = "registry:3.1.0@sha256:8a7c1aae9db5028cbc1cfe83e5969d270a50e8bc0b72eef3cc5657542ec383c9"
# Never passed to the scripts: a rehearsal must not be able to reach anything real.
CREDENTIAL_VARS = (
    "GH_TOKEN",
    "GITHUB_TOKEN",
    "GH_ENTERPRISE_TOKEN",
    "IMMUTABLE_RELEASES_TOKEN",
    "REGISTRY_USERNAME",
    "REGISTRY_PASSWORD",
)


def git(repo: Path, *args: str) -> str:
    return subprocess.run(["git", "-C", str(repo), *args], check=True, capture_output=True, text=True).stdout.strip()


def run_script(name: str, args: list[str], env: dict[str, str]) -> subprocess.CompletedProcess[str]:
    clean = {k: v for k, v in os.environ.items() if k not in CREDENTIAL_VARS and not k.startswith("GITHUB_")}
    clean.update(env)
    endpoints = [v for k, v in env.items() if k.endswith("_URL")]
    endpoints += [args[i + 1] for i, a in enumerate(args[:-1]) if a == "--registry-url"]
    for value in endpoints:
        assert urlsplit(value).hostname == "127.0.0.1", f"rehearsals only talk to loopback stubs: {value}"
    result = subprocess.run(
        [sys.executable, str(SCRIPTS / name), *args], capture_output=True, text=True, env=clean, check=False
    )
    print(f"\n$ {name} {' '.join(args)}  -> exit {result.returncode}")
    for line in (result.stdout + result.stderr).splitlines():
        print(f"    {line}")
    return result


# --- Disposable Git history + GitHub API stub ------------------------------------------------------------------------


class FakeGitHub:
    """The slice of the GitHub REST API release.py uses. Refs, tags and ancestry live in a real, throwaway Git
    repository. The runs listing ignores its filters on purpose, so release.py's own checks are what reject a run."""

    def __init__(self, root: Path) -> None:
        self.repo = root / "repo"
        self.repo.mkdir()
        git(self.repo, "init", "-q", "-b", "main")
        for key, value in (("user.name", "Rehearsal"), ("user.email", "rehearsal@invalid"),
                           ("commit.gpgsign", "false"), ("tag.gpgsign", "false")):
            git(self.repo, "config", key, value)
        self.releases: dict[int, dict[str, Any]] = {}
        self.assets: dict[int, dict[str, Any]] = {}
        self.runs: list[dict[str, Any]] = []
        self.jobs: dict[tuple[int, int], list[dict[str, Any]]] = {}
        self.immutable_check: tuple[int, dict[str, Any]] = (200, {"enabled": True, "enforced_by_owner": False})
        # When set, only this bearer token may read the setting (like GitHub's admin-read requirement).
        self.settings_token: str | None = None
        # Answers for the next immutable-releases lookups, before falling back to immutable_check.
        self.immutable_sequence: list[tuple[int, dict[str, Any]]] = []
        self.settings_auth: list[str | None] = []
        # Called (under the lock) right after a tag is created, to model a concurrent change.
        self.after_tag: Any = None
        # Called (under the lock) after each answer is built, so it changes state for later requests only.
        self.after_request: Any = None
        self.publish_immutable = True
        self.faults: list[tuple[str, str, int, bytes | None]] = []
        self.writes: list[tuple[str, str]] = []
        self.storage_auth: list[str | None] = []
        self.next_id = 100
        self.lock = threading.Lock()
        self.server = ThreadingHTTPServer(("127.0.0.1", 0), self._handler())
        self.url = f"http://127.0.0.1:{self.server.server_port}"
        threading.Thread(target=self.server.serve_forever, daemon=True).start()

    def close(self) -> None:
        self.server.shutdown()
        self.server.server_close()

    # Repository state used by the tests.

    def commit(self, version: str = "0.1.0", changelog: bool = True, branch: str = "main") -> str:
        exists = subprocess.run(["git", "-C", str(self.repo), "rev-parse", "-q", "--verify", f"refs/heads/{branch}"],
                                capture_output=True, check=False)
        if exists.returncode == 0:  # an unborn main needs no checkout
            git(self.repo, "checkout", "-q", branch)
        (self.repo / "Cargo.toml").write_text(f'[package]\nname = "vivino-mcp"\nversion = "{version}"\n')
        (self.repo / "CHANGELOG.md").write_text(
            f"# Changelog\n\n## [{version}] - 2026-12-17\n\n- Rehearsal.\n" if changelog else "# Changelog\n"
        )
        (self.repo / "NOTE").write_text(uuid.uuid4().hex)
        git(self.repo, "add", "-A")
        git(self.repo, "commit", "-q", "-m", f"rehearsal {version}")
        return git(self.repo, "rev-parse", "HEAD")

    def tag(self, name: str) -> str | None:
        found = subprocess.run(["git", "-C", str(self.repo), "rev-parse", "-q", "--verify", f"refs/tags/{name}"],
                               capture_output=True, text=True, check=False)
        return found.stdout.strip() or None

    def ci_run(self, sha: str, attempt: int = 1, jobs: dict[str, str] | None = None, **fields: Any) -> int:
        with self.lock:
            self.next_id += 1
            run_id = self.next_id
        run = {
            "id": run_id, "run_attempt": attempt, "workflow_id": CI_WORKFLOW_ID, "path": CI_PATH, "event": "push",
            "head_branch": "main", "head_sha": sha, "status": "completed", "conclusion": "success",
            "repository": {"full_name": REPO}, "head_repository": {"full_name": REPO},
        }
        run.update(fields)
        self.runs.append(run)
        conclusions = {name: "success" for name in (*REQUIRED_JOBS, "release-rehearsal", "audit")}
        conclusions.update(jobs or {})
        self.jobs[(run_id, attempt)] = [
            {"name": n, "conclusion": c, "run_attempt": attempt, "head_sha": sha}
            for n, c in conclusions.items() if c is not None
        ]
        return run_id

    def fault(self, method: str, pattern: str, status: int, body: bytes | None = None) -> None:
        """The next `method` request whose path matches `pattern` answers `status` (and `body`) instead."""
        self.faults.append((method, pattern, status, body))

    # HTTP.

    def _handler(self) -> type[BaseHTTPRequestHandler]:
        fake = self

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *args: Any) -> None:
                pass

            def _send(self, status: int, body: Any = None, headers: dict[str, str] | None = None) -> None:
                data = b"" if body is None else body if isinstance(body, bytes) else json.dumps(body).encode()
                self.send_response(status)
                for key, value in (headers or {}).items():
                    self.send_header(key, value)
                if body is not None and not isinstance(body, bytes):
                    self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(data)))
                self.end_headers()
                self.wfile.write(data)

            def _any(self) -> None:
                length = int(self.headers.get("Content-Length") or 0)
                raw = self.rfile.read(length) if length else b""
                with fake.lock:
                    for i, (method, pattern, status, body) in enumerate(fake.faults):
                        if method == self.command and re.search(pattern, self.path):
                            del fake.faults[i]
                            return self._send(status, body if body is not None else {"message": "injected fault"})
                    if self.command in ("POST", "PATCH", "PUT", "DELETE"):
                        fake.writes.append((self.command, self.path))
                    status, body, headers = fake.route(self.command, self.path, raw, self.headers)
                    if body is not None and not isinstance(body, bytes):
                        body = json.dumps(body).encode()
                        headers = {**(headers or {}), "Content-Type": "application/json"}
                    if fake.after_request:
                        fake.after_request(self.command, self.path)
                self._send(status, body, headers)

            do_GET = do_POST = do_PATCH = do_PUT = do_DELETE = _any

        return Handler

    def route(self, method: str, path: str, raw: bytes, headers: Any) -> tuple[int, Any, dict[str, str] | None]:
        parts = urlsplit(path)
        p, query = parts.path, parse_qs(parts.query)
        base = f"/repos/{REPO}"
        payload = json.loads(raw) if raw and headers.get("Content-Type", "").startswith("application/json") else None
        missing = (404, {"message": "Not Found"}, None)

        if method == "GET" and p == f"{base}/immutable-releases":
            self.settings_auth.append(headers.get("Authorization"))
            if self.settings_token and headers.get("Authorization") != f"Bearer {self.settings_token}":
                return 403, {"message": "Resource not accessible by integration"}, None
            status, body = self.immutable_sequence.pop(0) if self.immutable_sequence else self.immutable_check
            return status, body, None
        if method == "GET" and p == f"{base}/actions/workflows/ci.yml":
            return 200, {"id": CI_WORKFLOW_ID, "path": CI_PATH, "state": "active"}, None
        if method == "GET" and p == f"{base}/actions/workflows/{CI_WORKFLOW_ID}/runs":
            return 200, {"total_count": len(self.runs), "workflow_runs": self.runs}, None
        if m := re.fullmatch(rf"{base}/actions/runs/(\d+)/attempts/(\d+)(/jobs)?", p):
            key = (int(m[1]), int(m[2]))
            run = next((r for r in self.runs if (r["id"], r["run_attempt"]) == key), None)
            if run is None:
                return missing
            return (200, {"jobs": self.jobs[key]}, None) if m[3] else (200, run, None)
        if method == "GET" and p == f"{base}/git/ref/heads/main":
            sha = git(self.repo, "rev-parse", "refs/heads/main")
            return 200, {"ref": "refs/heads/main", "object": {"type": "commit", "sha": sha}}, None
        if method == "GET" and (m := re.fullmatch(rf"{base}/git/ref/tags/(.+)", p)):
            sha = self.tag(m[1])
            if sha is None:
                return missing
            return 200, {"ref": f"refs/tags/{m[1]}", "object": {"type": "commit", "sha": sha}}, None
        if method == "POST" and p == f"{base}/git/refs":
            ref, sha = payload["ref"], payload["sha"]
            if self.tag(ref.removeprefix("refs/tags/")):
                return 422, {"message": "Reference already exists"}, None
            git(self.repo, "update-ref", ref, sha)
            if self.after_tag:
                self.after_tag()
            return 201, {"ref": ref, "object": {"type": "commit", "sha": sha}}, None
        if method == "GET" and (m := re.fullmatch(rf"{base}/compare/([0-9a-f]+)\.\.\.main", p)):
            head = git(self.repo, "rev-parse", "main")
            ok = subprocess.run(["git", "-C", str(self.repo), "cat-file", "-e", f"{m[1]}^{{commit}}"], check=False)
            if ok.returncode:
                return missing
            merge_base = git(self.repo, "merge-base", m[1], head)
            ancestor = merge_base == m[1]
            status = "identical" if m[1] == head else "ahead" if ancestor else "diverged"
            return 200, {"status": status, "merge_base_commit": {"sha": merge_base}}, None
        if method == "GET" and p == f"{base}/releases":
            page = int(query.get("page", ["1"])[0])
            listed = sorted(self.releases.values(), key=lambda r: -r["id"]) if page == 1 else []
            return 200, listed, None
        if method == "POST" and p == f"{base}/releases":
            if not payload.get("draft"):
                return 422, {"message": "rehearsal only expects drafts"}, None
            self.next_id += 1
            rid = self.next_id
            release = {
                "id": rid, "tag_name": payload["tag_name"], "target_commitish": payload["target_commitish"],
                "name": payload["name"], "body": payload["body"], "draft": True, "immutable": False,
                "upload_url": f"{self.url}/uploads/repos/{REPO}/releases/{rid}/assets{{?name,label}}",
                "html_url": f"{self.url}/releases/{rid}",
            }
            self.releases[rid] = release
            return 201, release, None
        if method == "GET" and (m := re.fullmatch(rf"{base}/releases/tags/(.+)", p)):
            found = [r for r in self.releases.values() if r["tag_name"] == m[1] and not r["draft"]]
            return (200, found[0], None) if found else missing
        if m := re.fullmatch(rf"{base}/releases/(\d+)", p):
            release = self.releases.get(int(m[1]))
            if release is None:
                return missing
            if method == "GET":
                return 200, release, None
            if method == "DELETE":
                del self.releases[int(m[1])]
                return 204, None, None
            if method == "PATCH" and payload.get("draft") is False:
                release.update({k: payload[k] for k in ("tag_name", "target_commitish") if k in payload})
                if not self.tag(release["tag_name"]):  # GitHub would create it from target_commitish
                    git(self.repo, "update-ref", f"refs/tags/{release['tag_name']}", release["target_commitish"])
                release.update(draft=False, immutable=self.publish_immutable)
                return 200, release, None
        if method == "GET" and (m := re.fullmatch(rf"{base}/releases/(\d+)/assets", p)):
            if int(m[1]) not in self.releases:
                return missing
            listed = [{"id": aid, "name": a["name"], "url": f"{self.url}{base}/releases/assets/{aid}"}
                      for aid, a in self.assets.items() if a["release"] == int(m[1])]
            return 200, listed, None
        if method == "POST" and (m := re.fullmatch(rf"/uploads{base}/releases/(\d+)/assets", p)):
            rid, name = int(m[1]), query["name"][0]
            if any(a["release"] == rid and a["name"] == name for a in self.assets.values()):
                return 422, {"message": "already_exists"}, None
            self.next_id += 1
            self.assets[self.next_id] = {"release": rid, "name": name, "content": raw}
            return 201, {"id": self.next_id, "name": name}, None
        if method == "GET" and (m := re.fullmatch(rf"{base}/releases/assets/(\d+)", p)):
            return 302, None, {"Location": f"{self.url}/storage/{m[1]}"}
        if method == "GET" and (m := re.fullmatch(r"/storage/(\d+)", p)):
            self.storage_auth.append(headers.get("Authorization"))
            asset = self.assets.get(int(m[1]))
            return (200, asset["content"], {"Content-Type": "application/octet-stream"}) if asset else missing
        return 400, {"message": f"rehearsal stub has no route for {method} {path}"}, None


class ReleaseRehearsal(unittest.TestCase):
    def setUp(self) -> None:
        self.root = Path(tempfile.mkdtemp(prefix="vivino-rehearsal-"))
        self.gh = FakeGitHub(self.root)
        self.addCleanup(shutil.rmtree, self.root, ignore_errors=True)
        self.addCleanup(self.gh.close)
        self.gate = "true"

    def run_mode(self, *args: str, **extra_env: str) -> subprocess.CompletedProcess[str]:
        """Runs release.py; the source checkout is the disposable repository at --sha."""
        args_list = list(args)
        if "--source-dir" in args_list:
            sha = args_list[args_list.index("--sha") + 1]
            git(self.gh.repo, "checkout", "-q", "--detach", sha)
        output = self.root / "github-output"
        output.write_text("")
        env = {"GITHUB_API_URL": self.gh.url, "GITHUB_REPOSITORY": REPO, "VIVINO_RELEASE_ENABLED": self.gate,
               "GITHUB_OUTPUT": str(output), **extra_env}
        result = run_script("release.py", args_list, env)
        result.outputs = dict(line.split("=", 1) for line in output.read_text().splitlines())  # type: ignore[attr-defined]
        return result

    def release(self, version: str, sha: str, mode: str = "release", **env: str) -> subprocess.CompletedProcess[str]:
        return self.run_mode(mode, "--version", version, "--sha", sha, "--source-dir", str(self.gh.repo), **env)

    def refused(self, result: subprocess.CompletedProcess[str], reason: str) -> None:
        self.assertEqual(result.returncode, 1, result.stdout + result.stderr)
        self.assertIn("refused:", result.stderr)
        self.assertIn(reason, result.stderr)

    def published(self, version: str) -> dict[str, Any]:
        found = [r for r in self.gh.releases.values() if r["tag_name"] == f"v{version}" and not r["draft"]]
        self.assertEqual(len(found), 1)
        return found[0]

    def drafts(self) -> list[dict[str, Any]]:
        return [r for r in self.gh.releases.values() if r["draft"]]

    # Fresh releases.

    def test_exact_sha_with_trusted_ci_releases(self) -> None:
        sha = self.gh.commit()
        run_id = self.gh.ci_run(sha)
        result = self.release("0.1.0", sha)
        self.assertEqual(result.returncode, 0)
        self.assertEqual(result.outputs["sha"], sha)
        release = self.published("0.1.0")
        self.assertTrue(release["immutable"])
        self.assertEqual(self.gh.tag("v0.1.0"), sha)
        record = {"repository": REPO, "version": "0.1.0", "tag": "v0.1.0", "sha": sha, "ci_run_id": run_id,
                  "ci_run_attempt": 1}
        (asset,) = [a for a in self.gh.assets.values() if a["release"] == release["id"]]
        self.assertEqual((asset["name"], json.loads(asset["content"])), ("release-source.json", record))
        self.assertIn(json.dumps(record, sort_keys=True), release["body"])
        self.assertEqual(set(self.gh.storage_auth), {None}, "the token must never go to asset storage")
        # Writes happened in the planned order: draft, asset, tag, publish.
        self.assertEqual([w[0] for w in self.gh.writes], ["POST", "POST", "POST", "PATCH"])
        self.assertIn("/git/refs", self.gh.writes[2][1])

        # The published record is what publishing reads, without writing anything.
        writes = len(self.gh.writes)
        self.assertEqual(self.run_mode("provenance", "--version", "0.1.0").outputs["sha"], sha)
        self.assertEqual(len(self.gh.writes), writes)
        # A second release of the same version is refused.
        self.refused(self.release("0.1.0", sha), "tag v0.1.0 already exists")

    def test_gate_off_refuses_every_mode_before_any_request_writes(self) -> None:
        sha = self.gh.commit()
        self.gh.ci_run(sha)
        self.gate = "false"
        for result in (
            self.release("0.1.0", sha),
            self.release("0.1.0", sha, "resume-release"),
            self.run_mode("cleanup-draft", "--version", "0.1.0", "--sha", sha, "--release-id", "1",
                          "--confirm", "delete-draft-1"),
            self.run_mode("provenance", "--version", "0.1.0"),
        ):
            self.refused(result, "VIVINO_RELEASE_ENABLED is not 'true'")
        self.assertEqual(self.gh.writes, [])

    def test_untrusted_or_mismatched_ci_runs_are_refused_before_writes(self) -> None:
        sha = self.gh.commit()
        other = self.gh.commit()  # main is now `other`; release `other`, CI runs claim various things
        cases = {
            "another workflow": ({"workflow_id": 9}, "workflow_id"),
            "another workflow file": ({"path": ".github/workflows/release.yml"}, "path"),
            "a fork's run": ({"head_repository": {"full_name": "someone/vivino-mcp"}}, "head_repository"),
            "another repository": ({"repository": {"full_name": "someone/vivino-mcp"}}, "repository"),
            "a pull request": ({"event": "pull_request"}, "event"),
            "another branch": ({"head_branch": "feature"}, "head_branch"),
            "another SHA": ({"head_sha": sha}, "head_sha"),
            "a failed run": ({"conclusion": "failure"}, "conclusion"),
            "an unfinished run": ({"status": "in_progress", "conclusion": None}, "status"),
        }
        for case, (fields, reason) in cases.items():
            with self.subTest(case):
                self.gh.runs.clear()
                self.gh.ci_run(other, **fields)
                self.refused(self.release("0.1.0", other), reason)
        self.assertEqual(self.gh.writes, [])

    def test_skipped_missing_or_failed_required_jobs_are_refused(self) -> None:
        sha = self.gh.commit()
        for case, jobs in {
            "skipped arm64 smoke": {"image-smoke-arm64": "skipped"},
            "missing amd64 smoke": {"image-smoke-amd64": None},
            "failed quality": {"quality": "failure"},
        }.items():
            with self.subTest(case):
                self.gh.runs.clear()
                self.gh.ci_run(sha, jobs=jobs)
                self.refused(self.release("0.1.0", sha), "image-smoke" if "smoke" in case else "quality")
        self.assertEqual(self.gh.writes, [])

    def test_source_must_be_current_main_with_matching_version_and_changelog(self) -> None:
        old = self.gh.commit()
        self.gh.ci_run(old)
        head = self.gh.commit(changelog=False)
        self.gh.ci_run(head)
        self.refused(self.release("0.1.0", old), "is not current main")
        self.refused(self.release("0.1.0", head), "no '## [0.1.0]' section")
        self.refused(self.release("0.2.0", head), "has version '0.1.0', not '0.2.0'")
        self.refused(self.run_mode("release", "--version", "v0.1", "--sha", head, "--source-dir", "."),
                     "MAJOR.MINOR.PATCH")
        self.assertEqual(self.gh.writes, [])

    def test_immutable_releases_must_be_affirmatively_on_before_tagging_or_publishing(self) -> None:
        sha = self.gh.commit()
        self.gh.ci_run(sha)
        for check, reason in (
            ((200, {"enabled": False, "enforced_by_owner": False}), "immutable releases are not enabled"),
            ((404, {"message": "Not Found"}), "immutable releases are not enabled"),
            ((403, {"message": "Resource not accessible by integration"}), "cannot confirm immutable releases"),
            ((500, {"message": "oops"}), "immutable releases lookup answered 500"),
        ):
            self.gh.immutable_check = check
            self.refused(self.release("0.1.0", sha), reason)
        self.assertEqual(self.gh.writes, [])

        # A draft with its provenance but no tag: resume refuses too, leaving it unpublished and untagged.
        self.gh.immutable_check = (200, {"enabled": True, "enforced_by_owner": False})
        self.gh.fault("POST", r"/git/refs$", 500)
        self.refused(self.release("0.1.0", sha), "answered 500")
        self.gh.immutable_check = (404, {"message": "Not Found"})
        self.refused(self.release("0.1.0", sha, "resume-release"), "immutable releases are not enabled")
        self.assertIsNone(self.gh.tag("v0.1.0"))
        self.assertEqual(len(self.drafts()), 1)
        self.assertFalse([w for w in self.gh.writes if w[0] == "PATCH"])

        # Only a settings-reading token may ask: without it, refused; with IMMUTABLE_RELEASES_TOKEN, it proceeds.
        self.gh.immutable_check = (200, {"enabled": True, "enforced_by_owner": False})
        self.gh.settings_token = "rehearsal-settings-token"
        self.refused(self.release("0.1.0", sha, "resume-release"), "are enabled (403)")
        ok = self.release("0.1.0", sha, "resume-release", IMMUTABLE_RELEASES_TOKEN="rehearsal-settings-token")
        self.assertEqual(ok.returncode, 0)
        self.assertTrue(self.published("0.1.0")["immutable"])

    def test_a_release_that_still_publishes_mutable_is_caught_and_never_imaged(self) -> None:
        sha = self.gh.commit()
        self.gh.ci_run(sha)
        self.gh.publish_immutable = False  # the setting said enabled, the release did not honor it
        self.refused(self.release("0.1.0", sha), "is NOT immutable")
        self.refused(self.run_mode("provenance", "--version", "0.1.0"), "is not immutable")

    def test_draft_retargeted_while_tagging_is_never_published(self) -> None:
        sha = self.gh.commit()
        self.gh.ci_run(sha)

        def retarget() -> None:
            for release in self.gh.releases.values():
                release["tag_name"] = "v0.1.1"

        self.gh.after_tag = retarget
        self.refused(self.release("0.1.0", sha), "is no longer the matching draft for v0.1.0")
        self.assertFalse([w for w in self.gh.writes if w[0] == "PATCH"])
        self.assertTrue(all(r["draft"] for r in self.gh.releases.values()))

    def test_draft_retargeted_after_tagging_is_refused_or_published_only_as_approved(self) -> None:
        sha = self.gh.commit()
        self.gh.ci_run(sha)
        rid: list[int] = []

        def retarget_after(method: str, path: str) -> None:
            # Every time the tag is read once it exists (inside finish, before the draft's last read).
            if method == "GET" and "/git/ref/tags/v0.1.0" in path and self.gh.tag("v0.1.0"):
                for release in self.gh.releases.values():
                    release["tag_name"] = "v0.1.1"

        self.gh.after_request = retarget_after
        self.refused(self.release("0.1.0", sha), "is no longer the matching draft for v0.1.0")
        self.assertFalse([w for w in self.gh.writes if w[0] == "PATCH"])
        self.assertIsNone(self.gh.tag("v0.1.1"))

        # Retargeted after the very last read: the publish request itself names the approved tag and commit.
        for release in self.gh.releases.values():
            release["tag_name"] = "v0.1.0"
            rid.append(release["id"])

        def retarget_after_last_read(method: str, path: str) -> None:
            if method == "GET" and path.endswith(f"/releases/{rid[0]}") and self.gh.tag("v0.1.0"):
                self.gh.releases[rid[0]]["tag_name"] = "v0.1.1"

        self.gh.after_request = retarget_after_last_read
        self.assertEqual(self.release("0.1.0", sha, "resume-release").returncode, 0)
        self.assertEqual(self.published("0.1.0")["target_commitish"], sha)
        self.assertIsNone(self.gh.tag("v0.1.1"))

    def test_provenance_or_tag_changing_at_the_publication_boundary_blocks_publishing(self) -> None:
        for case in ("asset removed", "asset replaced", "tag moved"):
            with self.subTest(case):
                self.setUp()
                sha = self.gh.commit()
                self.gh.ci_run(sha)
                stray = self.gh.commit()
                git(self.gh.repo, "update-ref", "refs/heads/main", sha)
                git(self.gh.repo, "checkout", "-q", "--detach", sha)

                def change_during_settings_lookup(method: str, path: str, case: str = case, stray: str = stray) -> None:
                    # Only once the tag exists, i.e. during finish()'s immutability lookup.
                    if not (path.endswith("/immutable-releases") and self.gh.tag("v0.1.0")):
                        return
                    if case == "asset removed":
                        self.gh.assets.clear()
                    elif case == "asset replaced":
                        for asset in self.gh.assets.values():
                            asset["content"] = asset["content"].replace(b'"ci_run_attempt": 1', b'"ci_run_attempt": 2')
                    else:
                        git(self.gh.repo, "update-ref", "refs/tags/v0.1.0", stray)

                self.gh.after_request = change_during_settings_lookup
                reason = "does not point to" if case == "tag moved" else "changed or disappeared before publishing"
                self.refused(self.release("0.1.0", sha), reason)
                self.assertFalse([w for w in self.gh.writes if w[0] == "PATCH"], "no publish request")
                self.assertTrue(all(r["draft"] is True for r in self.gh.releases.values()))

    def test_immutability_is_rechecked_at_each_write_boundary(self) -> None:
        sha = self.gh.commit()
        self.gh.ci_run(sha)
        self.gh.fault("POST", r"/git/refs$", 500)  # leave a draft with provenance and no tag
        self.refused(self.release("0.1.0", sha), "answered 500")
        enabled, disabled = (200, {"enabled": True}), (200, {"enabled": False})
        # Enabled when resume starts, disabled by the time it would create the tag.
        self.gh.immutable_sequence = [enabled, disabled]
        self.refused(self.release("0.1.0", sha, "resume-release"), "immutable releases are not enabled")
        self.assertIsNone(self.gh.tag("v0.1.0"))
        # Enabled through tagging, disabled right before publishing.
        self.gh.immutable_sequence = [enabled, enabled, disabled]
        self.refused(self.release("0.1.0", sha, "resume-release"), "immutable releases are not enabled")
        self.assertEqual(self.gh.tag("v0.1.0"), sha)
        self.assertFalse([w for w in self.gh.writes if w[0] == "PATCH"])
        self.assertEqual(self.release("0.1.0", sha, "resume-release").returncode, 0)

    def test_an_exported_settings_token_never_reaches_a_rehearsal(self) -> None:
        sha = self.gh.commit()
        self.gh.ci_run(sha)
        self.gh.settings_token = "rehearsal-settings-token"
        saved = os.environ.get("IMMUTABLE_RELEASES_TOKEN")
        os.environ["IMMUTABLE_RELEASES_TOKEN"] = "ambient-sentinel"
        try:
            self.refused(self.release("0.1.0", sha), "are enabled (403)")
            ok = self.release("0.1.0", sha, IMMUTABLE_RELEASES_TOKEN="rehearsal-settings-token")
        finally:
            if saved is None:
                del os.environ["IMMUTABLE_RELEASES_TOKEN"]
            else:
                os.environ["IMMUTABLE_RELEASES_TOKEN"] = saved
        self.assertEqual(ok.returncode, 0)
        self.assertNotIn("Bearer ambient-sentinel", self.gh.settings_auth)

    def test_retry_never_uploads_provenance_to_a_draft_changed_during_checks(self) -> None:
        sha = self.gh.commit()
        self.gh.ci_run(sha)
        self.gh.fault("POST", r"/uploads/", 503)  # leave an assetless draft
        self.refused(self.release("0.1.0", sha), "answered 503")
        (draft,) = self.drafts()
        original = draft["body"]
        for case, change in (
            ("marker edited", lambda d: d.update(body=original.replace(sha, "d" * 40))),
            ("retargeted", lambda d: d.update(tag_name="v0.1.1")),
            ("published", lambda d: d.update(draft=False)),
        ):
            with self.subTest(case):
                draft.update(body=original, tag_name="v0.1.0", draft=True)

                def change_during_ci(method: str, path: str, change=change) -> None:
                    # The retry verifies the draft's recorded CI attempt; the draft changes right after.
                    if method == "GET" and "/attempts/" in path and path.endswith("/jobs?per_page=100"):
                        change(draft)

                self.gh.after_request = change_during_ci
                self.refused(self.release("0.1.0", sha), "is no longer the matching draft for v0.1.0")
                self.assertFalse(self.gh.assets, "no provenance uploaded")
        self.assertEqual(len([w for w in self.gh.writes if "/uploads/" in w[1]]), 0)
        self.assertIsNone(self.gh.tag("v0.1.0"))

    def test_main_advancing_during_ci_verification_blocks_draft_and_upload(self) -> None:
        sha = self.gh.commit()
        self.gh.ci_run(sha)
        advanced: list[str] = []

        def advance_during_ci(method: str, path: str) -> None:
            # main moves on while CI is being verified; the draft (if any) is left untouched.
            if method == "GET" and path.endswith("/jobs?per_page=100") and not advanced:
                advanced.append(self.gh.commit())

        # Fresh run: no draft is created.
        self.gh.after_request = advance_during_ci
        self.refused(self.release("0.1.0", sha), "before creating the draft")
        self.assertEqual(self.gh.releases, {})
        self.assertEqual(self.gh.writes, [])

        # Retry of an assetless draft: no provenance upload, no tag, and the draft stays eligible for cleanup.
        git(self.gh.repo, "update-ref", "refs/heads/main", sha)
        git(self.gh.repo, "checkout", "-q", "--detach", sha)
        self.gh.after_request = None
        self.gh.fault("POST", r"/uploads/", 503)
        self.refused(self.release("0.1.0", sha), "answered 503")
        (draft,) = self.drafts()
        writes = list(self.gh.writes)
        advanced.clear()
        self.gh.after_request = advance_during_ci
        self.refused(self.release("0.1.0", sha), "before uploading provenance")
        self.assertEqual(self.gh.writes, writes, "no upload or tag request")
        self.assertFalse(self.gh.assets)
        self.assertIsNone(self.gh.tag("v0.1.0"))
        self.gh.after_request = None
        rid = str(draft["id"])
        cleanup = self.run_mode("cleanup-draft", "--version", "0.1.0", "--sha", sha, "--release-id", rid,
                                "--confirm", f"delete-draft-{rid}")
        self.assertEqual(cleanup.returncode, 0)
        self.assertNotIn(draft["id"], self.gh.releases)

    def test_retry_keeps_the_drafts_ci_attempt_after_ci_reruns(self) -> None:
        sha = self.gh.commit()
        original = self.gh.ci_run(sha)
        self.gh.fault("POST", r"/uploads/", 503)
        self.refused(self.release("0.1.0", sha), "answered 503")
        self.gh.ci_run(sha)  # CI ran again for the same commit: a newer successful run exists
        result = self.release("0.1.0", sha)
        self.assertEqual(result.returncode, 0)
        self.assertIn(f"CI: run {original} attempt 1", result.stdout)
        (asset,) = self.gh.assets.values()
        self.assertEqual(json.loads(asset["content"])["ci_run_id"], original)

    def test_moved_tag_with_same_cargo_version_is_refused(self) -> None:
        stale = self.gh.commit()
        git(self.gh.repo, "update-ref", "refs/tags/v0.1.0", stale)
        sha = self.gh.commit()  # same Cargo version, newer commit
        self.gh.ci_run(sha)
        self.refused(self.release("0.1.0", sha), f"tag v0.1.0 already exists at {stale}")
        self.assertEqual(self.gh.writes, [])
        self.assertEqual(self.gh.tag("v0.1.0"), stale)

    # Recovery.

    def test_failure_after_tagging_while_main_advances_resumes_at_the_approved_sha(self) -> None:
        sha = self.gh.commit()
        self.gh.ci_run(sha)
        self.gh.fault("PATCH", r"/releases/\d+$", 502)
        self.refused(self.release("0.1.0", sha), "answered 502")
        self.assertEqual(self.gh.tag("v0.1.0"), sha)
        self.assertEqual(len(self.drafts()), 1)

        newer = self.gh.commit()  # main advances
        self.gh.ci_run(newer)
        self.refused(self.release("0.1.0", sha), "is not current main")
        self.refused(self.release("0.1.0", newer), "tag v0.1.0 already exists")  # never substitutes newer main
        result = self.release("0.1.0", sha, "resume-release")
        self.assertEqual(result.returncode, 0)
        self.assertEqual(self.gh.tag("v0.1.0"), sha)
        self.assertEqual(self.published("0.1.0")["target_commitish"], sha)

    def test_resume_refuses_a_tag_that_points_elsewhere_or_a_sha_off_main(self) -> None:
        self.gh.commit()
        sha = self.gh.commit()
        self.gh.ci_run(sha)
        self.gh.fault("POST", r"/git/refs$", 500)
        self.refused(self.release("0.1.0", sha), "answered 500")
        stray = self.gh.commit()
        git(self.gh.repo, "update-ref", "refs/tags/v0.1.0", stray)
        self.refused(self.release("0.1.0", sha, "resume-release"), f"points to {stray}")
        git(self.gh.repo, "update-ref", "-d", "refs/tags/v0.1.0")

        # The same draft, but the approved commit is no longer in main's history (main was rewritten).
        git(self.gh.repo, "checkout", "-q", "-B", "main", f"{sha}~1")
        self.gh.commit()
        self.refused(self.release("0.1.0", sha, "resume-release"), "is not in main's history")
        self.assertFalse(any(not r["draft"] for r in self.gh.releases.values()))

    def test_provenance_upload_failure_before_main_advances_retries_the_same_draft(self) -> None:
        sha = self.gh.commit()
        self.gh.ci_run(sha)
        self.gh.fault("POST", r"/uploads/", 503)
        self.refused(self.release("0.1.0", sha), "uploading release-source.json answered 503")
        self.assertEqual(len(self.drafts()), 1)
        self.assertIsNone(self.gh.tag("v0.1.0"))
        self.refused(self.release("0.1.0", sha, "resume-release"), "missing or does not match")

        result = self.release("0.1.0", sha)  # still current main: retry reuses the matching draft
        self.assertEqual(result.returncode, 0)
        self.assertIn("retrying matching draft", result.stdout)
        self.assertEqual(len(self.gh.releases), 1)
        self.assertEqual(self.gh.tag("v0.1.0"), sha)

    def test_provenance_upload_failure_after_main_advances_needs_confirmed_cleanup(self) -> None:
        sha = self.gh.commit()
        self.gh.ci_run(sha)
        self.gh.fault("POST", r"/uploads/", 503)
        self.refused(self.release("0.1.0", sha), "answered 503")
        (draft,) = self.drafts()
        rid = str(draft["id"])

        # Still current: cleanup refuses and says to retry instead.
        self.refused(self.run_mode("cleanup-draft", "--version", "0.1.0", "--sha", sha, "--release-id", rid,
                                   "--confirm", f"delete-draft-{rid}"), "rerun release")
        newer = self.gh.commit()
        self.gh.ci_run(newer)
        self.refused(self.release("0.1.0", sha), "is not current main")
        self.refused(self.release("0.1.0", sha, "resume-release"), "missing or does not match")
        self.refused(self.release("0.1.0", newer), "has a different marker")
        self.refused(self.run_mode("cleanup-draft", "--version", "0.1.0", "--sha", sha, "--release-id", rid),
                     "confirm must be exactly")
        self.refused(self.run_mode("cleanup-draft", "--version", "0.1.0", "--sha", newer, "--release-id", rid,
                                   "--confirm", f"delete-draft-{rid}"), "has a different marker")
        self.assertIn(int(rid), self.gh.releases)

        result = self.run_mode("cleanup-draft", "--version", "0.1.0", "--sha", sha, "--release-id", rid,
                               "--confirm", f"delete-draft-{rid}")
        self.assertEqual(result.returncode, 0)
        self.assertNotIn(int(rid), self.gh.releases)
        # Starting over takes the new SHA with its own successful CI.
        self.assertEqual(self.release("0.1.0", newer).returncode, 0)
        self.assertEqual(self.gh.tag("v0.1.0"), newer)

    def test_cleanup_refuses_a_marker_that_differs_beyond_version_and_sha(self) -> None:
        sha = self.gh.commit()
        self.gh.ci_run(sha)
        self.gh.fault("POST", r"/uploads/", 503)  # draft without provenance or tag
        self.refused(self.release("0.1.0", sha), "answered 503")
        (draft,) = self.drafts()
        rid = str(draft["id"])
        self.gh.commit()  # superseded, so only the marker stands between cleanup and DELETE
        body = draft["body"]
        record = json.loads(re.search(r"<!-- vivino-mcp-release: (\{.*?\}) -->", body)[1])
        cleanup = ("cleanup-draft", "--version", "0.1.0", "--sha", sha, "--release-id", rid,
                   "--confirm", f"delete-draft-{rid}")
        for case, change in (
            ("another repository", {"repository": "someone/vivino-mcp"}),
            ("another tag", {"tag": "v9.9.9"}),
            ("no CI run", {"ci_run_id": None}),
            ("text CI attempt", {"ci_run_attempt": "1"}),
            ("boolean CI run", {"ci_run_id": True}),
            ("boolean CI attempt", {"ci_run_attempt": False}),
            ("zero CI run", {"ci_run_id": 0}),
            ("negative CI attempt", {"ci_run_attempt": -1}),
        ):
            with self.subTest(case):
                changed = json.dumps({**record, **change}, sort_keys=True)
                draft["body"] = re.sub(r"<!-- vivino-mcp-release: .*? -->", f"<!-- vivino-mcp-release: {changed} -->",
                                       body)
                self.refused(self.run_mode(*cleanup), "marker")
        self.assertIn(int(rid), self.gh.releases)
        self.assertFalse([w for w in self.gh.writes if w[0] == "DELETE"])

    def test_cleanup_needs_confirmed_answers_before_delete(self) -> None:
        sha = self.gh.commit()
        self.gh.ci_run(sha)
        self.gh.fault("POST", r"/uploads/", 503)  # draft without provenance or tag
        self.refused(self.release("0.1.0", sha), "answered 503")
        (draft,) = self.drafts()
        rid = str(draft["id"])
        self.gh.commit()  # superseded
        cleanup = ("cleanup-draft", "--version", "0.1.0", "--sha", sha, "--release-id", rid,
                   "--confirm", f"delete-draft-{rid}")
        for case, (method, pattern, status, body), reason in (
            ("empty asset list body", ("GET", r"/assets\?", 200, b""), "not a list of objects"),
            ("object instead of asset list", ("GET", r"/assets\?", 200, b"{}"), "not a list of objects"),
            ("null main SHA", ("GET", r"/git/ref/heads/main$", 200,
                               b'{"ref":"refs/heads/main","object":{"type":"commit","sha":null}}'),
             "main lookup answered an unexpected ref"),
            ("main ref without object", ("GET", r"/git/ref/heads/main$", 200, b'{"ref":"refs/heads/main"}'),
             "main lookup answered an unexpected ref"),
        ):
            with self.subTest(case):
                self.gh.fault(method, pattern, status, body)
                self.refused(self.run_mode(*cleanup), reason)
        for flag in ("false", 1, None):
            with self.subTest(draft=flag):
                self.gh.releases[int(rid)]["draft"] = flag
                self.refused(self.run_mode(*cleanup), "is not an unpublished draft")
        self.assertFalse([w for w in self.gh.writes if w[0] == "DELETE"])
        # Control: with well-formed answers the same cleanup goes through.
        self.gh.releases[int(rid)]["draft"] = True
        self.assertEqual(self.run_mode(*cleanup).returncode, 0)
        self.assertNotIn(int(rid), self.gh.releases)

    def test_fresh_release_rereads_provenance_right_before_tagging(self) -> None:
        sha = self.gh.commit()
        self.gh.ci_run(sha)

        def swap_after_main_read(method: str, path: str) -> None:
            if method == "GET" and path.endswith("/git/ref/heads/main"):
                for asset in self.gh.assets.values():
                    asset["content"] = asset["content"].replace(sha.encode(), b"e" * 40)

        self.gh.after_request = swap_after_main_read
        self.refused(self.release("0.1.0", sha), "changed or disappeared before tagging")
        self.assertIsNone(self.gh.tag("v0.1.0"))
        self.assertFalse([w for w in self.gh.writes if w[1].endswith("/git/refs")])

        # Removed instead of replaced: same refusal, still no tag request.
        self.gh.assets.clear()
        self.gh.after_request = (
            lambda method, path: self.gh.assets.clear() if path.endswith("/git/ref/heads/main") else None
        )
        self.refused(self.release("0.1.0", sha), "changed or disappeared before tagging")
        self.assertFalse([w for w in self.gh.writes if w[1].endswith("/git/refs")])

    def test_successful_answers_without_an_object_are_never_absence(self) -> None:
        sha = self.gh.commit()
        self.gh.ci_run(sha)
        self.gh.fault("POST", r"/uploads/", 503)
        self.refused(self.release("0.1.0", sha), "answered 503")
        (draft,) = self.drafts()
        rid = str(draft["id"])
        self.gh.commit()
        cleanup = ("cleanup-draft", "--version", "0.1.0", "--sha", sha, "--release-id", rid,
                   "--confirm", f"delete-draft-{rid}")
        for body in (b"null", b"[]", b"not json"):
            self.gh.fault("GET", r"/git/ref/tags/v0\.1\.0$", 200, body)
            self.refused(self.run_mode(*cleanup), "tag")
        self.assertIn(int(rid), self.gh.releases)

        # A provenance asset that is present but `null` is a conflict, not "no asset yet": no second upload.
        git(self.gh.repo, "checkout", "-q", "main")
        git(self.gh.repo, "reset", "-q", "--hard", sha)
        git(self.gh.repo, "update-ref", "refs/heads/main", sha)
        self.gh.next_id += 1
        self.gh.assets[self.gh.next_id] = {"release": int(rid), "name": "release-source.json", "content": b"null"}
        uploads = len([w for w in self.gh.writes if "/uploads/" in w[1]])
        self.refused(self.release("0.1.0", sha), "is not a JSON object")
        self.assertEqual(len([w for w in self.gh.writes if "/uploads/" in w[1]]), uploads)
        self.assertIsNone(self.gh.tag("v0.1.0"))

    def test_resume_rereads_provenance_right_before_tagging(self) -> None:
        sha = self.gh.commit()
        self.gh.ci_run(sha)
        self.gh.fault("POST", r"/git/refs$", 500)  # draft with provenance, no tag
        self.refused(self.release("0.1.0", sha), "answered 500")
        (draft,) = self.drafts()

        def swap_asset(method: str, path: str) -> None:
            # Once resume has verified CI, the asset is replaced (then removed) before it would tag.
            if method == "GET" and "/compare/" in path:
                for asset in self.gh.assets.values():
                    asset["content"] = asset["content"].replace(sha.encode(), b"f" * 40)

        self.gh.after_request = swap_asset
        self.refused(self.release("0.1.0", sha, "resume-release"), "changed or disappeared before tagging")
        self.assertIsNone(self.gh.tag("v0.1.0"))

        self.gh.after_request = lambda method, path: self.gh.assets.clear() if "/compare/" in path else None
        for asset in self.gh.assets.values():
            asset["content"] = asset["content"].replace(b"f" * 40, sha.encode())
        self.refused(self.release("0.1.0", sha, "resume-release"), "changed or disappeared before tagging")
        self.assertIsNone(self.gh.tag("v0.1.0"))
        self.assertTrue(self.gh.releases[draft["id"]]["draft"])

    def test_cleanup_refuses_published_tagged_provenanced_or_unreadable_drafts(self) -> None:
        sha = self.gh.commit()
        self.gh.ci_run(sha)
        self.gh.fault("POST", r"/git/refs$", 500)  # draft and asset exist, no tag
        self.refused(self.release("0.1.0", sha), "answered 500")
        (draft,) = self.drafts()
        rid = str(draft["id"])
        self.gh.commit()
        cleanup = ("cleanup-draft", "--version", "0.1.0", "--sha", sha, "--release-id", rid,
                   "--confirm", f"delete-draft-{rid}")
        self.refused(self.run_mode(*cleanup), "has assets ['release-source.json']")

        for aid in [a for a, v in self.gh.assets.items() if v["release"] == int(rid)]:
            del self.gh.assets[aid]
        git(self.gh.repo, "update-ref", "refs/tags/v0.1.0", sha)
        self.refused(self.run_mode(*cleanup), "tag v0.1.0 exists")
        git(self.gh.repo, "update-ref", "-d", "refs/tags/v0.1.0")

        for method, pattern, reason in (("GET", r"/assets\?", "answered 500"),
                                        ("GET", r"/git/ref/tags/", "answered 500"),
                                        ("GET", rf"/releases/{rid}$", "answered 500")):
            self.gh.fault(method, pattern, 500)
            self.refused(self.run_mode(*cleanup), reason)

        self.gh.releases[int(rid)]["draft"] = False
        self.refused(self.run_mode(*cleanup), "is not an unpublished draft (draft=False); never deleted")
        self.assertIn(int(rid), self.gh.releases)
        self.assertFalse([w for w in self.gh.writes if w[0] == "DELETE"])

    def test_provenance_refuses_a_moved_tag_or_missing_record(self) -> None:
        sha = self.gh.commit()
        self.gh.ci_run(sha)
        self.assertEqual(self.release("0.1.0", sha).returncode, 0)
        writes = list(self.gh.writes)
        moved = self.gh.commit()
        git(self.gh.repo, "update-ref", "refs/tags/v0.1.0", moved)
        self.refused(self.run_mode("provenance", "--version", "0.1.0"), f"does not point to {sha}")
        git(self.gh.repo, "update-ref", "refs/tags/v0.1.0", sha)
        self.gh.assets.clear()
        self.refused(self.run_mode("provenance", "--version", "0.1.0"), "has no release-source.json")
        self.refused(self.run_mode("provenance", "--version", "0.2.0"), "is not published")
        self.assertEqual(self.gh.writes, writes, "provenance never writes")


# --- Registry: disposable registry:3 and an in-process error stub ----------------------------------------------------


def http(
    method: str, url: str, body: bytes | None = None, headers: dict[str, str] | None = None
) -> tuple[int, Any, bytes]:
    req = urllib.request.Request(url, data=body, method=method, headers=headers or {})
    try:
        with urllib.request.urlopen(req, timeout=10) as resp:
            return resp.status, resp.headers, resp.read()
    except urllib.error.HTTPError as err:
        with err:
            return err.code, err.headers, err.read()


def push_blob(base: str, repo: str, data: bytes) -> str:
    digest = "sha256:" + hashlib.sha256(data).hexdigest()
    status, headers, _ = http("POST", f"{base}/v2/{repo}/blobs/uploads/")
    assert status == 202, status
    location = headers["Location"]
    location = location if location.startswith("http") else base + location
    sep = "&" if "?" in location else "?"
    status, _, body = http("PUT", f"{location}{sep}digest={digest}", data,
                           {"Content-Type": "application/octet-stream"})
    assert status == 201, (status, body)
    return digest


def put_manifest(base: str, repo: str, reference: str, media_type: str, body: bytes) -> str:
    status, _, data = http("PUT", f"{base}/v2/{repo}/manifests/{reference}", body, {"Content-Type": media_type})
    assert status == 201, (status, data)
    return "sha256:" + hashlib.sha256(body).hexdigest()


def push_image(base: str, repo: str, platform: str, revision: str, source: str = SOURCE) -> str:
    """A minimal single-platform OCI image, pushed by digest only."""
    os_name, arch = platform.split("/")
    config = json.dumps({"architecture": arch, "os": os_name, "rootfs": {"type": "layers", "diff_ids": []},
                         "config": {"Labels": {"org.opencontainers.image.revision": revision,
                                               "org.opencontainers.image.source": source}}}).encode()
    layer = f"rehearsal layer {platform} {revision}".encode()
    manifest = json.dumps({
        "schemaVersion": 2, "mediaType": "application/vnd.oci.image.manifest.v1+json",
        "config": {"mediaType": "application/vnd.oci.image.config.v1+json", "digest": push_blob(base, repo, config),
                   "size": len(config)},
        "layers": [{"mediaType": "application/vnd.oci.image.layer.v1.tar+gzip",
                    "digest": push_blob(base, repo, layer), "size": len(layer)}],
    }).encode()
    digest = "sha256:" + hashlib.sha256(manifest).hexdigest()
    put_manifest(base, repo, digest, "application/vnd.oci.image.manifest.v1+json", manifest)
    return digest


def put_index(base: str, repo: str, tag: str, entries: list[tuple[str, str]], revision: str,
              source: str = SOURCE, tweak: dict[str, Any] | None = None) -> str:
    """An index over `entries`; `tweak` maps a platform to descriptor fields to override (e.g. a wrong size)."""
    manifests = []
    for platform, digest in entries:
        _, _, body = http("GET", f"{base}/v2/{repo}/manifests/{digest}",
                          headers={"Accept": "application/vnd.oci.image.manifest.v1+json"})
        os_name, arch = platform.split("/")
        descriptor = {"mediaType": "application/vnd.oci.image.manifest.v1+json", "digest": digest,
                      "size": len(body), "platform": {"architecture": arch, "os": os_name}}
        for key, value in ((tweak or {}).get(platform) or {}).items():
            if key == "variant":
                descriptor["platform"]["variant"] = value
            else:
                descriptor[key] = value
        manifests.append(descriptor)
    index = json.dumps({"schemaVersion": 2, "mediaType": "application/vnd.oci.image.index.v1+json",
                        "manifests": manifests, "annotations": {"org.opencontainers.image.revision": revision,
                                                                "org.opencontainers.image.source": source}}).encode()
    return put_manifest(base, repo, tag, "application/vnd.oci.image.index.v1+json", index)


def tag_digest(base: str, repo: str, tag: str) -> str | None:
    status, _, body = http("GET", f"{base}/v2/{repo}/manifests/{tag}", headers={
        "Accept": "application/vnd.oci.image.index.v1+json, application/vnd.oci.image.manifest.v1+json"})
    return "sha256:" + hashlib.sha256(body).hexdigest() if status == 200 else None


class PublisherCase(unittest.TestCase):
    base = ""
    repo = "stephanmeijer/vivino-mcp"

    def image(self, platform: str, revision: str, source: str = SOURCE) -> str:
        return push_image(self.base, self.repo, platform, revision, source)

    def index(self, tag: str, entries: list[tuple[str, str]], revision: str,
              tweak: dict[str, Any] | None = None) -> str:
        return put_index(self.base, self.repo, tag, entries, revision, tweak=tweak)

    def tag(self) -> str | None:
        return tag_digest(self.base, self.repo, "0.1.0")

    def publish(self, revision: str, amd64: str, arm64: str, env: dict[str, str] | None = None
                ) -> subprocess.CompletedProcess[str]:
        output = Path(tempfile.mkstemp(prefix="vivino-publish-")[1])
        self.addCleanup(output.unlink)
        args = ["--registry-url", self.base, "--repository", self.repo, "--version", "0.1.0",
                "--revision", revision, "--source", SOURCE,
                "--digest", f"linux/amd64={amd64}", "--digest", f"linux/arm64={arm64}"]
        result = run_script("publish_image.py", args, {"GITHUB_OUTPUT": str(output), **(env or {})})
        result.outputs = dict(line.split("=", 1) for line in output.read_text().splitlines())  # type: ignore[attr-defined]
        return result

    def refused(self, result: subprocess.CompletedProcess[str], reason: str) -> None:
        self.assertEqual(result.returncode, 1, result.stdout + result.stderr)
        self.assertIn(reason, result.stderr)


class DisposableRegistry(PublisherCase):
    """Against a real registry:3 in a throwaway container: one fresh repository per test."""

    container = ""

    @classmethod
    def setUpClass(cls) -> None:
        cls.container = f"vivino-rehearsal-registry-{uuid.uuid4().hex[:8]}"
        subprocess.run(["docker", "run", "-d", "--rm", "--name", cls.container, "-p", "127.0.0.1::5000",
                        REGISTRY_IMAGE], check=True, capture_output=True)
        port = subprocess.run(["docker", "port", cls.container, "5000/tcp"], check=True, capture_output=True,
                              text=True).stdout.split(":")[-1].strip()
        cls.base = f"http://127.0.0.1:{port}"
        for _ in range(100):
            try:
                if http("GET", f"{cls.base}/v2/")[0] == 200:
                    break
            except (urllib.error.URLError, ConnectionError):
                pass
            time.sleep(0.1)
        print(f"\ndisposable registry {cls.container} at {cls.base}")

    @classmethod
    def tearDownClass(cls) -> None:
        subprocess.run(["docker", "rm", "-f", cls.container], check=False, capture_output=True)
        gone = subprocess.run(["docker", "ps", "-a", "-q", "--filter", f"name={cls.container}"],
                              capture_output=True, text=True, check=False).stdout.strip()
        assert not gone, "registry container left behind"
        print(f"\nremoved disposable registry {cls.container}")

    def setUp(self) -> None:
        self.repo = f"rehearsal/{uuid.uuid4().hex[:8]}"

    def test_confirmed_absence_pushes_and_matching_rerun_is_a_no_op(self) -> None:
        rev = "a" * 40
        amd, arm = self.image("linux/amd64", rev), self.image("linux/arm64", rev)
        self.assertIsNone(self.tag())
        first = self.publish(rev, amd, arm)
        self.assertEqual(first.returncode, 0)
        self.assertIn("confirmed absent", first.stdout)
        self.assertEqual(first.outputs["pushed"], "true")
        pushed = self.tag()
        self.assertEqual(pushed, first.outputs["digest"])
        _, _, body = http("GET", f"{self.base}/v2/{self.repo}/manifests/0.1.0",
                          headers={"Accept": "application/vnd.oci.image.index.v1+json"})
        index = json.loads(body)
        self.assertEqual(index["annotations"]["org.opencontainers.image.revision"], rev)
        self.assertEqual(index["annotations"]["org.opencontainers.image.source"], SOURCE)
        self.assertEqual(sorted(f"{m['platform']['os']}/{m['platform']['architecture']}" for m in index["manifests"]),
                         ["linux/amd64", "linux/arm64"])

        # A retry finds the expected image already there and changes nothing.
        again = self.publish(rev, amd, arm)
        self.assertEqual(again.returncode, 0)
        self.assertEqual(again.outputs["pushed"], "false")
        self.assertIn("nothing to do", again.stdout)
        self.assertEqual(self.tag(), pushed)

    def test_conflicting_image_is_never_replaced(self) -> None:
        old, new = "b" * 40, "c" * 40
        existing = self.index("0.1.0", [("linux/amd64", self.image("linux/amd64", old)),
                                        ("linux/arm64", self.image("linux/arm64", old))], old)
        result = self.publish(new, self.image("linux/amd64", new), self.image("linux/arm64", new))
        self.refused(result, "already holds another image")
        self.assertEqual(self.tag(), existing)

    def test_image_missing_a_platform_is_a_conflict(self) -> None:
        rev = "d" * 40
        amd, arm = self.image("linux/amd64", rev), self.image("linux/arm64", rev)
        existing = self.index("0.1.0", [("linux/amd64", amd)], rev)
        self.refused(self.publish(rev, amd, arm), "lacks linux/arm64")
        self.assertEqual(self.tag(), existing)

    def test_existing_descriptor_must_be_usable_and_truthful(self) -> None:
        rev = "7" * 40
        amd, arm = self.image("linux/amd64", rev), self.image("linux/arm64", rev)
        for tweak, reason in (
            ({"linux/arm64": {"variant": "v7"}}, "selects variant 'v7'"),
            ({"linux/amd64": {"size": 1}}, "descriptor says size 1"),
            ({"linux/arm64": {"mediaType": "application/vnd.docker.distribution.manifest.v2+json"}},
             "descriptor says mediaType"),
        ):
            with self.subTest(tweak=tweak):
                self.repo = f"rehearsal/{uuid.uuid4().hex[:8]}"
                amd, arm = self.image("linux/amd64", rev), self.image("linux/arm64", rev)
                existing = self.index("0.1.0", [("linux/amd64", amd), ("linux/arm64", arm)], rev, tweak)
                self.refused(self.publish(rev, amd, arm), reason)
                self.assertEqual(self.tag(), existing)
        # The same index with v8 (or no) variant is the expected image.
        self.repo = f"rehearsal/{uuid.uuid4().hex[:8]}"
        amd, arm = self.image("linux/amd64", rev), self.image("linux/arm64", rev)
        self.index("0.1.0", [("linux/amd64", amd), ("linux/arm64", arm)], rev, {"linux/arm64": {"variant": "v8"}})
        self.assertEqual(self.publish(rev, amd, arm).outputs["pushed"], "false")

    def test_duplicate_platform_descriptor_is_a_conflict(self) -> None:
        rev, stale = "9" * 40, "8" * 40
        amd, arm = self.image("linux/amd64", rev), self.image("linux/arm64", rev)
        existing = self.index("0.1.0", [("linux/amd64", self.image("linux/amd64", stale)), ("linux/amd64", amd),
                                        ("linux/arm64", arm)], rev)
        self.refused(self.publish(rev, amd, arm), "not exactly one of each")
        self.assertEqual(self.tag(), existing)

    def test_platform_images_must_match_provenance_before_anything_is_tagged(self) -> None:
        rev = "e" * 40
        amd, arm = self.image("linux/amd64", rev), self.image("linux/arm64", rev)
        self.refused(self.publish(rev, amd, self.image("linux/arm64", "f" * 40)), "labels name")
        self.refused(self.publish(rev, amd, self.image("linux/arm64", rev, "https://github.com/someone/fork")),
                     "labels name")
        self.refused(self.publish(rev, arm, amd), "is linux/arm64, not linux/amd64")
        self.assertIsNone(self.tag())


class FakeRegistry:
    """An in-memory Distribution API with injectable answers and optional token auth (like GHCR)."""

    def __init__(self) -> None:
        self.manifests: dict[str, tuple[str, bytes]] = {}
        self.blobs: dict[str, bytes] = {}
        self.uploads: dict[str, bytes] = {}
        self.faults: list[tuple[str, str, int, bytes | None]] = []
        self.require_token = False
        self.puts: list[str] = []
        self.server = ThreadingHTTPServer(("127.0.0.1", 0), self._handler())
        self.url = f"http://127.0.0.1:{self.server.server_port}"
        threading.Thread(target=self.server.serve_forever, daemon=True).start()

    def close(self) -> None:
        self.server.shutdown()
        self.server.server_close()

    def fault(self, method: str, pattern: str, status: int, body: bytes | None = None) -> None:
        self.faults.append((method, pattern, status, body))

    def _handler(self) -> type[BaseHTTPRequestHandler]:
        fake = self

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *args: Any) -> None:
                pass

            def _send(self, status: int, body: bytes = b"", headers: dict[str, str] | None = None) -> None:
                self.send_response(status)
                for key, value in (headers or {}).items():
                    self.send_header(key, value)
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            def _any(self) -> None:
                length = int(self.headers.get("Content-Length") or 0)
                raw = self.rfile.read(length) if length else b""
                path = urlsplit(self.path)
                if path.path == "/token":
                    if self.headers.get("Authorization") != "Basic cmVoZWFyc2FsOm5vdC1hLXNlY3JldA==":
                        return self._send(401)
                    return self._send(200, b'{"token":"rehearsal-bearer"}')
                if fake.require_token and self.headers.get("Authorization") != "Bearer rehearsal-bearer":
                    challenge = f'Bearer realm="{fake.url}/token",service="rehearsal"'
                    return self._send(401, b'{"errors":[{"code":"UNAUTHORIZED"}]}', {"WWW-Authenticate": challenge})
                for i, (method, pattern, status, body) in enumerate(fake.faults):
                    if method == self.command and re.search(pattern, self.path):
                        del fake.faults[i]
                        return self._send(status, body if body is not None else b'{"errors":[{"code":"INJECTED"}]}')
                # One repository per stub: the name is whatever precedes blobs/ or manifests/.
                named = re.fullmatch(r"/v2/(.+?)/((?:blobs|manifests)/.*)", path.path)
                if not named:
                    return self._send(400)
                prefix, rest = f"/v2/{named[1]}/", named[2]
                if self.command == "POST" and rest == "blobs/uploads/":
                    upload = uuid.uuid4().hex
                    return self._send(202, headers={"Location": f"{prefix}blobs/uploads/{upload}"})
                if self.command == "PUT" and rest.startswith("blobs/uploads/"):
                    digest = parse_qs(path.query)["digest"][0]
                    fake.blobs[digest] = raw
                    return self._send(201)
                if self.command == "GET" and rest.startswith("blobs/"):
                    blob = fake.blobs.get(rest.removeprefix("blobs/"))
                    return self._send(200, blob) if blob is not None else self._send(404)
                if rest.startswith("manifests/"):
                    reference = rest.removeprefix("manifests/")
                    if self.command == "PUT":
                        fake.puts.append(reference)
                        digest = "sha256:" + hashlib.sha256(raw).hexdigest()
                        media_type = self.headers.get("Content-Type", "")
                        fake.manifests[reference] = fake.manifests[digest] = (media_type, raw)
                        return self._send(201, headers={"Docker-Content-Digest": digest})
                    if self.command == "GET":
                        found = fake.manifests.get(reference)
                        if found is None:
                            return self._send(404, b'{"errors":[{"code":"MANIFEST_UNKNOWN"}]}')
                        digest = "sha256:" + hashlib.sha256(found[1]).hexdigest()
                        return self._send(200, found[1], {"Content-Type": found[0], "Docker-Content-Digest": digest})
                return self._send(400)

            do_GET = do_POST = do_PUT = _any

        return Handler


class RegistryErrorStub(PublisherCase):
    def setUp(self) -> None:
        self.registry = FakeRegistry()
        self.addCleanup(self.registry.close)
        self.base = self.registry.url
        self.rev = "1" * 40
        self.amd = self.image("linux/amd64", self.rev)
        self.arm = self.image("linux/arm64", self.rev)
        self.puts_before = len(self.registry.puts)

    def tag_puts(self) -> list[str]:
        return [p for p in self.registry.puts[self.puts_before:] if p == "0.1.0"]

    def test_denied_or_ambiguous_lookups_stop_publishing(self) -> None:
        for status, body, reason in (
            (403, b'{"errors":[{"code":"DENIED"}]}', "lookup denied (403)"),
            (401, b"", "lookup denied (401)"),
            (500, b"oops", "ambiguous lookup answer 500"),
            (429, b"slow down", "ambiguous lookup answer 429"),
            (404, b"", "ambiguous 404"),
            (404, b'{"errors":[{"code":"DENIED"}]}', "ambiguous 404"),
        ):
            with self.subTest(status=status, body=body):
                self.registry.fault("GET", r"/manifests/0\.1\.0$", status, body)
                self.refused(self.publish(self.rev, self.amd, self.arm), reason)
        self.assertEqual(self.tag_puts(), [])

    def test_ref_appearing_at_the_final_recheck_is_verified_not_overwritten(self) -> None:
        other = "2" * 40
        conflicting = self.index("conflicting", [("linux/amd64", self.image("linux/amd64", other)),
                                                 ("linux/arm64", self.image("linux/arm64", other))], other)
        media_type, body = self.registry.manifests[conflicting]
        # First lookup: absent. The recheck sees an image someone else pushed meanwhile.
        self.registry.fault("GET", r"/manifests/0\.1\.0$", 404, b'{"errors":[{"code":"MANIFEST_UNKNOWN"}]}')
        self.registry.manifests["0.1.0"] = (media_type, body)
        result = self.publish(self.rev, self.amd, self.arm)
        self.refused(result, "already holds another image")
        self.assertIn("appeared while preparing", result.stdout)
        self.assertEqual(self.tag_puts(), [])

        matching = self.index("matching", [("linux/amd64", self.amd), ("linux/arm64", self.arm)], self.rev)
        self.registry.manifests["0.1.0"] = self.registry.manifests[matching]
        self.registry.fault("GET", r"/manifests/0\.1\.0$", 404, b'{"errors":[{"code":"MANIFEST_UNKNOWN"}]}')
        result = self.publish(self.rev, self.amd, self.arm)
        self.assertEqual(result.returncode, 0)
        self.assertEqual(result.outputs["pushed"], "false")
        self.assertEqual(self.tag_puts(), [])

    def test_failed_push_can_be_retried(self) -> None:
        self.registry.fault("PUT", r"/manifests/0\.1\.0$", 500)
        self.refused(self.publish(self.rev, self.amd, self.arm), "pushing 0.1.0 answered 500")
        self.assertNotIn("0.1.0", self.registry.manifests)
        retry = self.publish(self.rev, self.amd, self.arm)
        self.assertEqual(retry.returncode, 0)
        self.assertEqual(retry.outputs["pushed"], "true")
        self.assertEqual(self.tag_puts(), ["0.1.0"])

    def test_token_auth_like_ghcr(self) -> None:
        self.registry.require_token = True
        self.refused(self.publish(self.rev, self.amd, self.arm), "registry token request failed")
        creds = {"REGISTRY_USERNAME": "rehearsal", "REGISTRY_PASSWORD": "not-a-secret"}
        self.assertEqual(self.publish(self.rev, self.amd, self.arm, creds).returncode, 0)


if __name__ == "__main__":
    unittest.main()
