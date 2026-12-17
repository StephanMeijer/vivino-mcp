//! Where wine data comes from. The tools only see this trait, so the authorized Vivino adapter (not part of this
//! release) and test fixtures plug in the same way.

use std::future::Future;
use std::pin::Pin;

use crate::wine::{Limit, SearchQuery, WineDetails, WineId, WineSummary};

/// What can go wrong behind the provider boundary. Carries no upstream text: tool errors must never leak credentials
/// or raw upstream responses.
#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub enum ProviderError {
    /// No wine has this ID.
    NotFound,
    /// The upstream asked us to slow down. Not retried automatically.
    RateLimited,
    Timeout,
    /// The upstream answered, but not in the shape its contract promises.
    Malformed,
    /// Any other upstream failure.
    Upstream,
    /// This build has no authorized data source.
    NotConfigured,
}

pub type ProviderFuture<'a, T> = Pin<Box<dyn Future<Output = Result<T, ProviderError>> + Send + 'a>>;

/// A source of wine data. Implementations get inputs that are already validated.
pub trait WineProvider: Send + Sync + 'static {
    /// Wines matching `query`, at most `limit` of them; an empty list when nothing matches.
    fn search<'a>(&'a self, query: &'a SearchQuery, limit: Limit) -> ProviderFuture<'a, Vec<WineSummary>>;

    /// One wine by an ID `search` returned.
    fn details<'a>(&'a self, id: &'a WineId) -> ProviderFuture<'a, WineDetails>;
}

/// The provider the binary ships with until authorized Vivino access exists: every call fails with
/// [`ProviderError::NotConfigured`].
#[derive(Debug, Clone, Copy, Default)]
pub struct Unconfigured;

impl WineProvider for Unconfigured {
    fn search<'a>(&'a self, _query: &'a SearchQuery, _limit: Limit) -> ProviderFuture<'a, Vec<WineSummary>> {
        Box::pin(std::future::ready(Err(ProviderError::NotConfigured)))
    }

    fn details<'a>(&'a self, _id: &'a WineId) -> ProviderFuture<'a, WineDetails> {
        Box::pin(std::future::ready(Err(ProviderError::NotConfigured)))
    }
}
