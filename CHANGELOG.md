# Changelog

All notable changes to this project are documented here. The format follows
[Keep a Changelog](https://keepachangelog.com/en/1.1.0/) and the project uses
[Semantic Versioning](https://semver.org/spec/v2.0.0.html). Release headings are `## [X.Y.Z]`: the release
workflow refuses a version without one.

## [Unreleased]

### Added

- MCP server over stateless Streamable HTTP at `/mcp` with `GET /healthz`, bound to loopback by default, rejecting
  unexpected `Host` and `Origin` headers.
- Read-only tools `search_wines` and `get_wine_details` behind a typed provider boundary. This build ships no data
  source: valid calls answer `provider_not_configured`.
- Multi-stage non-root container image, CI with native amd64/arm64 image smoke tests, and a gated, rehearsed release
  workflow for GitHub Releases and GHCR.
