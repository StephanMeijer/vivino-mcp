# Vivino MCP

A self-hosted [Model Context Protocol](https://modelcontextprotocol.io) server, written in Rust, for read-only
Vivino wine search and wine details.

> **Status: foundation only.** This build has **no Vivino data source**. The server starts, lists its tools and
> validates input, but every valid tool call answers `provider_not_configured`. Live data will be added only through
> access that Vivino has authorized, never through undocumented endpoints or scraping. There is no release yet.

## Tools

| Tool | Input | Result |
|---|---|---|
| `search_wines` | `query` (text; surrounding whitespace ignored), optional `limit` 1–25, default 10 | `{"wines": [{"id", "name", "producer"?, "region"?}]}`; an empty list means no match |
| `get_wine_details` | `wine_id`: an `id` from `search_wines` (not a URL) | `{"id", "name", "producer"?, "region"?, "style"?, "grapes"?}` |

Fields marked `?` are left out when unknown. Both tools are read-only. A failed call returns `isError: true` with
the JSON text `{"code", "message"}`, where `code` is one of `invalid_input`, `not_found`, `rate_limited`, `timeout`,
`malformed_upstream`, `upstream_failure` or `provider_not_configured`. Arguments that do not fit the input schema
(missing, wrongly typed or unknown fields) are `invalid_input` too, and are rejected before any data source is asked.
Messages never echo the arguments and never contain credentials or raw upstream responses.

## Run it

The server speaks stateless Streamable HTTP at `/mcp`, with `GET /healthz` for liveness.

```sh
cargo run    # listens on 127.0.0.1:8080
```

| Variable | Default | Meaning |
|---|---|---|
| `VIVINO_MCP_ADDR` | `127.0.0.1:8080` | Address to listen on (the image sets `0.0.0.0:8080`) |
| `VIVINO_MCP_HOST_PORT` | the listening port | Port clients use on the host, when Docker maps another one |

### Docker

Supported setup: Docker Engine 28.0.0 or newer with its default bridge and firewall isolation, a dedicated
user-defined bridge network holding only this container, and the port published on loopback only. Do not use host
networking or share the network with other containers.

```sh
docker build -t vivino-mcp .
docker network create vivino-mcp
docker run -d --name vivino-mcp --network vivino-mcp \
  --read-only --cap-drop ALL --security-opt no-new-privileges \
  -p 127.0.0.1:8080:8080 vivino-mcp
```

To use another host port, map it and tell the server: `-p 127.0.0.1:9090:8080 -e VIVINO_MCP_HOST_PORT=9090`.
The image runs as UID 65532 (distroless `nonroot`).

### Trust boundary

The server has **no client authentication**. The trusted host and network are the access boundary: anything that
can reach the port can call the tools. To block DNS rebinding, `/mcp` rejects a missing or unexpected `Host` before
dispatch: exactly one `Host` header, `127.0.0.1:<port>` or `localhost:<port>`, and an absolute-form request target
must name the same authority. When a request sends an `Origin`, it must be exactly `http://` plus that `Host` (no
path, no other name or port). These checks are not authentication. Do not expose the port
beyond the host. A publicly pullable image does not make the service public.

### Connect a client

Point any Streamable HTTP MCP client at `http://127.0.0.1:8080/mcp`, for example:

```sh
claude mcp add --transport http vivino http://127.0.0.1:8080/mcp
```

## Develop

```sh
cargo fmt --all --check
cargo clippy --locked --all-targets -- -D warnings
cargo test --locked --all-targets
cargo test --locked --test mcp_http -- --nocapture   # a real MCP client against fixtures, printing what it sees
scripts/image-smoke.sh vivino-mcp                      # needs the image built as above; SMOKE_HOST_PORT=… if 8080 is taken
python3 -m unittest discover -s scripts -p 'test_*.py' -v   # release rehearsal (needs Docker)
```

Commits follow [Conventional Commits](https://www.conventionalcommits.org); versions follow SemVer.

## CI

`.github/workflows/ci.yml` runs on pull requests and on pushes to `main`, with a read-only token and actions pinned to
full commit SHAs:

- `quality`: format, Clippy, tests (including the MCP-over-HTTP test), actionlint and shellcheck;
- `audit`: RustSec advisories (`deny.toml`);
- `release-rehearsal`: every release and recovery path against a GitHub API stub, a disposable registry and an error
  stub, with no credentials;
- `image-smoke-amd64` and `image-smoke-arm64`: build the image natively and run `scripts/image-smoke.sh` (Docker
  version and isolation settings, non-root, liveness, MCP handshake, `provider_not_configured`, and no reachability
  from a peer on another bridge, even with an allowed `Host`).

## Releasing

Releases are GitHub Releases tagged `vX.Y.Z`, plus a multi-architecture (amd64, arm64) image at
`ghcr.io/stephanmeijer/vivino-mcp:X.Y.Z`. Not published to crates.io. Tags and images are created **only** by
`.github/workflows/release.yml`; never push a release tag or a GHCR tag by hand, and never edit an in-progress release draft,
its `release-source.json` or its tag. The workflow re-reads all of them right before each write, but a sequence of
API reads cannot make the final publish atomic against outside edits.

**Not enabled yet.** Every job in `release.yml` is skipped until the repository variable `VIVINO_RELEASE_ENABLED` is
`true`. Turn it on only after authorized Vivino access is integrated and smoke-tested, and after enabling immutable
releases (Settings → General → Releases). Check with:

```sh
gh api repos/StephanMeijer/vivino-mcp/immutable-releases   # must show "enabled": true
gh variable set VIVINO_RELEASE_ENABLED --body true
```

`release` and `resume-release` refuse to tag or publish unless that same check answers `"enabled": true`. They
repeat it right before creating the tag and again right before publishing. Each check is a separate request, so do
not change the setting while a release run is in progress. Reading the setting needs repository administration read access, which the workflow
token may not have. If the run refuses with "cannot confirm immutable releases are enabled (403)", store a
fine-grained token for this repository only, with **Administration: read-only** and nothing else, as the secret
`IMMUTABLE_RELEASES_TOKEN`. It is used for that one request.

### Cutting a release

1. Prepare the version locally with [release-plz](https://release-plz.dev) (`release-plz update`, configured in
   `release-plz.toml`). It bumps `Cargo.toml`/`Cargo.lock` and generates the `## [X.Y.Z]` section of `CHANGELOG.md`
   from the Conventional Commits; for the first release it keeps `0.1.0` and creates the file. Review it and open a
   normal pull request. `CHANGELOG.md` is only ever written by release-plz: never edit it by hand, and fix a wrong
   entry by fixing the commit message history or release-plz configuration instead.
2. Merge it, and wait for CI on the resulting `main` push to succeed.
3. **Live smoke on the landed commit, before enabling or dispatching.** Check out the exact landed `main` SHA, build
   it, and run one authorized `search_wines` then `get_wine_details` round trip with the ID that search returned.
   Record a sanitized pre-dispatch note (no credentials, tokens or raw upstream bodies) in the release PR or an issue:
   - the full landed SHA, and the full SHA of the build the smoke ran against (`git rev-parse HEAD`); they must
     be identical;
   - the trusted CI run: canonical `ci.yml`, event `push`, branch `main`, that same SHA, its run ID and attempt, and
     `quality`, `image-smoke-amd64` and `image-smoke-arm64` all `success` in that attempt;
   - the sanitized search result (IDs and names) and the details result for one of those IDs;
   - `Cargo.toml` version, the `## [X.Y.Z]` changelog heading and the dispatch inputs `version=X.Y.Z sha=<same SHA>`;
   - `gh api repos/StephanMeijer/vivino-mcp/immutable-releases` showing `"enabled": true`.

   A smoke run on a PR branch or an earlier commit does not count. If anything differs, fix and repeat from step 1.
   Only then set `VIVINO_RELEASE_ENABLED=true` (first release) and dispatch.
4. Dispatch the release for exactly that commit:

   ```sh
   gh workflow run release.yml --ref main -f mode=release -f version=X.Y.Z -f sha=<full SHA of main>
   ```

`release` refuses unless the SHA is current `main`; `Cargo.toml` and `CHANGELOG.md` there say `X.Y.Z`; and a `push`
run of the canonical `ci.yml` on `main` of this repository, at that exact SHA, succeeded with `quality`,
`image-smoke-amd64` and `image-smoke-arm64` all succeeding in that same attempt. It then creates a draft release
whose body carries a machine-readable marker (version, SHA, CI run and attempt). It uploads the same record as
`release-source.json`, creates the tag only once both agree and `main` has not moved, and publishes the release after
checking the peeled tag. The image is built natively per architecture from the commit in that immutable record. It is
published as one multi-platform tag with OCI `source` and `revision`. The publisher looks the tag up first and again
right before pushing. It never replaces an image it finds: if the tag already holds the same revision with exactly one
image per platform, nothing changes; anything else fails. Workflow runs for a version are serialized. The registry
offers no atomic "create if absent", so a push from outside the workflow between the last lookup and the push is not
prevented; that is why release tags must never be pushed by hand. The release is complete when anonymous
`docker pull` works for both platforms. **For the first release**, set the new GHCR package to public
(package settings → Change visibility) and re-run the `verify-public` jobs.

### Recovery

All modes run in one never-cancelled concurrency group per version. Each mode checks the current state before
changing anything.

| Situation | Do this |
|---|---|
| Draft exists, no `release-source.json`, no tag; the SHA is still current `main` | Re-run `mode=release` with the same version and SHA. It retries only if the draft's marker matches. |
| Same, but `main` has moved on | `mode=cleanup-draft` with `version`, `sha` (the original), `release_id` (the draft's ID) and `confirm=delete-draft-<release_id>`. It deletes only an unpublished draft whose marker matches, with no assets and no tag, whose SHA is no longer `main`. Then release the new `main` SHA after its own CI and live smoke test. |
| Draft has `release-source.json` but is unpublished (with or without its tag) | `mode=resume-release` with the draft's version and SHA. Requires the marker, the asset and the CI run/attempt to agree, and the SHA to still be in `main`'s history. Creates the missing tag at that SHA, or stops if the tag points elsewhere. |
| Release published, image missing or failed | `mode=recover-image` with the version. Reads the immutable record and never touches the release or tag. |

## Vivino access

There is no Vivino API integration yet. Before the live adapter is written, the authorized contract must be recorded:
endpoints, authentication, rate limits, response mappings and redistribution terms, covering both search and
details. If that contract cannot support these tools, the tools change; unofficial access is not a fallback.
Credentials will be read at runtime only, upstream calls time out within 10 seconds (or sooner if the contract
requires), and rate limits are reported, not retried. CI never calls Vivino.

## License

[MPL-2.0](LICENSE)
