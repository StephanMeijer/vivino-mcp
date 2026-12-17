//! The tool contract: inputs parsed at the boundary, and the structured results both tools return.

use std::fmt;

use schemars::JsonSchema;
use serde::Serialize;

/// Longest search text accepted, in characters, after trimming.
pub const MAX_QUERY_CHARS: usize = 200;
/// Results returned when the caller gives no limit.
pub const DEFAULT_LIMIT: u8 = 10;
/// Most results one search may return.
pub const MAX_LIMIT: u8 = 25;
/// Longest wine ID accepted.
pub const MAX_WINE_ID_CHARS: usize = 64;

/// Why a tool input was rejected. The messages describe the rule, never echo the input.
#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub enum InputError {
    EmptyQuery,
    QueryTooLong,
    LimitOutOfRange,
    InvalidWineId,
}

impl fmt::Display for InputError {
    fn fmt(&self, f: &mut fmt::Formatter<'_>) -> fmt::Result {
        match self {
            Self::EmptyQuery => f.write_str("query must contain text"),
            Self::QueryTooLong => write!(f, "query must be at most {MAX_QUERY_CHARS} characters"),
            Self::LimitOutOfRange => write!(f, "limit must be between 1 and {MAX_LIMIT}"),
            Self::InvalidWineId => write!(
                f,
                "wine_id must be an ID returned by search_wines: 1 to {MAX_WINE_ID_CHARS} letters, digits, '-' or '_'"
            ),
        }
    }
}

impl std::error::Error for InputError {}

/// Search text, trimmed and non-empty.
#[derive(Debug, Clone, PartialEq, Eq)]
pub struct SearchQuery(String);

impl SearchQuery {
    pub fn parse(raw: &str) -> Result<Self, InputError> {
        let trimmed = raw.trim();
        if trimmed.is_empty() {
            return Err(InputError::EmptyQuery);
        }
        if trimmed.chars().count() > MAX_QUERY_CHARS {
            return Err(InputError::QueryTooLong);
        }
        Ok(Self(trimmed.to_owned()))
    }

    pub fn as_str(&self) -> &str {
        &self.0
    }
}

/// How many results a search returns: 1 to [`MAX_LIMIT`], [`DEFAULT_LIMIT`] when not given.
#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub struct Limit(u8);

impl Limit {
    pub fn parse(raw: Option<u32>) -> Result<Self, InputError> {
        let Some(raw) = raw else {
            return Ok(Self(DEFAULT_LIMIT));
        };
        u8::try_from(raw)
            .ok()
            .filter(|n| (1..=MAX_LIMIT).contains(n))
            .map(Self)
            .ok_or(InputError::LimitOutOfRange)
    }

    pub fn get(self) -> usize {
        usize::from(self.0)
    }
}

/// An opaque wine ID, as handed out by `search_wines`. Restricted to `[A-Za-z0-9_-]`, so a URL or path is never one.
#[derive(Debug, Clone, PartialEq, Eq, Hash, Serialize, JsonSchema)]
#[serde(transparent)]
pub struct WineId(String);

impl WineId {
    pub fn parse(raw: &str) -> Result<Self, InputError> {
        let valid = !raw.is_empty()
            && raw.len() <= MAX_WINE_ID_CHARS
            && raw.bytes().all(|b| b.is_ascii_alphanumeric() || b == b'-' || b == b'_');
        if valid {
            Ok(Self(raw.to_owned()))
        } else {
            Err(InputError::InvalidWineId)
        }
    }

    pub fn as_str(&self) -> &str {
        &self.0
    }
}

/// One search hit. Unknown optional fields are left out.
#[derive(Debug, Clone, PartialEq, Eq, Serialize, JsonSchema)]
pub struct WineSummary {
    /// Pass to get_wine_details.
    pub id: WineId,
    pub name: String,
    #[serde(skip_serializing_if = "Option::is_none")]
    pub producer: Option<String>,
    #[serde(skip_serializing_if = "Option::is_none")]
    pub region: Option<String>,
}

/// The result of `search_wines`. An empty list is a successful search with no matches.
#[derive(Debug, Clone, PartialEq, Eq, Serialize, JsonSchema)]
pub struct SearchResults {
    pub wines: Vec<WineSummary>,
}

/// The result of `get_wine_details`. Unknown optional fields are left out.
#[derive(Debug, Clone, PartialEq, Eq, Serialize, JsonSchema)]
pub struct WineDetails {
    pub id: WineId,
    pub name: String,
    #[serde(skip_serializing_if = "Option::is_none")]
    pub producer: Option<String>,
    #[serde(skip_serializing_if = "Option::is_none")]
    pub region: Option<String>,
    /// For example red, white, sparkling.
    #[serde(skip_serializing_if = "Option::is_none")]
    pub style: Option<String>,
    #[serde(skip_serializing_if = "Option::is_none")]
    pub grapes: Option<Vec<String>>,
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn query_is_trimmed_and_bounded() {
        assert_eq!(SearchQuery::parse("  barolo \n").unwrap().as_str(), "barolo");
        assert_eq!(SearchQuery::parse(" \t "), Err(InputError::EmptyQuery));
        assert!(SearchQuery::parse(&"é".repeat(MAX_QUERY_CHARS)).is_ok());
        assert_eq!(
            SearchQuery::parse(&"a".repeat(MAX_QUERY_CHARS + 1)),
            Err(InputError::QueryTooLong)
        );
    }

    #[test]
    fn limit_defaults_and_bounds() {
        assert_eq!(Limit::parse(None).unwrap().get(), usize::from(DEFAULT_LIMIT));
        assert_eq!(Limit::parse(Some(1)).unwrap().get(), 1);
        assert_eq!(Limit::parse(Some(25)).unwrap().get(), 25);
        for bad in [0, 26, 256, u32::MAX] {
            assert_eq!(Limit::parse(Some(bad)), Err(InputError::LimitOutOfRange), "{bad}");
        }
    }

    #[test]
    fn wine_id_is_opaque_token_not_url() {
        assert!(WineId::parse("w-1_A").is_ok());
        for bad in [
            "",
            "https://www.vivino.com/wines/1",
            "../etc",
            "a b",
            "ü",
            &"a".repeat(MAX_WINE_ID_CHARS + 1),
        ] {
            assert_eq!(WineId::parse(bad), Err(InputError::InvalidWineId), "{bad}");
        }
    }
}
