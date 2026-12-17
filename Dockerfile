# syntax=docker/dockerfile:1
# rust-toolchain.toml (copied in by COPY . .) picks the compiler; this tag only provides rustup and the OS.
# Keep it at the toml's version so the build doesn't download a second toolchain. Base images pinned by digest.
FROM rust:1.100.1-slim-bookworm@sha256:e7e97f5b70b6b2ddad4aa07a235d2cf56863618ea254483aebf9e93fbac6f3bc AS build
WORKDIR /src
COPY . .
RUN --mount=type=cache,target=/usr/local/cargo/registry \
    --mount=type=cache,target=/src/target \
    cargo build --release --locked --bin vivino-mcp && cp target/release/vivino-mcp /vivino-mcp

FROM gcr.io/distroless/cc-debian12:nonroot@sha256:9dac0a79194e45a7da0158a9c6da57b217585af0786db3845d1f0ec1a0dd182f
COPY --from=build /vivino-mcp /vivino-mcp
# All interfaces inside the container, so a host port mapping reaches it. Publish it on loopback only:
#   docker run -p 127.0.0.1:8080:8080 ...    (set VIVINO_MCP_HOST_PORT when the host port is not 8080)
ENV VIVINO_MCP_ADDR=0.0.0.0:8080
EXPOSE 8080
# distroless nonroot, numeric so runtimes can verify it is not root.
USER 65532:65532
ENTRYPOINT ["/vivino-mcp"]
