//! A self-hosted MCP server for read-only Vivino wine search and details, over stateless Streamable HTTP.
//!
//! [`app`] builds every route around any [`WineProvider`]; the binary wires in [`Unconfigured`] until authorized
//! Vivino access exists, and the tests wire in fixtures.

pub mod provider;
pub mod tools;
pub mod wine;

use std::net::SocketAddr;
use std::sync::Arc;
use std::time::Duration;

use anyhow::Context;
use axum::http::StatusCode;
use axum::response::IntoResponse;
use axum::{Router, middleware, routing::get};
use rmcp::transport::streamable_http_server::{
    StreamableHttpServerConfig, StreamableHttpService, session::never::NeverSessionManager,
};

pub use provider::{ProviderError, Unconfigured, WineProvider};
pub use tools::VivinoServer;

/// Address to listen on.
pub const ADDR_VAR: &str = "VIVINO_MCP_ADDR";
/// Port clients use on the host; differs from the listening port when Docker maps `-p 127.0.0.1:<port>:8080`.
pub const HOST_PORT_VAR: &str = "VIVINO_MCP_HOST_PORT";
/// Loopback only: the trusted host is the access boundary, and the server has no client authentication.
pub const DEFAULT_ADDR: &str = "127.0.0.1:8080";

/// Requests `/mcp` runs at once; more wait their turn.
pub const MAX_CONCURRENT_REQUESTS: usize = 16;
/// Includes time spent waiting for a slot.
pub const REQUEST_TIMEOUT: Duration = Duration::from_secs(60);

/// Where to listen, and the port clients reach it on.
#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub struct HttpConfig {
    pub addr: SocketAddr,
    pub host_port: u16,
}

impl HttpConfig {
    /// Reads [`ADDR_VAR`] and [`HOST_PORT_VAR`] through `var`; the host port defaults to the listening port.
    pub fn from_vars(var: impl Fn(&str) -> Option<String>) -> anyhow::Result<Self> {
        let addr = var(ADDR_VAR).unwrap_or_else(|| DEFAULT_ADDR.to_owned());
        let addr: SocketAddr = addr
            .parse()
            .with_context(|| format!("{ADDR_VAR} must be an address like {DEFAULT_ADDR}"))?;
        let host_port = match var(HOST_PORT_VAR) {
            Some(port) => port
                .parse()
                .ok()
                .filter(|p| *p != 0)
                .with_context(|| format!("{HOST_PORT_VAR} must be a port from 1 to 65535"))?,
            None => addr.port(),
        };
        anyhow::ensure!(
            host_port != 0,
            "{HOST_PORT_VAR} must be set when {ADDR_VAR} uses port 0"
        );
        Ok(Self { addr, host_port })
    }
}

/// The only `Host` values `/mcp` accepts (DNS rebinding protection). Not client authentication.
pub fn allowed_hosts(host_port: u16) -> [String; 2] {
    [format!("127.0.0.1:{host_port}"), format!("localhost:{host_port}")]
}

/// The only `Origin` values `/mcp` accepts when a request carries one.
pub fn allowed_origins(host_port: u16) -> [String; 2] {
    allowed_hosts(host_port).map(|host| format!("http://{host}"))
}

/// Bounds the work of every route added to `router` so far: `max` requests at once across all of them, each answered
/// `408` after `timeout`. The slot is taken inside the timed future, so waiting for one counts towards `timeout`.
fn limits<S: Clone + Send + Sync + 'static>(router: Router<S>, max: usize, timeout: Duration) -> Router<S> {
    let slots = Arc::new(tokio::sync::Semaphore::new(max));
    router
        .route_layer(middleware::from_fn(move |req, next: middleware::Next| {
            let slots = slots.clone();
            async move {
                // Never closed, so acquiring can't fail; answer 503 rather than panic if that ever changes.
                let Ok(_slot) = slots.acquire_owned().await else {
                    return StatusCode::SERVICE_UNAVAILABLE.into_response();
                };
                next.run(req).await
            }
        }))
        .route_layer(tower_http::timeout::TimeoutLayer::with_status_code(
            StatusCode::REQUEST_TIMEOUT,
            timeout,
        ))
}

/// All routes: `/mcp` (stateless Streamable HTTP) and `/healthz` (liveness, independent of the provider).
/// `/mcp` rejects a missing or unexpected `Host`, and a present but unexpected `Origin`, before MCP dispatch.
pub fn app(provider: Arc<dyn WineProvider>, host_port: u16) -> Router {
    let server = VivinoServer::new(provider);
    let mcp = StreamableHttpService::new(
        move || Ok(server.clone()),
        Arc::new(NeverSessionManager::default()),
        StreamableHttpServerConfig::default()
            .with_legacy_session_mode(false)
            .with_json_response(true)
            .with_allowed_hosts(allowed_hosts(host_port))
            .with_allowed_origins(allowed_origins(host_port)),
    );

    limits(
        Router::new().nest_service("/mcp", mcp),
        MAX_CONCURRENT_REQUESTS,
        REQUEST_TIMEOUT,
    )
    // Method and path only: no query strings, headers or bodies in the log. Added before /healthz to keep probes out.
    .layer(
        tower_http::trace::TraceLayer::new_for_http()
            .make_span_with(|req: &axum::extract::Request| {
                tracing::info_span!("request", method = %req.method(), path = req.uri().path())
            })
            .on_response(tower_http::trace::DefaultOnResponse::new().level(tracing::Level::INFO)),
    )
    .route("/healthz", get(|| async { "ok" }))
}

#[cfg(test)]
mod tests {
    use super::*;

    fn vars<'a>(pairs: &'a [(&'a str, &'a str)]) -> impl Fn(&str) -> Option<String> + 'a {
        move |key| pairs.iter().find(|(k, _)| *k == key).map(|(_, v)| (*v).to_owned())
    }

    #[test]
    fn config_defaults_to_loopback() {
        let config = HttpConfig::from_vars(vars(&[])).unwrap();
        assert_eq!(config.addr, DEFAULT_ADDR.parse().unwrap());
        assert_eq!(config.host_port, 8080);
    }

    #[test]
    fn config_reads_container_bind_and_mapped_port() {
        let config = HttpConfig::from_vars(vars(&[(ADDR_VAR, "0.0.0.0:8080"), (HOST_PORT_VAR, "18080")])).unwrap();
        assert_eq!(config.addr, "0.0.0.0:8080".parse().unwrap());
        assert_eq!(config.host_port, 18080);
    }

    #[test]
    fn config_rejects_bad_values() {
        assert!(HttpConfig::from_vars(vars(&[(ADDR_VAR, "localhost")])).is_err());
        assert!(HttpConfig::from_vars(vars(&[(HOST_PORT_VAR, "0")])).is_err());
        assert!(HttpConfig::from_vars(vars(&[(HOST_PORT_VAR, "x")])).is_err());
        assert!(HttpConfig::from_vars(vars(&[(ADDR_VAR, "127.0.0.1:0")])).is_err());
    }

    #[test]
    fn hosts_and_origins_are_loopback_with_port() {
        assert_eq!(allowed_hosts(9), ["127.0.0.1:9", "localhost:9"]);
        assert_eq!(allowed_origins(9), ["http://127.0.0.1:9", "http://localhost:9"]);
    }
}
