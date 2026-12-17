#!/usr/bin/env python3
"""Release and recovery checks for vivino-mcp, run by .github/workflows/release.yml.

Every mode fails closed: each check runs before the first write it guards, and any failed lookup, mismatch or
unexpected answer stops the run with "refused: ...". Rehearsed against a GitHub API stub by scripts/test_release.py.

Modes (all require VIVINO_RELEASE_ENABLED=true):
  release         SHA must be current main with successful trusted CI; draft + provenance asset, then tag, publish.
  resume-release  Finish a matching draft whose provenance asset exists; SHA must be in main's history.
  cleanup-draft   Delete one superseded draft that never got a provenance asset or tag.
  provenance      Read the immutable provenance of a published release (used by publishing and recover-image).

Standard library only, so the workflow needs no dependencies.
"""

from __future__ import annotations

import argparse
import json
import os
import re
import subprocess
import sys
import tomllib
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path
from typing import Any

REPO = "StephanMeijer/vivino-mcp"
MAIN = "main"
CI_WORKFLOW_PATH = ".github/workflows/ci.yml"
REQUIRED_JOBS = ("quality", "image-smoke-amd64", "image-smoke-arm64")
ASSET = "release-source.json"
GATE_VAR = "VIVINO_RELEASE_ENABLED"
# Optional token allowed to read repository settings, for the immutable-releases check when GITHUB_TOKEN may not.
SETTINGS_TOKEN_VAR = "IMMUTABLE_RELEASES_TOKEN"
MARKER_RE = re.compile(r"<!-- vivino-mcp-release: (\{.*?\}) -->")
VERSION_RE = re.compile(r"^(0|[1-9]\d*)\.(0|[1-9]\d*)\.(0|[1-9]\d*)$")
SHA_RE = re.compile(r"^[0-9a-f]{40}$")
JSON = "application/vnd.github+json"
API_VERSION = "2022-11-28"
TIMEOUT_SECONDS = 30


class Refused(Exception):
    """A check failed. Nothing after it ran."""


# --- GitHub API ------------------------------------------------------------------------------------------------------


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *args: Any, **kwargs: Any) -> None:
        return None


class GitHub:
    def __init__(self, api_url: str, token: str | None) -> None:
        self.api_url = api_url.rstrip("/")
        self.token = token
        self.opener = urllib.request.build_opener(_NoRedirect())

    def request(
        self, method: str, url: str, body: bytes | None = None, *, accept: str = JSON, content_type: str | None = None
    ) -> tuple[int, dict[str, str], bytes]:
        if not url.startswith("http"):
            url = self.api_url + url
        headers = {"Accept": accept, "X-GitHub-Api-Version": API_VERSION, "User-Agent": "vivino-mcp-release"}
        if self.token:
            headers["Authorization"] = f"Bearer {self.token}"
        if content_type:
            headers["Content-Type"] = content_type
        req = urllib.request.Request(url, data=body, method=method, headers=headers)
        try:
            with self.opener.open(req, timeout=TIMEOUT_SECONDS) as resp:
                return resp.status, dict(resp.headers), resp.read()
        except urllib.error.HTTPError as err:
            with err:
                return err.code, dict(err.headers or {}), err.read()
        except (urllib.error.URLError, TimeoutError, OSError) as err:
            raise Refused(f"{method} {url}: no answer ({err})") from err

    def json(self, method: str, path: str, payload: Any = None, ok: tuple[int, ...] = (200,)) -> Any:
        """The decoded answer; a JSON object or array, or None only for an empty body (e.g. 204)."""
        body = None if payload is None else json.dumps(payload).encode()
        status, _, data = self.request(method, path, body, content_type="application/json" if body else None)
        if status not in ok:
            raise Refused(f"{method} {path} answered {status}: {data[:300]!r}")
        if not data:
            return None
        return _structured(f"{method} {path}", data)

    def get_or_none(self, path: str) -> dict[str, Any] | None:
        """The JSON object at `path`, or None only on a definite 404. Any other answer, including a 200 whose body
        is not an object (null, a list, garbage), is a refusal, never mistaken for absence."""
        status, _, data = self.request("GET", path)
        if status == 404:
            return None
        if status != 200:
            raise Refused(f"GET {path} answered {status}: {data[:300]!r}")
        found = _structured(f"GET {path}", data)
        if not isinstance(found, dict):
            raise Refused(f"GET {path} answered 200 without a JSON object")
        return found


def _structured(what: str, data: bytes) -> Any:
    try:
        value = json.loads(data)
    except json.JSONDecodeError as err:
        raise Refused(f"{what} answered unreadable JSON") from err
    if not isinstance(value, dict | list):
        raise Refused(f"{what} answered {type(value).__name__}, not a JSON object or array")
    return value


# --- Inputs ----------------------------------------------------------------------------------------------------------


def parse_version(version: str) -> str:
    if not VERSION_RE.match(version):
        raise Refused(f"version must be MAJOR.MINOR.PATCH, got {version!r}")
    return version


def parse_sha(sha: str) -> str:
    if not SHA_RE.match(sha):
        raise Refused(f"sha must be a full 40-character lowercase commit SHA, got {sha!r}")
    return sha


def require_gate() -> None:
    if os.environ.get(GATE_VAR) != "true":
        raise Refused(f"{GATE_VAR} is not 'true': releases are disabled")


def check_source(source_dir: Path, version: str, sha: str) -> None:
    """The checkout at `source_dir` is `sha`, and its Cargo.toml and CHANGELOG.md both say `version`."""
    head = subprocess.run(
        ["git", "-C", str(source_dir), "rev-parse", "HEAD"], capture_output=True, text=True, check=False
    )
    if head.returncode != 0 or head.stdout.strip() != sha:
        raise Refused(f"source checkout is {head.stdout.strip() or 'unreadable'}, not {sha}")
    cargo = tomllib.loads((source_dir / "Cargo.toml").read_text())
    cargo_version = cargo.get("package", {}).get("version")
    if cargo_version != version:
        raise Refused(f"Cargo.toml at {sha} has version {cargo_version!r}, not {version!r}")
    changelog = source_dir / "CHANGELOG.md"
    heading = re.compile(rf"^## \[{re.escape(version)}\]", re.MULTILINE)
    if not changelog.is_file() or not heading.search(changelog.read_text()):
        raise Refused(f"CHANGELOG.md at {sha} has no '## [{version}]' section")


# --- Repository state ------------------------------------------------------------------------------------------------


def main_head(gh: GitHub) -> str:
    """The commit main points to; anything but a well-formed commit SHA for refs/heads/main is a refusal."""
    ref = gh.json("GET", f"/repos/{REPO}/git/ref/heads/{MAIN}")
    obj = ref.get("object") if isinstance(ref, dict) else None
    if (
        not isinstance(ref, dict)
        or ref.get("ref") != f"refs/heads/{MAIN}"
        or not isinstance(obj, dict)
        or obj.get("type") != "commit"
        or not SHA_RE.match(str(obj.get("sha")))
    ):
        raise Refused(f"{MAIN} lookup answered an unexpected ref: {ref!r}")
    return obj["sha"]


def on_main(gh: GitHub, sha: str) -> bool:
    """Whether `sha` is in main's history."""
    compare = gh.json("GET", f"/repos/{REPO}/compare/{sha}...{MAIN}")
    return compare.get("status") in ("ahead", "identical") and compare.get("merge_base_commit", {}).get("sha") == sha


def tag_commit(gh: GitHub, tag: str) -> str | None:
    """The commit `tag` points to (annotated tags peeled), or None when the tag definitely does not exist."""
    ref = gh.get_or_none(f"/repos/{REPO}/git/ref/tags/{urllib.parse.quote(tag)}")
    if ref is None:
        return None
    if ref.get("ref") != f"refs/tags/{tag}":
        raise Refused(f"tag lookup for {tag} returned {ref.get('ref')!r}")
    obj = ref.get("object")
    for _ in range(5):
        if not isinstance(obj, dict) or not SHA_RE.match(str(obj.get("sha"))):
            raise Refused(f"tag lookup for {tag} answered an unexpected object: {obj!r}")
        if obj.get("type") == "commit":
            return obj["sha"]
        if obj.get("type") != "tag":
            raise Refused(f"tag {tag} points to a {obj.get('type')!r}")
        obj = gh.json("GET", f"/repos/{REPO}/git/tags/{obj['sha']}").get("object")
    raise Refused(f"tag {tag} is nested too deeply")


def ensure_immutable_releases(gh: GitHub) -> None:
    """Refuses unless the repository affirmatively reports immutable releases enabled. Asked with
    IMMUTABLE_RELEASES_TOKEN when set (reading the setting needs repository administration read access), otherwise
    with the workflow token; a denied or unclear answer is a refusal, never permission."""
    settings = GitHub(gh.api_url, os.environ.get(SETTINGS_TOKEN_VAR) or gh.token)
    status, _, data = settings.request("GET", f"/repos/{REPO}/immutable-releases")
    if status == 200 and json.loads(data).get("enabled") is True:
        print("immutable releases: enabled")
        return
    if status in (200, 404):
        raise Refused("immutable releases are not enabled for the repository")
    if status in (401, 403):
        raise Refused(f"cannot confirm immutable releases are enabled ({status}); set {SETTINGS_TOKEN_VAR} (README)")
    raise Refused(f"immutable releases lookup answered {status}")


def verify_ci(gh: GitHub, sha: str, run_id: int | None = None, attempt: int | None = None) -> tuple[int, int]:
    """A trusted CI run proved `sha`: canonical ci.yml, a push to main of this repository, completed and successful,
    with every required job succeeding in that exact attempt. Finds the latest such run unless one is given."""
    workflow = gh.json("GET", f"/repos/{REPO}/actions/workflows/{urllib.parse.quote(Path(CI_WORKFLOW_PATH).name)}")
    if workflow.get("path") != CI_WORKFLOW_PATH:
        raise Refused(f"CI workflow lookup returned {workflow.get('path')!r}")
    workflow_id = workflow["id"]
    if run_id is None:
        query = urllib.parse.urlencode(
            {"event": "push", "branch": MAIN, "head_sha": sha, "status": "success", "per_page": 100}
        )
        runs = gh.json("GET", f"/repos/{REPO}/actions/workflows/{workflow_id}/runs?{query}")["workflow_runs"]
        if not runs:
            raise Refused(f"no successful CI push run on {MAIN} for {sha}")
        latest = max(runs, key=lambda r: r["id"])
        run_id, attempt = latest["id"], latest["run_attempt"]
    run = gh.json("GET", f"/repos/{REPO}/actions/runs/{run_id}/attempts/{attempt}")
    expected = {
        "id": run_id,
        "run_attempt": attempt,
        "workflow_id": workflow_id,
        "path": CI_WORKFLOW_PATH,
        "event": "push",
        "head_branch": MAIN,
        "head_sha": sha,
        "status": "completed",
        "conclusion": "success",
    }
    for key, value in expected.items():
        if run.get(key) != value:
            raise Refused(f"CI run {run_id} attempt {attempt}: {key} is {run.get(key)!r}, expected {value!r}")
    for key in ("repository", "head_repository"):
        if (run.get(key) or {}).get("full_name") != REPO:
            raise Refused(f"CI run {run_id}: {key} is not {REPO}")
    jobs = gh.json("GET", f"/repos/{REPO}/actions/runs/{run_id}/attempts/{attempt}/jobs?per_page=100")["jobs"]
    for name in REQUIRED_JOBS:
        matching = [j for j in jobs if j.get("name") == name]
        if len(matching) != 1:
            raise Refused(f"CI run {run_id} attempt {attempt}: expected one job {name!r}, found {len(matching)}")
        job = matching[0]
        if job.get("conclusion") != "success" or job.get("run_attempt") != attempt or job.get("head_sha") != sha:
            raise Refused(f"CI run {run_id} attempt {attempt}: job {name!r} concluded {job.get('conclusion')!r}")
    print(f"CI: run {run_id} attempt {attempt} of {CI_WORKFLOW_PATH} proved {sha}: {', '.join(REQUIRED_JOBS)}")
    return run_id, attempt


# --- Releases --------------------------------------------------------------------------------------------------------


def record_for(version: str, sha: str, run_id: int, attempt: int) -> dict[str, Any]:
    """What the draft marker and the provenance asset must both say."""
    return {
        "repository": REPO,
        "version": version,
        "tag": f"v{version}",
        "sha": sha,
        "ci_run_id": run_id,
        "ci_run_attempt": attempt,
    }


def marker(release: dict[str, Any]) -> dict[str, Any] | None:
    found = MARKER_RE.findall(release.get("body") or "")
    if len(found) != 1:
        return None
    try:
        record = json.loads(found[0])
    except json.JSONDecodeError:
        return None
    return record if isinstance(record, dict) else None


def drafts_for(gh: GitHub, tag: str) -> list[dict[str, Any]]:
    drafts, page = [], 1
    while True:
        batch = json_list(gh, f"/repos/{REPO}/releases?per_page=100&page={page}")
        drafts += [r for r in batch if r.get("draft") is True and r.get("tag_name") == tag]
        if len(batch) < 100:
            return drafts
        page += 1


def json_list(gh: GitHub, path: str) -> list[dict[str, Any]]:
    """A JSON array of objects; an empty body, an object or anything else is a refusal, never an empty list."""
    found = gh.json("GET", path)
    if not isinstance(found, list) or not all(isinstance(item, dict) for item in found):
        raise Refused(f"GET {path} answered {type(found).__name__}, not a list of objects")
    return found


def assets(gh: GitHub, release_id: int) -> list[dict[str, Any]]:
    return json_list(gh, f"/repos/{REPO}/releases/{release_id}/assets?per_page=100")


def read_asset(gh: GitHub, release_id: int) -> dict[str, Any] | None:
    """The provenance asset's JSON, or None when the release definitely has no such asset."""
    named = [a for a in assets(gh, release_id) if a.get("name") == ASSET]
    if not named:
        return None
    if len(named) > 1:
        raise Refused(f"release {release_id} has {len(named)} {ASSET} assets")
    status, headers, data = gh.request("GET", named[0]["url"], accept="application/octet-stream")
    if status in (301, 302, 303, 307, 308):
        # Signed storage URL: fetched without the token.
        location = headers.get("Location") or headers.get("location")
        status, _, data = GitHub(gh.api_url, None).request("GET", location, accept="application/octet-stream")
    if status != 200:
        raise Refused(f"{ASSET} of release {release_id} answered {status}")
    try:
        record = json.loads(data)
    except json.JSONDecodeError as err:
        raise Refused(f"{ASSET} of release {release_id} is not JSON") from err
    if not isinstance(record, dict):
        # Present but not a record: a conflict, never mistaken for "no asset yet".
        raise Refused(f"{ASSET} of release {release_id} is not a JSON object")
    return record


def create_draft(gh: GitHub, record: dict[str, Any]) -> dict[str, Any]:
    body = (
        f"vivino-mcp {record['version']}, built from {record['sha']}.\n\n"
        f"<!-- vivino-mcp-release: {json.dumps(record, sort_keys=True)} -->\n"
    )
    payload = {
        "tag_name": record["tag"],
        "target_commitish": record["sha"],
        "name": record["tag"],
        "body": body,
        "draft": True,
        "prerelease": False,
    }
    release = gh.json("POST", f"/repos/{REPO}/releases", payload, ok=(201,))
    print(f"created draft release {release['id']} for {record['tag']}")
    return release


def upload_asset(gh: GitHub, release: dict[str, Any], record: dict[str, Any]) -> None:
    upload = re.sub(r"\{.*\}$", "", release["upload_url"])
    data = (json.dumps(record, sort_keys=True, indent=2) + "\n").encode()
    url = f"{upload}?name={ASSET}"
    status, _, body = gh.request("POST", url, data, content_type="application/json")
    if status != 201:
        raise Refused(f"uploading {ASSET} answered {status}: {body[:300]!r}")
    print(f"uploaded {ASSET} to release {release['id']}")


def require_matching_draft(gh: GitHub, release_id: int, record: dict[str, Any]) -> dict[str, Any]:
    """Re-reads the release: it must still be an unpublished draft for the record's tag, carrying the record."""
    release = gh.json("GET", f"/repos/{REPO}/releases/{release_id}")
    if release.get("draft") is not True or release.get("tag_name") != record["tag"] or marker(release) != record:
        raise Refused(f"release {release_id} is no longer the matching draft for {record['tag']}")
    return release


def create_tag(gh: GitHub, tag: str, sha: str) -> None:
    gh.json("POST", f"/repos/{REPO}/git/refs", {"ref": f"refs/tags/{tag}", "sha": sha}, ok=(201,))
    print(f"created tag {tag} at {sha}")


def finish(gh: GitHub, release_id: int, record: dict[str, Any]) -> None:
    """Publishes the draft at the publication boundary: the immutability setting first, then the provenance asset, the
    peeled tag and the exact draft, all re-read after it and all agreeing with `record`, then the PATCH. The request
    names the approved tag and commit, so a draft retargeted after the last read is still published as approved.
    Sequential API reads cannot make the PATCH atomic: the release and tag must not be edited outside this workflow."""
    ensure_immutable_releases(gh)
    if read_asset(gh, release_id) != record:
        raise Refused(f"{ASSET} of release {release_id} changed or disappeared before publishing")
    if tag_commit(gh, record["tag"]) != record["sha"]:
        raise Refused(f"tag {record['tag']} does not point to {record['sha']} before publishing")
    require_matching_draft(gh, release_id, record)
    publish = {"draft": False, "make_latest": "true", "tag_name": record["tag"], "target_commitish": record["sha"]}
    published = gh.json("PATCH", f"/repos/{REPO}/releases/{release_id}", publish)
    if published.get("draft") is not False or published.get("tag_name") != record["tag"]:
        raise Refused(f"release {release_id} did not publish as {record['tag']}")
    if published.get("immutable") is not True:
        raise Refused(f"release {release_id} published but is NOT immutable; enable immutable releases (README)")
    print(f"published immutable release {record['tag']}: {published.get('html_url')}")


# --- Modes -----------------------------------------------------------------------------------------------------------


def require_current_main(gh: GitHub, sha: str, before: str) -> None:
    """Fresh releases write only while `sha` is still main: checked again right before each such write."""
    head = main_head(gh)
    if head != sha:
        raise Refused(f"{sha} is not current {MAIN} ({head}) {before}; see resume-release and cleanup-draft")


def release(gh: GitHub, version: str, sha: str, source_dir: Path) -> str:
    tag = f"v{version}"
    ensure_immutable_releases(gh)
    require_current_main(gh, sha, "at the start")
    check_source(source_dir, version, sha)
    existing = tag_commit(gh, tag)
    if existing is not None:
        raise Refused(f"tag {tag} already exists at {existing}; use resume-release only for a matching draft")
    if gh.get_or_none(f"/repos/{REPO}/releases/tags/{tag}") is not None:
        raise Refused(f"release {tag} is already published; use recover-image for a missing image")
    drafts = drafts_for(gh, tag)
    if len(drafts) > 1:
        raise Refused(f"{len(drafts)} drafts exist for {tag}; resolve by hand")
    if drafts:
        # A retry keeps the CI run and attempt the draft recorded, re-verified, even if CI ran again since.
        draft = drafts[0]
        record = marker_record(draft, version, sha)
        verify_ci(gh, sha, record["ci_run_id"], record["ci_run_attempt"])
        print(f"retrying matching draft {draft['id']}")
    else:
        run_id, attempt = verify_ci(gh, sha)
        record = record_for(version, sha, run_id, attempt)
        require_current_main(gh, sha, "before creating the draft")
        draft = create_draft(gh, record)
    asset = read_asset(gh, draft["id"])
    if asset is None:
        # Main must still be the approved SHA, and the exact draft re-read (still unpublished, same tag, same full
        # marker) right before the upload; a superseded draft stays assetless and so eligible for cleanup-draft.
        require_current_main(gh, sha, "before uploading provenance")
        upload_asset(gh, require_matching_draft(gh, draft["id"], record), record)
    elif asset != record:
        raise Refused(f"{ASSET} of draft {draft['id']} does not match")
    # Both records agree, the draft still targets this tag, and main has not moved, before the tag exists.
    require_matching_draft(gh, draft["id"], record)
    if read_asset(gh, draft["id"]) != record:
        raise Refused(f"draft {draft['id']} and {ASSET} disagree")
    require_current_main(gh, sha, "before tagging")
    ensure_immutable_releases(gh)
    require_matching_draft(gh, draft["id"], record)
    if read_asset(gh, draft["id"]) != record:
        raise Refused(f"{ASSET} of draft {draft['id']} changed or disappeared before tagging")
    create_tag(gh, tag, sha)
    finish(gh, draft["id"], record)
    return sha


def marker_record(draft: dict[str, Any], version: str, sha: str) -> dict[str, Any]:
    """The draft's marker, which must name `version` at `sha` and be a well-formed record."""
    found = marker(draft)
    if not found or found.get("version") != version or found.get("sha") != sha:
        raise Refused(f"draft {draft['id']} for v{version} has a different marker; see cleanup-draft")
    record = record_for(version, sha, found.get("ci_run_id"), found.get("ci_run_attempt"))
    ids_ok = all(type(record[k]) is int and record[k] > 0 for k in ("ci_run_id", "ci_run_attempt"))
    if found != record or not ids_ok:
        raise Refused(f"draft {draft['id']} marker is malformed")
    return record


def resume_release(gh: GitHub, version: str, sha: str, source_dir: Path) -> str:
    tag = f"v{version}"
    ensure_immutable_releases(gh)
    drafts = drafts_for(gh, tag)
    if len(drafts) != 1:
        raise Refused(f"expected one draft for {tag}, found {len(drafts)}")
    draft = drafts[0]
    record = marker_record(draft, version, sha)
    if read_asset(gh, draft["id"]) != record:
        raise Refused(f"{ASSET} of draft {draft['id']} is missing or does not match its marker")
    check_source(source_dir, version, sha)
    verify_ci(gh, sha, record["ci_run_id"], record["ci_run_attempt"])
    if not on_main(gh, sha):
        raise Refused(f"{sha} is not in {MAIN}'s history")
    existing = tag_commit(gh, tag)
    if existing is None:
        ensure_immutable_releases(gh)
        require_matching_draft(gh, draft["id"], record)
        if read_asset(gh, draft["id"]) != record:
            raise Refused(f"{ASSET} of draft {draft['id']} changed or disappeared before tagging")
        create_tag(gh, tag, sha)
    elif existing != sha:
        raise Refused(f"tag {tag} points to {existing}, not {sha}")
    finish(gh, draft["id"], record)
    return sha


def cleanup_draft(gh: GitHub, version: str, release_id: int, sha: str, confirm: str) -> None:
    tag = f"v{version}"
    if confirm != f"delete-draft-{release_id}":
        raise Refused(f"confirm must be exactly 'delete-draft-{release_id}'")
    release = gh.get_or_none(f"/repos/{REPO}/releases/{release_id}")
    if release is None:
        raise Refused(f"release {release_id} not found")
    if release.get("draft") is not True:
        flag = release.get("draft")
        raise Refused(f"release {release_id} is not an unpublished draft (draft={flag!r}); never deleted")
    if release.get("tag_name") != tag:
        raise Refused(f"release {release_id} is not the draft for {version} at {sha}")
    # The whole marker: repository, tag, version, SHA and an integer CI run and attempt.
    marker_record(release, version, sha)
    present = assets(gh, release_id)  # a confirmed (possibly empty) list, never a guess
    if present != []:
        raise Refused(f"draft {release_id} has assets {[a.get('name') for a in present]}; use resume-release")
    existing = tag_commit(gh, tag)
    if existing is not None:
        raise Refused(f"tag {tag} exists at {existing}; use resume-release")
    head = main_head(gh)
    if head == sha:
        raise Refused(f"{sha} is still current {MAIN}; rerun release to retry this draft instead")
    status, _, body = gh.request("DELETE", f"/repos/{REPO}/releases/{release_id}")
    if status != 204:
        raise Refused(f"deleting draft {release_id} answered {status}: {body[:300]!r}")
    print(f"deleted superseded draft {release_id} for {tag} ({sha})")


def provenance(gh: GitHub, version: str) -> str:
    """The commit a published release was built from, after its immutable record, tag and marker all agree."""
    tag = f"v{version}"
    release = gh.get_or_none(f"/repos/{REPO}/releases/tags/{tag}")
    if release is None or release.get("draft") is not False:
        raise Refused(f"release {tag} is not published")
    if release.get("immutable") is not True:
        raise Refused(f"release {tag} is not immutable; its provenance cannot be trusted")
    asset = read_asset(gh, release["id"])
    if asset is None:
        raise Refused(f"release {tag} has no {ASSET}")
    if asset.get("repository") != REPO or asset.get("version") != version or asset.get("tag") != tag:
        raise Refused(f"{ASSET} of {tag} names another release")
    sha = parse_sha(str(asset.get("sha")))
    if marker(release) != asset:
        raise Refused(f"release {tag} marker disagrees with {ASSET}")
    if tag_commit(gh, tag) != sha:
        raise Refused(f"tag {tag} does not point to {sha}")
    print(f"provenance: {tag} was built from {sha}")
    return sha


# --- CLI -------------------------------------------------------------------------------------------------------------


def write_output(**values: str) -> None:
    path = os.environ.get("GITHUB_OUTPUT")
    if path:
        with open(path, "a", encoding="utf-8") as out:
            for key, value in values.items():
                out.write(f"{key}={value}\n")


def main(argv: list[str]) -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = parser.add_subparsers(dest="mode", required=True)
    for mode in ("release", "resume-release"):
        p = sub.add_parser(mode)
        p.add_argument("--version", required=True)
        p.add_argument("--sha", required=True)
        p.add_argument("--source-dir", type=Path, required=True)
    p = sub.add_parser("cleanup-draft")
    p.add_argument("--version", required=True)
    p.add_argument("--sha", required=True)
    p.add_argument("--release-id", required=True)
    p.add_argument("--confirm", default="")
    p = sub.add_parser("provenance")
    p.add_argument("--version", required=True)
    args = parser.parse_args(argv)

    gh = GitHub(os.environ.get("GITHUB_API_URL", "https://api.github.com"), os.environ.get("GITHUB_TOKEN"))
    try:
        require_gate()
        if os.environ.get("GITHUB_REPOSITORY", REPO) != REPO:
            raise Refused(f"runs only for {REPO}")
        version = parse_version(args.version)
        if args.mode == "release":
            sha = release(gh, version, parse_sha(args.sha), args.source_dir)
        elif args.mode == "resume-release":
            sha = resume_release(gh, version, parse_sha(args.sha), args.source_dir)
        elif args.mode == "cleanup-draft":
            if not args.release_id.isdigit():
                raise Refused("release-id must be a number")
            cleanup_draft(gh, version, int(args.release_id), parse_sha(args.sha), args.confirm)
            return 0
        else:
            sha = provenance(gh, version)
        write_output(sha=sha, version=version)
        return 0
    except Refused as err:
        print(f"refused: {err}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
