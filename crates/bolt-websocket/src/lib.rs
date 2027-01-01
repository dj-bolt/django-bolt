//! WebSocket support for Django-Bolt
//!
//! This module provides WebSocket support with proper Python handler integration.
//! Tokio channels connect the response stream to the Python handler.
//!
//! ## Module Structure
//!
//! - `config` - Cached configuration (read once at startup)
//! - `messages` - Messages for the Python handler
//! - `connection` - WebSocket response stream
//! - `fragments` - Joins the fragments of a message
//! - `frame_limit` - Refuses a frame over the size limit at its header
//! - `router` - WebSocket route matching
//! - `handler` - HTTP upgrade handler
//! - `origin` - Origin check of the handshake

pub mod config;
mod connection;
mod fragments;
mod frame_limit;
pub mod handler;
pub mod messages;
pub mod origin;
mod replies;
pub mod router;

use std::sync::atomic::{AtomicBool, AtomicUsize, Ordering};

// Re-export public API
pub use config::WsConfig;
pub use handler::{
    WsTarget, handle_websocket_upgrade, is_websocket_upgrade, requested_subprotocols,
};
#[allow(unused_imports)] // Re-exported for external use
pub use messages::WsMessage;
#[allow(unused_imports)] // Re-exported for external use
pub use router::WebSocketRoute;
pub use router::WebSocketRouter;

/// Process-wide WebSocket router, set once at server startup.
pub static GLOBAL_WEBSOCKET_ROUTER: once_cell::sync::OnceCell<std::sync::Arc<WebSocketRouter>> =
    once_cell::sync::OnceCell::new();

/// Global counter for active WebSocket connections
pub static ACTIVE_WS_CONNECTIONS: AtomicUsize = AtomicUsize::new(0);

/// One count in `ACTIVE_WS_CONNECTIONS`, released on drop.
///
/// The upgrade holds the slot while the handler decides the handshake.
/// The response stream takes it on accept. A refused or dropped handshake releases it.
pub(crate) struct ConnectionSlot(());

impl ConnectionSlot {
    pub(crate) fn try_acquire(limit: usize) -> Result<Self, usize> {
        ACTIVE_WS_CONNECTIONS
            .try_update(Ordering::Relaxed, Ordering::Relaxed, |count| {
                (count < limit).then(|| count + 1)
            })
            .map(|_| ConnectionSlot(()))
    }
}

impl Drop for ConnectionSlot {
    fn drop(&mut self) {
        ACTIVE_WS_CONNECTIONS.fetch_sub(1, Ordering::Relaxed);
    }
}

/// Process-wide flag: the server is shutting down or being recycled.
///
/// While draining, new WebSocket upgrades are refused with 503 and existing
/// connections are closed with 1012 (Service Restart) so clients reconnect
/// and land on a healthy worker (SO_REUSEPORT routes them there).
static DRAINING: AtomicBool = AtomicBool::new(false);

/// Begin draining WebSocket connections (called once on shutdown signal).
pub fn begin_drain() {
    DRAINING.store(true, Ordering::Release);
}

/// Whether the server is currently draining for shutdown/recycle.
pub fn is_draining() -> bool {
    DRAINING.load(Ordering::Acquire)
}

#[cfg(test)]
mod tests {
    use super::ConnectionSlot;

    #[test]
    fn the_connection_limit_includes_pending_upgrades() {
        let _pending = ConnectionSlot::try_acquire(usize::MAX).unwrap();
        assert!(ConnectionSlot::try_acquire(1).is_err());
        assert!(ConnectionSlot::try_acquire(0).is_err());
    }
}
