//! The MCP tools. Inputs are parsed here, before any provider call; results and failures leave as typed values.

use std::sync::Arc;

use rmcp::handler::server::tool::{IntoCallToolResult, ToolRouter, schema_for_type};
use rmcp::handler::server::wrapper::{Json, Parameters};
use rmcp::model::{
    CallToolResponse, CallToolResult, ContentBlock, Implementation, JsonObject, ServerCapabilities, ServerConfig,
};
use rmcp::{ErrorData, ServerHandler, tool, tool_handler, tool_router};
use schemars::JsonSchema;
use serde::de::DeserializeOwned;
use serde::{Deserialize, Serialize};

use crate::provider::{ProviderError, WineProvider};
use crate::wine::{InputError, Limit, SearchQuery, SearchResults, WineDetails, WineId};

const INSTRUCTIONS: &str = "Read-only Vivino wine data. Use search_wines to find wines by name, producer, region \
                            or grape, then get_wine_details with an id from its results. Failed calls return a JSON \
                            object with a stable `code` and a `message`.";

#[derive(Debug, Deserialize, JsonSchema)]
#[serde(deny_unknown_fields)]
pub struct SearchWinesParams {
    /// Free text: a wine, producer, region or grape. Surrounding whitespace is ignored.
    pub query: String,
    /// How many wines to return, 1 to 25. Defaults to 10.
    #[schemars(range(min = 1, max = 25))]
    pub limit: Option<u32>,
}

#[derive(Debug, Deserialize, JsonSchema)]
#[serde(deny_unknown_fields)]
pub struct GetWineDetailsParams {
    /// An id from a search_wines result. Not a URL.
    pub wine_id: String,
}

/// The stable code a failed tool call carries; clients branch on this, not on the message.
#[derive(Debug, Clone, Copy, PartialEq, Eq, Serialize)]
#[serde(rename_all = "snake_case")]
pub enum ErrorCode {
    InvalidInput,
    NotFound,
    RateLimited,
    Timeout,
    MalformedUpstream,
    UpstreamFailure,
    ProviderNotConfigured,
}

/// A failed tool call: `isError: true` with `{"code", "message"}` as its text. Never holds upstream text.
#[derive(Debug, Clone, PartialEq, Eq, Serialize)]
pub struct ToolFailure {
    pub code: ErrorCode,
    pub message: String,
}

/// Arguments as the advertised schema describes them. Decoding happens here rather than in rmcp's `Parameters<T>`, so
/// a missing field, a wrong type or an out-of-range number is an `invalid_input` tool error like any other bad input,
/// and the message never echoes the arguments.
fn decode<T: DeserializeOwned>(tool: &'static str, args: JsonObject) -> Result<T, ToolFailure> {
    serde_json::from_value(serde_json::Value::Object(args)).map_err(|_| {
        logged(
            tool,
            ToolFailure {
                code: ErrorCode::InvalidInput,
                message: format!("arguments do not match the {tool} input schema"),
            },
        )
    })
}

impl From<InputError> for ToolFailure {
    fn from(error: InputError) -> Self {
        Self {
            code: ErrorCode::InvalidInput,
            message: error.to_string(),
        }
    }
}

impl From<ProviderError> for ToolFailure {
    fn from(error: ProviderError) -> Self {
        let (code, message) = match error {
            ProviderError::NotFound => (ErrorCode::NotFound, "no wine has this id"),
            ProviderError::RateLimited => (ErrorCode::RateLimited, "the wine data source is rate limiting requests"),
            ProviderError::Timeout => (ErrorCode::Timeout, "the wine data source did not answer in time"),
            ProviderError::Malformed => (
                ErrorCode::MalformedUpstream,
                "the wine data source returned data in an unexpected shape",
            ),
            ProviderError::Upstream => (ErrorCode::UpstreamFailure, "the wine data source failed"),
            ProviderError::NotConfigured => (
                ErrorCode::ProviderNotConfigured,
                "this server has no authorized wine data source configured",
            ),
        };
        Self {
            code,
            message: message.to_owned(),
        }
    }
}

impl IntoCallToolResult for ToolFailure {
    fn into_call_tool_result(self) -> Result<CallToolResponse, ErrorData> {
        let text = serde_json::to_string(&self)
            .map_err(|e| ErrorData::internal_error(format!("serialize tool error: {e}"), None))?;
        Ok(CallToolResult::error(vec![ContentBlock::text(text)]).into())
    }
}

fn logged(tool: &'static str, failure: ToolFailure) -> ToolFailure {
    // The code only: inputs and upstream details stay out of the log.
    tracing::warn!(tool, code = ?failure.code, "tool call failed");
    failure
}

#[derive(Clone)]
pub struct VivinoServer {
    provider: Arc<dyn WineProvider>,
    tool_router: ToolRouter<Self>,
}

#[tool_router]
impl VivinoServer {
    pub fn new(provider: Arc<dyn WineProvider>) -> Self {
        Self {
            provider,
            tool_router: Self::tool_router(),
        }
    }

    #[tool(
        description = "Search Vivino wines by free text (wine, producer, region or grape). Returns up to `limit` \
                       wines with an id for get_wine_details; an empty list means no match.",
        input_schema = schema_for_type::<SearchWinesParams>(),
        annotations(title = "Search wines", read_only_hint = true, open_world_hint = true)
    )]
    pub async fn search_wines(
        &self,
        Parameters(args): Parameters<JsonObject>,
    ) -> Result<Json<SearchResults>, ToolFailure> {
        let params: SearchWinesParams = decode("search_wines", args)?;
        let parsed = SearchQuery::parse(&params.query).and_then(|q| Ok((q, Limit::parse(params.limit)?)));
        let (query, limit) = parsed.map_err(|e| logged("search_wines", e.into()))?;
        let mut wines = self
            .provider
            .search(&query, limit)
            .await
            .map_err(|e| logged("search_wines", e.into()))?;
        wines.truncate(limit.get());
        Ok(Json(SearchResults { wines }))
    }

    #[tool(
        description = "Details of one wine by an id from search_wines: name, producer, region, style and grapes \
                       where known.",
        input_schema = schema_for_type::<GetWineDetailsParams>(),
        annotations(title = "Get wine details", read_only_hint = true, open_world_hint = true)
    )]
    pub async fn get_wine_details(
        &self,
        Parameters(args): Parameters<JsonObject>,
    ) -> Result<Json<WineDetails>, ToolFailure> {
        let params: GetWineDetailsParams = decode("get_wine_details", args)?;
        let id = WineId::parse(&params.wine_id).map_err(|e| logged("get_wine_details", e.into()))?;
        let details = self
            .provider
            .details(&id)
            .await
            .map_err(|e| logged("get_wine_details", e.into()))?;
        Ok(Json(details))
    }
}

// The macro-generated list_tools has nothing to await.
#[allow(clippy::unused_async_trait_impl)]
#[tool_handler(router = self.tool_router)]
impl ServerHandler for VivinoServer {
    fn get_info(&self) -> ServerConfig {
        ServerConfig::new(ServerCapabilities::builder().enable_tools().build())
            .with_server_info(Implementation::new(env!("CARGO_PKG_NAME"), env!("CARGO_PKG_VERSION")))
            .with_instructions(INSTRUCTIONS)
    }
}
