use std::sync::Arc;

use tokio::signal::unix::{SignalKind, signal};
use vivino_mcp::{HttpConfig, Unconfigured};

#[tokio::main]
async fn main() -> anyhow::Result<()> {
    tracing_subscriber::fmt::init();
    anyhow::ensure!(
        std::env::args().skip(1).all(|a| a == "serve"),
        "usage: vivino-mcp [serve]"
    );
    let config = HttpConfig::from_vars(|key| std::env::var(key).ok())?;
    // No authorized Vivino access yet: every valid tool call answers `provider_not_configured`.
    let app = vivino_mcp::app(Arc::new(Unconfigured), config.host_port);
    let listener = tokio::net::TcpListener::bind(config.addr).await?;
    tracing::info!(addr = %config.addr, host_port = config.host_port, "listening");
    axum::serve(listener, app).with_graceful_shutdown(shutdown()).await?;
    Ok(())
}

/// Docker stops containers with SIGTERM; PID 1 ignores it unless handled.
async fn shutdown() {
    let term = signal(SignalKind::terminate());
    let term = async {
        match term {
            Ok(mut term) => drop(term.recv().await),
            // Without the handler, only Ctrl-C stops the server.
            Err(e) => {
                tracing::warn!("no SIGTERM handler: {e}");
                std::future::pending::<()>().await;
            }
        }
    };
    tokio::select! {
        _ = tokio::signal::ctrl_c() => {}
        () = term => {}
    }
    tracing::info!("shutting down");
}
