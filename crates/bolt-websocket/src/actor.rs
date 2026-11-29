//! WebSocket actor that bridges Actix and Python
//!
//! Handles the WebSocket connection lifecycle, heartbeat, and message forwarding.

use actix::{Actor, ActorContext, AsyncContext, Handler, StreamHandler};
use actix_web_actors::ws;
use std::time::{Duration, Instant};
use tokio::sync::mpsc;

use super::ConnectionSlot;
use super::config::WsConfig;
use super::fragments::{FragmentJoiner, Joined};
use super::messages::{SendToClient, WsMessage};

/// How often each connection polls the process-wide drain flag.
const DRAIN_POLL_INTERVAL: Duration = Duration::from_millis(250);

/// WebSocket actor that bridges Actix and Python
pub struct WebSocketActor {
    /// Client heartbeat tracking
    hb: Instant,
    /// Channel to send received messages to Python handler
    to_python_tx: mpsc::Sender<WsMessage>,
    /// Count in the active connections, released when the actor drops
    _slot: ConnectionSlot,
    /// Close code if connection was closed
    close_code: Option<u16>,
    /// Heartbeat interval (from cached config)
    heartbeat_interval: Duration,
    /// Client timeout (from cached config)
    client_timeout: Duration,
    /// Max message size (from cached config)
    max_message_size: usize,
    /// Joins the fragments of a message
    fragments: FragmentJoiner,
}

impl WebSocketActor {
    /// Create the actor of an accepted connection.
    pub(crate) fn new(
        to_python_tx: mpsc::Sender<WsMessage>,
        slot: ConnectionSlot,
        config: &WsConfig,
    ) -> Self {
        WebSocketActor {
            hb: Instant::now(),
            to_python_tx,
            _slot: slot,
            close_code: None,
            heartbeat_interval: config.heartbeat_interval,
            client_timeout: config.client_timeout,
            max_message_size: config.max_message_size,
            fragments: FragmentJoiner::new(config.max_message_size),
        }
    }

    /// Start heartbeat process
    fn start_heartbeat(&self, ctx: &mut ws::WebsocketContext<Self>) {
        let timeout = self.client_timeout;
        ctx.run_interval(self.heartbeat_interval, move |act, ctx| {
            if Instant::now().duration_since(act.hb) > timeout {
                // Send disconnect to Python
                let _ = act
                    .to_python_tx
                    .try_send(WsMessage::Disconnect { code: 1001 });
                ctx.stop();
                return;
            }
            ctx.ping(b"");
        });
    }

    /// Poll the process-wide drain flag; when the server begins shutting
    /// down (stop or recycle), close the connection with 1012 (Service
    /// Restart) so clients know to reconnect — they'll land on a healthy
    /// worker via SO_REUSEPORT.
    fn start_drain_watch(&self, ctx: &mut ws::WebsocketContext<Self>) {
        ctx.run_interval(DRAIN_POLL_INTERVAL, |act, ctx| {
            if super::is_draining() && act.close_code.is_none() {
                act.close_code = Some(1012);
                ctx.close(Some(ws::CloseReason {
                    code: ws::CloseCode::Restart,
                    description: Some("server restarting".to_string()),
                }));
                ctx.stop();
            }
        });
    }

    /// Close connection with error code when Python channel fails
    fn close_on_channel_error(&mut self, ctx: &mut ws::WebsocketContext<Self>, error: &str) {
        eprintln!("[django-bolt] {}", error);
        self.fail(ctx, 1011);
    }

    /// Send a close frame with `code` and stop. `stopped` gives the code to Python.
    fn fail(&mut self, ctx: &mut ws::WebsocketContext<Self>, code: u16) {
        let description = match code {
            1007 => "Invalid UTF-8",
            1009 => "Message too large",
            1011 => "Internal server error",
            _ => "Protocol error",
        };
        self.close_code = Some(code);
        ctx.close(Some(ws::CloseReason {
            code: ws::CloseCode::from(code),
            description: Some(description.to_string()),
        }));
        ctx.stop();
    }

    /// Give a complete message to the Python handler.
    fn forward(&mut self, ctx: &mut ws::WebsocketContext<Self>, message: WsMessage) {
        // Close the connection if the channel fails.
        if let Err(e) = self.to_python_tx.try_send(message) {
            self.close_on_channel_error(
                ctx,
                &format!("Failed to forward a message to Python: {}", e),
            );
        }
    }
}

impl Actor for WebSocketActor {
    type Context = ws::WebsocketContext<Self>;

    fn started(&mut self, ctx: &mut Self::Context) {
        self.start_heartbeat(ctx);
        self.start_drain_watch(ctx);
    }

    fn stopped(&mut self, _ctx: &mut Self::Context) {
        // Notify Python handler that connection is closed
        let code = self.close_code.unwrap_or(1000);
        let _ = self.to_python_tx.try_send(WsMessage::Disconnect { code });
    }
}

/// Handle messages from Python to send to client
impl Handler<SendToClient> for WebSocketActor {
    type Result = ();

    fn handle(&mut self, msg: SendToClient, ctx: &mut Self::Context) {
        match msg.0 {
            // The actor exists only after the handler accepts the connection.
            WsMessage::SendText(text) => ctx.text(text),
            WsMessage::SendBinary(data) => ctx.binary(data),
            WsMessage::Close { code, reason } => {
                self.close_code = Some(code);
                ctx.close(Some(ws::CloseReason {
                    code: ws::CloseCode::Other(code),
                    description: if reason.is_empty() {
                        None
                    } else {
                        Some(reason)
                    },
                }));
                ctx.stop();
            }
            _ => {}
        }
    }
}

/// Handle incoming WebSocket messages from client
impl StreamHandler<Result<ws::Message, ws::ProtocolError>> for WebSocketActor {
    fn handle(&mut self, msg: Result<ws::Message, ws::ProtocolError>, ctx: &mut Self::Context) {
        match msg {
            Ok(ws::Message::Ping(msg)) => {
                self.hb = Instant::now();
                ctx.pong(&msg);
            }
            Ok(ws::Message::Pong(_)) => {
                self.hb = Instant::now();
            }
            Ok(ws::Message::Text(text)) => {
                self.hb = Instant::now();
                // The codec refuses a frame over the limit, so this is a guard only.
                if text.len() > self.max_message_size {
                    self.fail(ctx, 1009);
                    return;
                }
                self.forward(ctx, WsMessage::Text(text.to_string()));
            }
            Ok(ws::Message::Binary(bin)) => {
                self.hb = Instant::now();
                if bin.len() > self.max_message_size {
                    self.fail(ctx, 1009);
                    return;
                }
                self.forward(ctx, WsMessage::Binary(bin.to_vec()));
            }
            Ok(ws::Message::Continuation(item)) => {
                self.hb = Instant::now();
                match self.fragments.push(item) {
                    Ok(None) => {}
                    Ok(Some(Joined::Text(text))) => self.forward(ctx, WsMessage::Text(text)),
                    Ok(Some(Joined::Binary(data))) => self.forward(ctx, WsMessage::Binary(data)),
                    Err(error) => {
                        log::debug!("WebSocket message refused: {:?}", error);
                        self.fail(ctx, error.close_code());
                    }
                }
            }
            Ok(ws::Message::Close(reason)) => {
                let code = reason
                    .as_ref()
                    .map(|r| match r.code {
                        ws::CloseCode::Normal => 1000,
                        ws::CloseCode::Away => 1001,
                        ws::CloseCode::Protocol => 1002,
                        ws::CloseCode::Unsupported => 1003,
                        ws::CloseCode::Abnormal => 1006,
                        ws::CloseCode::Invalid => 1007,
                        ws::CloseCode::Policy => 1008,
                        ws::CloseCode::Size => 1009,
                        ws::CloseCode::Extension => 1010,
                        ws::CloseCode::Error => 1011,
                        ws::CloseCode::Restart => 1012,
                        ws::CloseCode::Again => 1013,
                        ws::CloseCode::Other(c) => c,
                        _ => 1000, // Unknown close codes default to normal
                    })
                    .unwrap_or(1000);
                self.close_code = Some(code);
                let _ = self.to_python_tx.try_send(WsMessage::Disconnect { code });
                ctx.close(reason);
                ctx.stop();
            }
            Err(e) => {
                // A client controls how often this happens, so log at debug level only.
                log::debug!("WebSocket protocol error: {}", e);
                self.fail(ctx, protocol_error_close_code(&e));
            }
            // actix-web-actors never gives `Nop` to the actor.
            Ok(ws::Message::Nop) => {}
        }
    }
}

/// The close code for an error of the frame codec (RFC 6455 section 7.4.1).
///
/// actix-web-actors gives invalid UTF-8 in a text frame as an `Io` error of
/// kind `Other`. Its text is the text of `std::str::Utf8Error`. A broken
/// payload stream gives an `Io` error of kind `Other` too, with other text.
fn protocol_error_close_code(error: &ws::ProtocolError) -> u16 {
    match error {
        ws::ProtocolError::Overflow => 1009,
        ws::ProtocolError::Io(io) if io.kind() == std::io::ErrorKind::Other => {
            let text = io.to_string();
            if text.starts_with("invalid utf-8 sequence")
                || text.starts_with("incomplete utf-8 byte sequence")
            {
                1007
            } else {
                1002
            }
        }
        _ => 1002,
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    use std::io;

    /// The error that actix-web-actors makes for a text frame with invalid UTF-8.
    /// Its `ByteString::try_from` gives the `Utf8Error` of `str::from_utf8`.
    fn invalid_text_error(data: &'static [u8]) -> ws::ProtocolError {
        let error = std::str::from_utf8(data).unwrap_err();
        ws::ProtocolError::Io(io::Error::other(format!("{}", error)))
    }

    #[test]
    fn protocol_errors_map_to_close_codes() {
        assert_eq!(
            protocol_error_close_code(&invalid_text_error(b"\xff")),
            1007
        );
        assert_eq!(
            protocol_error_close_code(&invalid_text_error(b"a\xe2\x82")),
            1007
        );
        assert_eq!(
            protocol_error_close_code(&ws::ProtocolError::Overflow),
            1009
        );
        let reserved_bits = ws::ProtocolError::Io(io::Error::new(
            io::ErrorKind::InvalidData,
            "Received a frame with non-zero reserved bits",
        ));
        for error in [
            reserved_bits,
            ws::ProtocolError::UnmaskedFrame,
            ws::ProtocolError::InvalidOpcode(3),
            ws::ProtocolError::InvalidLength(126),
            ws::ProtocolError::BadOpCode,
            ws::ProtocolError::ContinuationNotStarted,
            ws::ProtocolError::ContinuationStarted,
            ws::ProtocolError::ContinuationFragment(actix_http::ws::OpCode::Ping),
            // A broken payload stream is not a UTF-8 error.
            ws::ProtocolError::Io(io::Error::other("Payload reached EOF")),
        ] {
            assert_eq!(protocol_error_close_code(&error), 1002, "{error}");
        }
    }
}
