//! End to end over real HTTP: the router on an ephemeral loopback port, driven by rmcp's Streamable HTTP client, with
//! a deterministic fixture provider. Run with `--nocapture` to see the sanitized observations it prints.

use std::sync::{Arc, Mutex};

use rmcp::model::{CallToolRequestParams, CallToolResult, JsonObject};
use rmcp::service::RunningService;
use rmcp::transport::StreamableHttpClientTransport;
use rmcp::{RoleClient, ServiceExt};
use serde_json::{Value, json};
use tokio::io::{AsyncReadExt, AsyncWriteExt};
use vivino_mcp::provider::{ProviderError, ProviderFuture, WineProvider};
use vivino_mcp::wine::{Limit, SearchQuery, WineDetails, WineId, WineSummary};
use vivino_mcp::{Unconfigured, app};

/// Wines the fixture knows for the query "barolo": more than the default limit, so truncation is visible.
const BAROLO_MATCHES: usize = 12;

/// Answers by query text, and records every call so tests can prove validation happened before it.
#[derive(Default)]
struct Fixture {
    calls: Mutex<Vec<String>>,
}

impl Fixture {
    fn calls(&self) -> Vec<String> {
        self.calls.lock().unwrap().clone()
    }

    fn summary(n: usize) -> WineSummary {
        WineSummary {
            id: WineId::parse(&format!("barolo-{n}")).unwrap(),
            name: format!("Fixture Barolo {n}"),
            // Wine 2 has no known producer or region: both must be left out of the result.
            producer: (n != 2).then(|| "Fixture Cantina".to_owned()),
            region: (n != 2).then(|| "Piedmont".to_owned()),
        }
    }
}

impl WineProvider for Fixture {
    fn search<'a>(&'a self, query: &'a SearchQuery, limit: Limit) -> ProviderFuture<'a, Vec<WineSummary>> {
        self.calls
            .lock()
            .unwrap()
            .push(format!("search query={:?} limit={}", query.as_str(), limit.get()));
        let result = match query.as_str() {
            "barolo" => Ok((1..=BAROLO_MATCHES).take(limit.get()).map(Self::summary).collect()),
            "fixture:rate-limited" => Err(ProviderError::RateLimited),
            "fixture:timeout" => Err(ProviderError::Timeout),
            "fixture:malformed" => Err(ProviderError::Malformed),
            "fixture:upstream" => Err(ProviderError::Upstream),
            _ => Ok(Vec::new()),
        };
        Box::pin(std::future::ready(result))
    }

    fn details<'a>(&'a self, id: &'a WineId) -> ProviderFuture<'a, WineDetails> {
        self.calls.lock().unwrap().push(format!("details id={}", id.as_str()));
        let result = match id.as_str() {
            "barolo-1" => Ok(WineDetails {
                id: id.clone(),
                name: "Fixture Barolo 1".to_owned(),
                producer: Some("Fixture Cantina".to_owned()),
                region: Some("Piedmont".to_owned()),
                style: Some("red".to_owned()),
                grapes: Some(vec!["Nebbiolo".to_owned()]),
            }),
            "barolo-2" => Ok(WineDetails {
                id: id.clone(),
                name: "Fixture Barolo 2".to_owned(),
                producer: None,
                region: None,
                style: None,
                grapes: None,
            }),
            _ => Err(ProviderError::NotFound),
        };
        Box::pin(std::future::ready(result))
    }
}

/// Serves `app` on `127.0.0.1:0` and returns the port.
async fn serve(provider: Arc<dyn WineProvider>) -> u16 {
    let listener = tokio::net::TcpListener::bind("127.0.0.1:0").await.unwrap();
    let port = listener.local_addr().unwrap().port();
    let router = app(provider, port);
    tokio::spawn(async move { axum::serve(listener, router).await.unwrap() });
    port
}

async fn connect(port: u16) -> RunningService<RoleClient, ()> {
    let transport = StreamableHttpClientTransport::from_uri(format!("http://127.0.0.1:{port}/mcp"));
    ().serve(transport).await.expect("initialize")
}

async fn call(client: &RunningService<RoleClient, ()>, tool: &'static str, args: Value) -> CallToolResult {
    let Value::Object(args) = args else {
        panic!("arguments must be an object")
    };
    let args: JsonObject = args;
    client
        .peer()
        .call_tool(CallToolRequestParams::new(tool).with_arguments(args))
        .await
        .expect("tools/call")
}

/// The `{code, message}` of a failed call.
fn failure(result: &CallToolResult) -> Value {
    assert_eq!(result.is_error, Some(true), "expected a tool error: {result:?}");
    assert!(
        result.structured_content.is_none(),
        "errors carry no structured content"
    );
    let text = &result.content[0].as_text().expect("text content").text;
    serde_json::from_str(text).unwrap()
}

fn success(result: &CallToolResult) -> Value {
    assert_ne!(result.is_error, Some(true), "expected success: {result:?}");
    result.structured_content.clone().expect("structured content")
}

#[tokio::test]
async fn search_then_details_round_trip() {
    let fixture = Arc::new(Fixture::default());
    let port = serve(fixture.clone()).await;
    let client = connect(port).await;

    let info = client.peer_info().expect("initialize result");
    let server = info.server_info.clone().expect("server info");
    println!(
        "observed: initialize ok, server={} version={} protocol={:?}",
        server.name, server.version, info.protocol_version
    );
    assert_eq!(server.name, "vivino-mcp");

    let tools = client.peer().list_all_tools().await.unwrap();
    let names: Vec<_> = tools.iter().map(|t| t.name.as_ref()).collect();
    println!("observed: tools/list -> {names:?}");
    assert_eq!(names.len(), 2);
    for tool in &tools {
        let input = Value::Object((*tool.input_schema).clone());
        let output = Value::Object((*tool.output_schema.clone().expect("output schema")).clone());
        let read_only = tool.annotations.as_ref().and_then(|a| a.read_only_hint);
        println!("observed: {} read_only={read_only:?} input_schema={input}", tool.name);
        println!("observed: {} output_schema={output}", tool.name);
        assert_eq!(read_only, Some(true));
    }
    let search = tools.iter().find(|t| t.name == "search_wines").unwrap();
    assert_eq!(search.input_schema["required"], json!(["query"]));
    assert_eq!(search.input_schema["properties"]["limit"]["minimum"], json!(1));
    assert_eq!(search.input_schema["properties"]["limit"]["maximum"], json!(25));
    let details = tools.iter().find(|t| t.name == "get_wine_details").unwrap();
    assert_eq!(details.input_schema["required"], json!(["wine_id"]));

    // Padded query, no limit: trimmed, and the default of 10 applies.
    let found = success(&call(&client, "search_wines", json!({"query": "  barolo  "})).await);
    println!("observed: search_wines(\"  barolo  \") -> {found}");
    let wines = found["wines"].as_array().unwrap();
    assert_eq!(wines.len(), 10);
    assert_eq!(fixture.calls()[0], r#"search query="barolo" limit=10"#);
    assert_eq!(
        wines[0],
        json!({"id": "barolo-1", "name": "Fixture Barolo 1", "producer": "Fixture Cantina", "region": "Piedmont"})
    );
    // Unknown optional fields are omitted, not null.
    assert_eq!(wines[1], json!({"id": "barolo-2", "name": "Fixture Barolo 2"}));

    let limited = success(&call(&client, "search_wines", json!({"query": "barolo", "limit": 25})).await);
    assert_eq!(limited["wines"].as_array().unwrap().len(), BAROLO_MATCHES);

    // Round trip: the id from search feeds details.
    let id = wines[0]["id"].as_str().unwrap();
    let full = success(&call(&client, "get_wine_details", json!({"wine_id": id})).await);
    println!("observed: get_wine_details({id:?}) -> {full}");
    assert_eq!(
        full,
        json!({"id": "barolo-1", "name": "Fixture Barolo 1", "producer": "Fixture Cantina",
               "region": "Piedmont", "style": "red", "grapes": ["Nebbiolo"]})
    );
    let sparse = success(&call(&client, "get_wine_details", json!({"wine_id": "barolo-2"})).await);
    println!("observed: get_wine_details(\"barolo-2\") -> {sparse}");
    assert_eq!(sparse, json!({"id": "barolo-2", "name": "Fixture Barolo 2"}));

    client.cancel().await.unwrap();
}

#[tokio::test]
async fn empty_results_bad_input_and_upstream_failures_are_distinct() {
    let fixture = Arc::new(Fixture::default());
    let port = serve(fixture.clone()).await;
    let client = connect(port).await;

    let empty = success(&call(&client, "search_wines", json!({"query": "no such wine"})).await);
    println!("observed: search_wines(\"no such wine\") -> {empty}");
    assert_eq!(empty, json!({"wines": []}));

    // Any non-empty query fits the contract, however long: it reaches the provider, trimmed.
    let long = format!("  {}  ", "nebbiolo ".repeat(40).trim_end());
    let found = success(&call(&client, "search_wines", json!({"query": long})).await);
    println!(
        "observed: search_wines(<{}-char query>) -> {found}",
        long.chars().count()
    );
    assert_eq!(found, json!({"wines": []}));
    assert_eq!(
        fixture.calls().last().unwrap(),
        &format!("search query={:?} limit=10", long.trim())
    );

    // Rejected before the provider sees them.
    let before = fixture.calls().len();
    for (tool, args) in [
        ("search_wines", json!({"query": "   "})),
        ("search_wines", json!({"query": "barolo", "limit": 0})),
        ("search_wines", json!({"query": "barolo", "limit": 26})),
        ("search_wines", json!({})),
        ("search_wines", json!({"query": 7})),
        ("search_wines", json!({"query": "barolo", "limit": -1})),
        ("search_wines", json!({"query": "barolo", "limit": "5"})),
        ("search_wines", json!({"query": "barolo", "sort": "price"})),
        ("get_wine_details", json!({"wine_id": ["barolo-1"]})),
        ("get_wine_details", json!({"wine_id": "https://www.vivino.com/wines/1"})),
        ("get_wine_details", json!({"wine_id": ""})),
    ] {
        let error = failure(&call(&client, tool, args.clone()).await);
        println!("observed: {tool}({args}) -> {error}");
        assert_eq!(error["code"], "invalid_input");
        assert_eq!(error.as_object().unwrap().len(), 2, "only code and message: {error}");
    }
    assert_eq!(
        fixture.calls().len(),
        before,
        "invalid input must not reach the provider"
    );

    let mut codes = Vec::new();
    for (tool, args, code) in [
        ("get_wine_details", json!({"wine_id": "unknown-1"}), "not_found"),
        ("search_wines", json!({"query": "fixture:rate-limited"}), "rate_limited"),
        ("search_wines", json!({"query": "fixture:timeout"}), "timeout"),
        (
            "search_wines",
            json!({"query": "fixture:malformed"}),
            "malformed_upstream",
        ),
        ("search_wines", json!({"query": "fixture:upstream"}), "upstream_failure"),
    ] {
        let error = failure(&call(&client, tool, args.clone()).await);
        println!("observed: {tool}({args}) -> {error}");
        assert_eq!(error["code"], code);
        assert_eq!(error.as_object().unwrap().len(), 2, "only code and message: {error}");
        assert!(
            !error["message"].as_str().unwrap().contains("fixture"),
            "no input echoed: {error}"
        );
        codes.push(code);
    }
    codes.dedup();
    assert_eq!(codes.len(), 5, "every failure kind has its own code");

    client.cancel().await.unwrap();
}

#[tokio::test]
async fn shipped_provider_reports_not_configured() {
    let port = serve(Arc::new(Unconfigured)).await;
    let client = connect(port).await;
    assert_eq!(client.peer().list_all_tools().await.unwrap().len(), 2);
    for (tool, args) in [
        ("search_wines", json!({"query": "barolo"})),
        ("get_wine_details", json!({"wine_id": "barolo-1"})),
    ] {
        let error = failure(&call(&client, tool, args.clone()).await);
        println!("observed: unconfigured {tool}({args}) -> {error}");
        assert_eq!(error["code"], "provider_not_configured");
    }
    // Validation still comes first.
    let error = failure(&call(&client, "search_wines", json!({"query": ""})).await);
    assert_eq!(error["code"], "invalid_input");
    client.cancel().await.unwrap();
}

/// Sends one raw HTTP/1.1 request (so headers are exactly what the test says) and returns the status code.
async fn raw_status(port: u16, path: &str, headers: &[&str], body: &str) -> u16 {
    let mut stream = tokio::net::TcpStream::connect(("127.0.0.1", port)).await.unwrap();
    let extra = headers.iter().flat_map(|h| [*h, "\r\n"]).collect::<String>();
    let request = format!(
        "POST {path} HTTP/1.1\r\n{extra}Content-Type: application/json\r\nAccept: application/json, text/event-stream\r\n\
         MCP-Protocol-Version: 2025-06-18\r\nContent-Length: {}\r\nConnection: close\r\n\r\n{body}",
        body.len()
    );
    stream.write_all(request.as_bytes()).await.unwrap();
    let mut response = Vec::new();
    stream.read_to_end(&mut response).await.unwrap();
    let response = String::from_utf8_lossy(&response);
    let status = response.split_whitespace().nth(1).expect("status line");
    status.parse().unwrap()
}

#[tokio::test]
async fn host_and_origin_are_checked_before_dispatch() {
    let fixture = Arc::new(Fixture::default());
    let port = serve(fixture.clone()).await;
    let call = r#"{"jsonrpc":"2.0","id":1,"method":"tools/call","params":{"name":"search_wines","arguments":{"query":"barolo"}}}"#;
    let good_host = format!("Host: 127.0.0.1:{port}");
    let localhost = format!("Host: localhost:{port}");
    let wrong_port = format!("Host: 127.0.0.1:{}", port.wrapping_add(1));
    let good_origin = format!("Origin: http://localhost:{port}");
    let https_origin = format!("Origin: https://127.0.0.1:{port}");
    let other_port_origin = format!("Origin: http://127.0.0.1:{}", port.wrapping_add(1));

    // Positive controls: the same request with an accepted Host reaches the provider.
    for headers in [vec![good_host.as_str()], vec![localhost.as_str(), good_origin.as_str()]] {
        let status = raw_status(port, "/mcp", &headers, call).await;
        println!("observed: {headers:?} -> {status}");
        assert_eq!(status, 200);
    }
    let reached = fixture.calls().len();
    assert_eq!(reached, 2);

    let localhost_origin = format!("Origin: http://localhost:{port}");
    let origin_with_path = format!("Origin: http://127.0.0.1:{port}/x");
    let rejected: [(&str, Vec<&str>); 10] = [
        ("missing Host, no Origin", vec![]),
        ("two Host headers", vec![good_host.as_str(), localhost.as_str()]),
        (
            "right Host, Origin for the other loopback name",
            vec![good_host.as_str(), localhost_origin.as_str()],
        ),
        (
            "right Host, Origin with a path",
            vec![good_host.as_str(), origin_with_path.as_str()],
        ),
        ("wrong host, no Origin", vec!["Host: evil.example"]),
        ("wrong host with port, no Origin", vec!["Host: evil.example:80"]),
        ("right host, wrong port, no Origin", vec![wrong_port.as_str()]),
        (
            "right Host, foreign Origin",
            vec![good_host.as_str(), "Origin: http://evil.example"],
        ),
        (
            "right Host, https Origin",
            vec![good_host.as_str(), https_origin.as_str()],
        ),
        (
            "right Host, Origin on another port",
            vec![good_host.as_str(), other_port_origin.as_str()],
        ),
    ];
    for (case, headers) in rejected {
        let status = raw_status(port, "/mcp", &headers, call).await;
        println!("observed: {case} {headers:?} -> {status}");
        assert!(status == 400 || status == 403, "{case}: {status}");
    }
    // Absolute-form targets: without Host, and naming another authority than Host.
    for (case, target, headers) in [
        ("absolute-form, no Host", format!("http://127.0.0.1:{port}/mcp"), vec![]),
        (
            "absolute-form to another authority",
            "http://evil.example/mcp".to_owned(),
            vec![good_host.as_str()],
        ),
    ] {
        let status = raw_status(port, &target, &headers, call).await;
        println!("observed: {case} POST {target} {headers:?} -> {status}");
        assert!(status == 400 || status == 403, "{case}: {status}");
    }
    assert_eq!(
        fixture.calls().len(),
        reached,
        "rejected requests must not reach the provider"
    );

    // Liveness does not depend on the provider or the MCP checks.
    let mut stream = tokio::net::TcpStream::connect(("127.0.0.1", port)).await.unwrap();
    stream
        .write_all(b"GET /healthz HTTP/1.1\r\nHost: anything\r\nConnection: close\r\n\r\n")
        .await
        .unwrap();
    let mut response = String::new();
    stream.read_to_string(&mut response).await.unwrap();
    assert!(response.starts_with("HTTP/1.1 200"), "{response}");
}
