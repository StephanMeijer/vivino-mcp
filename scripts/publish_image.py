#!/usr/bin/env python3
"""Publishes the versioned multi-architecture image tag, the one shared publisher for releases and recover-image.

Input: one image manifest per platform, already pushed by digest (unreferenced until this tags them). This
  1. looks the version tag up: a denied or ambiguous answer aborts, an existing image is verified, never replaced;
  2. checks each platform image: platform, and OCI revision/source labels equal to the verified provenance;
  3. composes the OCI index with the same annotations, rechecks the tag immediately before pushing, pushes it;
  4. reads the tag back and requires the pushed digest.
An existing image with the expected revision and both platforms is a no-op; anything else is a conflict.
The lookup and the push are not atomic against out-of-band writes: only this workflow may push release tags.

Standard library only. Rehearsed against a disposable registry and an error stub by scripts/test_release.py.
"""

from __future__ import annotations

import argparse
import base64
import hashlib
import json
import os
import re
import sys
import urllib.error
import urllib.parse
import urllib.request
from dataclasses import dataclass
from typing import Any

OCI_INDEX = "application/vnd.oci.image.index.v1+json"
OCI_MANIFEST = "application/vnd.oci.image.manifest.v1+json"
DOCKER_LIST = "application/vnd.docker.distribution.manifest.list.v2+json"
DOCKER_MANIFEST = "application/vnd.docker.distribution.manifest.v2+json"
INDEX_TYPES = (OCI_INDEX, DOCKER_LIST)
IMAGE_TYPES = (OCI_MANIFEST, DOCKER_MANIFEST)
ACCEPT = ", ".join(INDEX_TYPES + IMAGE_TYPES)
PLATFORMS = ("linux/amd64", "linux/arm64")
# Variants a client on each platform accepts in an index descriptor (arm64 images are v8 or unmarked).
VARIANTS = {"linux/amd64": (None,), "linux/arm64": (None, "v8")}
REVISION = "org.opencontainers.image.revision"
SOURCE = "org.opencontainers.image.source"
VERSION = "org.opencontainers.image.version"
ABSENT_CODES = {"MANIFEST_UNKNOWN", "NAME_UNKNOWN"}
DIGEST_RE = re.compile(r"^sha256:[0-9a-f]{64}$")
TIMEOUT_SECONDS = 30


class PublishError(Exception):
    """Publishing stopped before the tag was written, or the written tag is not what was pushed."""


@dataclass(frozen=True)
class Found:
    digest: str
    media_type: str
    body: bytes


class Registry:
    """The few Distribution API calls the publisher needs, with Docker token auth (GHCR) or none (a local registry)."""

    def __init__(self, base: str, repository: str, username: str | None, password: str | None) -> None:
        self.base = base.rstrip("/")
        self.repository = repository
        self.basic = (
            "Basic " + base64.b64encode(f"{username}:{password}".encode()).decode() if username and password else None
        )
        self.bearer: str | None = None

    def _send(self, method: str, url: str, body: bytes | None, headers: dict[str, str]) -> tuple[int, Any, bytes]:
        headers = dict(headers)
        if self.bearer:
            headers["Authorization"] = f"Bearer {self.bearer}"
        req = urllib.request.Request(url, data=body, method=method, headers=headers)
        try:
            with urllib.request.urlopen(req, timeout=TIMEOUT_SECONDS) as resp:
                return resp.status, resp.headers, resp.read()
        except urllib.error.HTTPError as err:
            with err:
                return err.code, err.headers, err.read()
        except (urllib.error.URLError, TimeoutError, OSError) as err:
            raise PublishError(f"{method} {url}: no answer ({err})") from err

    def _token(self, challenge: str) -> None:
        params = dict(re.findall(r'(\w+)="([^"]*)"', challenge))
        realm = params.pop("realm", None)
        if not challenge.lower().startswith("bearer") or not realm:
            raise PublishError(f"unsupported registry auth challenge: {challenge!r}")
        params["scope"] = f"repository:{self.repository}:pull,push"
        headers = {"Authorization": self.basic} if self.basic else {}
        req = urllib.request.Request(f"{realm}?{urllib.parse.urlencode(params)}", headers=headers)
        try:
            with urllib.request.urlopen(req, timeout=TIMEOUT_SECONDS) as resp:
                answer = json.loads(resp.read())
        except (urllib.error.URLError, TimeoutError, OSError, json.JSONDecodeError) as err:
            raise PublishError(f"registry token request failed: {err}") from err
        self.bearer = answer.get("token") or answer.get("access_token")
        if not self.bearer:
            raise PublishError("registry token response had no token")

    def call(self, method: str, path: str, body: bytes | None = None, **headers: str) -> tuple[int, Any, bytes]:
        url = f"{self.base}/v2/{self.repository}/{path}"
        headers = {k.replace("_", "-"): v for k, v in headers.items()}
        status, resp_headers, data = self._send(method, url, body, headers)
        if status == 401 and resp_headers is not None and resp_headers.get("WWW-Authenticate"):
            self._token(resp_headers["WWW-Authenticate"])
            status, resp_headers, data = self._send(method, url, body, headers)
        return status, resp_headers, data

    def lookup(self, reference: str) -> Found | None:
        """The manifest at `reference`, or None only when the registry definitely says it does not exist."""
        status, headers, data = self.call("GET", f"manifests/{reference}", Accept=ACCEPT)
        if status == 200:
            digest = "sha256:" + hashlib.sha256(data).hexdigest()
            claimed = headers.get("Docker-Content-Digest") if headers is not None else None
            if claimed and claimed != digest:
                raise PublishError(f"{reference}: registry digest {claimed} does not match the content {digest}")
            media_type = (headers.get("Content-Type") or "").split(";")[0].strip() if headers is not None else ""
            media_type = json.loads(data).get("mediaType") or media_type
            return Found(digest, media_type, data)
        if status == 404:
            try:
                codes = {e.get("code") for e in json.loads(data).get("errors", [])}
            except (json.JSONDecodeError, AttributeError):
                codes = set()
            if codes and codes <= ABSENT_CODES:
                return None
            raise PublishError(f"{reference}: ambiguous 404 without a manifest-unknown error: {data[:200]!r}")
        if status in (401, 403):
            raise PublishError(f"{reference}: lookup denied ({status})")
        raise PublishError(f"{reference}: ambiguous lookup answer {status}: {data[:200]!r}")

    def blob(self, digest: str) -> bytes:
        status, _, data = self.call("GET", f"blobs/{digest}")
        if status != 200 or "sha256:" + hashlib.sha256(data).hexdigest() != digest:
            raise PublishError(f"blob {digest}: answered {status} or wrong content")
        return data

    def put_manifest(self, reference: str, media_type: str, body: bytes) -> None:
        status, _, data = self.call("PUT", f"manifests/{reference}", body, Content_Type=media_type)
        if status != 201:
            raise PublishError(f"pushing {reference} answered {status}: {data[:200]!r}")


def platform_image(registry: Registry, platform: str, digest: str, revision: str, source: str) -> dict[str, Any]:
    """The index descriptor of one platform image, after checking its platform and labels."""
    if not DIGEST_RE.match(digest):
        raise PublishError(f"{platform}: {digest!r} is not a sha256 digest")
    found = registry.lookup(digest)
    if found is None or found.digest != digest or found.media_type not in IMAGE_TYPES:
        raise PublishError(f"{platform}: {digest} is not an image manifest in the registry")
    config = json.loads(registry.blob(json.loads(found.body)["config"]["digest"]))
    actual = f"{config.get('os')}/{config.get('architecture')}"
    if actual != platform:
        raise PublishError(f"{digest} is {actual}, not {platform}")
    labels = (config.get("config") or {}).get("Labels") or {}
    if labels.get(REVISION) != revision or labels.get(SOURCE) != source:
        raise PublishError(f"{platform}: labels name {labels.get(REVISION)!r} from {labels.get(SOURCE)!r}")
    os_name, arch = platform.split("/")
    return {
        "mediaType": found.media_type,
        "digest": digest,
        "size": len(found.body),
        "platform": {"architecture": arch, "os": os_name},
    }


def compose_index(descriptors: list[dict[str, Any]], revision: str, source: str, version: str) -> bytes:
    index = {
        "schemaVersion": 2,
        "mediaType": OCI_INDEX,
        "manifests": descriptors,
        "annotations": {REVISION: revision, SOURCE: source, VERSION: version},
    }
    return json.dumps(index, sort_keys=True, separators=(",", ":")).encode()


def matches(registry: Registry, found: Found, revision: str, source: str) -> str | None:
    """Why the image at the tag is not the expected one, or None when it has the revision and both platforms."""
    if found.media_type not in INDEX_TYPES:
        return f"it is a single {found.media_type} manifest, not a multi-platform index"
    index = json.loads(found.body)
    if not isinstance(index, dict):
        return "it is not a JSON object"
    annotations = index.get("annotations") or {}
    if annotations.get(REVISION) != revision or annotations.get(SOURCE) != source:
        return f"its revision is {annotations.get(REVISION)!r} from {annotations.get(SOURCE)!r}"
    # Exactly one descriptor per expected platform and nothing else: a client may pick any duplicate.
    entries = index.get("manifests")
    if not isinstance(entries, list) or not all(isinstance(e, dict) for e in entries):
        return "its manifest list is malformed"
    names = [f"{(e.get('platform') or {}).get('os')}/{(e.get('platform') or {}).get('architecture')}" for e in entries]
    missing = [p for p in PLATFORMS if p not in names]
    if missing:
        return f"it lacks {', '.join(missing)}"
    if sorted(names) != sorted(PLATFORMS):
        return f"it lists {sorted(names)}, not exactly one of each of {list(PLATFORMS)}"
    for name, entry in zip(names, entries, strict=True):
        variant = (entry.get("platform") or {}).get("variant")
        if variant not in VARIANTS[name]:
            return f"its {name} descriptor selects variant {variant!r}"
        try:
            # The referenced image must be what the descriptor claims, and match the provenance.
            verified = platform_image(registry, name, str(entry.get("digest")), revision, source)
        except PublishError as err:
            return str(err)
        for key in ("mediaType", "size"):
            if entry.get(key) != verified[key]:
                return f"its {name} descriptor says {key} {entry.get(key)!r}, the image has {verified[key]!r}"
    return None


def publish(
    registry: Registry, version: str, revision: str, source: str, digests: dict[str, str]
) -> tuple[str, bool]:
    """Returns the digest at the tag, and whether this run pushed it."""

    def existing(found: Found) -> tuple[str, bool]:
        problem = matches(registry, found, revision, source)
        if problem:
            raise PublishError(f"tag {version} already holds another image ({found.digest}): {problem}; not replaced")
        print(f"tag {version} already holds the expected image {found.digest}: nothing to do")
        return found.digest, False

    found = registry.lookup(version)
    if found is not None:
        return existing(found)
    print(f"tag {version}: confirmed absent")
    if sorted(digests) != sorted(PLATFORMS):
        raise PublishError(f"need exactly one digest for each of {', '.join(PLATFORMS)}")
    descriptors = [platform_image(registry, p, digests[p], revision, source) for p in PLATFORMS]
    body = compose_index(descriptors, revision, source, version)
    digest = "sha256:" + hashlib.sha256(body).hexdigest()
    found = registry.lookup(version)
    if found is not None:
        print(f"tag {version} appeared while preparing; verifying instead of pushing")
        return existing(found)
    registry.put_manifest(version, OCI_INDEX, body)
    after = registry.lookup(version)
    if after is None or after.digest != digest:
        raise PublishError(f"tag {version} reads back as {after.digest if after else 'absent'}, not {digest}")
    print(f"pushed {version} -> {digest} ({', '.join(PLATFORMS)}, revision {revision})")
    return digest, True


def main(argv: list[str]) -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--registry-url", required=True, help="e.g. https://ghcr.io")
    parser.add_argument("--repository", required=True, help="e.g. stephanmeijer/vivino-mcp")
    parser.add_argument("--version", required=True)
    parser.add_argument("--revision", required=True)
    parser.add_argument("--source", required=True)
    parser.add_argument("--digest", action="append", default=[], metavar="PLATFORM=DIGEST")
    args = parser.parse_args(argv)
    try:
        if not re.match(r"^\d+\.\d+\.\d+$", args.version) or not re.match(r"^[0-9a-f]{40}$", args.revision):
            raise PublishError("version must be MAJOR.MINOR.PATCH and revision a full commit SHA")
        digests = dict(d.split("=", 1) for d in args.digest)
        registry = Registry(
            args.registry_url, args.repository, os.environ.get("REGISTRY_USERNAME"), os.environ.get("REGISTRY_PASSWORD")
        )
        digest, pushed = publish(registry, args.version, args.revision, args.source, digests)
    except (PublishError, ValueError) as err:
        print(f"refused: {err}", file=sys.stderr)
        return 1
    output = os.environ.get("GITHUB_OUTPUT")
    if output:
        with open(output, "a", encoding="utf-8") as out:
            out.write(f"digest={digest}\npushed={str(pushed).lower()}\n")
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
