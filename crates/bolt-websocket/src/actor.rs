//! WebSocket actor that bridges Actix and Python
//!
//! Handles the WebSocket connection lifecycle, heartbeat, and message forwarding.

use actix::{Actor, ActorContext, AsyncContext, Handler, StreamHandler, WrapFuture};
use actix_web_actors::ws;
use std::time::{Duration, Instant};
use tokio::sync::mpsc;

use super::ConnectionSlot;
use super::config::WsConfig;
use super::fragments::{FragmentJoiner, Joined};
use super::messages::{DisconnectRead, SendToClient, WsMessage};

/// How often each connection polls the process-wide drain flag.
const DRAIN_POLL_INTERVAL: Duration = Duration::from_millis(250);

/// How long a closing connection waits for the handler to end.
///
/// In this time, the handler can reply to the messages before the close. A
/// reply takes milliseconds, so 1 s is sufficient. A stuck handler holds the
/// connection for 1 s at most, and a drain waits 1 s at most for it. The wait
/// ends when the handler reads the disconnect, because it can send no more.
/// A handler that got no message has no reply to send, so it gets no wait.
const CLOSE_GRACE: Duration = Duration::from_secs(1);

/// Where the connection is in its close.
enum Phase {
    /// The actor reads frames and forwards messages.
    Open,
    /// The actor reads no more frames. It sends this close frame when the
    /// handler ends or when `CLOSE_GRACE` ends.
    Closing(Option<ws::CloseReason>),
    /// The actor sent its close frame.
    Closed,
}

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
    /// Where the connection is in its close
    phase: Phase,
    /// Whether the handler got a message, and thus can have a reply to send
    forwarded: bool,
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
            phase: Phase::Open,
            forwarded: false,
        }
    }

    /// Start heartbeat process
    fn start_heartbeat(&self, ctx: &mut ws::WebsocketContext<Self>) {
        let timeout = self.client_timeout;
        ctx.run_interval(self.heartbeat_interval, move |act, ctx| {
            // A closing connection reads no pongs, and `CLOSE_GRACE` ends it.
            if !matches!(act.phase, Phase::Open) {
                return;
            }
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
        self.close_code = Some(code);
        ctx.close(Some(close_reason(code)));
        ctx.stop();
    }

    /// Stop reading, and send the close frame `frame` after the replies to the earlier messages.
    ///
    /// The disconnect goes to Python behind the messages that the actor
    /// forwarded. The handler can reply to them until it ends. RFC 6455
    /// section 5.5.1 lets an endpoint finish a message before its close frame.
    fn begin_close(
        &mut self,
        ctx: &mut ws::WebsocketContext<Self>,
        code: u16,
        frame: Option<ws::CloseReason>,
    ) {
        self.close_code = Some(code);
        self.phase = Phase::Closing(frame);
        // Stop the frame stream. The server then discards the data that follows.
        ctx.cancel_future(ctx.handle());
        match self.to_python_tx.try_send(WsMessage::Disconnect { code }) {
            Ok(()) => {}
            // The channel is full of messages that the handler did not read.
            // The disconnect goes behind them when the handler reads one.
            Err(mpsc::error::TrySendError::Full(disconnect)) => {
                let tx = self.to_python_tx.clone();
                ctx.spawn(
                    async move {
                        let _ = tx.send(disconnect).await;
                    }
                    .into_actor(self),
                );
            }
            // The handler ended, so it sends no reply.
            Err(mpsc::error::TrySendError::Closed(_)) => {
                self.finish_close(ctx);
                return;
            }
        }
        if !self.forwarded {
            // The handler got no message, so it has no reply to send.
            self.finish_close(ctx);
            return;
        }
        ctx.run_later(CLOSE_GRACE, |act, ctx| act.finish_close(ctx));
    }

    /// Send the close frame of a closing connection and stop.
    fn finish_close(&mut self, ctx: &mut ws::WebsocketContext<Self>) {
        if let Phase::Closing(frame) = std::mem::replace(&mut self.phase, Phase::Closed) {
            ctx.close(frame);
            ctx.stop();
        }
    }

    /// Close for a frame that the actor refuses, with `code` of RFC 6455 section 7.4.1.
    fn refuse(&mut self, ctx: &mut ws::WebsocketContext<Self>, code: u16) {
        self.begin_close(ctx, code, Some(close_reason(code)));
    }

    /// Give a complete message to the Python handler.
    fn forward(&mut self, ctx: &mut ws::WebsocketContext<Self>, message: WsMessage) {
        self.forwarded = true;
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
        // A connection that closed after `begin_close` gave its disconnect to Python.
        if matches!(self.phase, Phase::Open) {
            let code = self.close_code.unwrap_or(1000);
            let _ = self.to_python_tx.try_send(WsMessage::Disconnect { code });
        }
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
            // The handler ended or closed: the closing connection sends its own close frame.
            WsMessage::Close { .. } if matches!(self.phase, Phase::Closing(_)) => {
                self.finish_close(ctx);
            }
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

/// The handler read the disconnect: a closing connection sends its close frame now.
impl Handler<DisconnectRead> for WebSocketActor {
    type Result = ();

    fn handle(&mut self, _msg: DisconnectRead, ctx: &mut Self::Context) {
        self.finish_close(ctx);
    }
}

/// Handle incoming WebSocket messages from client
impl StreamHandler<Result<ws::Message, ws::ProtocolError>> for WebSocketActor {
    fn handle(&mut self, msg: Result<ws::Message, ws::ProtocolError>, ctx: &mut Self::Context) {
        // `begin_close` stops the stream, but the stream can give more frames
        // that it read before. A closing connection ignores them.
        if !matches!(self.phase, Phase::Open) {
            return;
        }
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
                    self.refuse(ctx, 1009);
                    return;
                }
                self.forward(ctx, WsMessage::Text(text.to_string()));
            }
            Ok(ws::Message::Binary(bin)) => {
                self.hb = Instant::now();
                if bin.len() > self.max_message_size {
                    self.refuse(ctx, 1009);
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
                        self.refuse(ctx, error.close_code());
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
                // The close frame of the server echoes the close frame of the client.
                self.begin_close(ctx, code, reason);
            }
            Err(e) => {
                // A client controls how often this happens, so log at debug level only.
                log::debug!("WebSocket protocol error: {}", e);
                self.refuse(ctx, protocol_error_close_code(&e));
            }
            // actix-web-actors never gives `Nop` to the actor.
            Ok(ws::Message::Nop) => {}
        }
    }
}

/// The close frame that the server sends for `code`.
fn close_reason(code: u16) -> ws::CloseReason {
    let description = match code {
        1007 => "Invalid UTF-8",
        1009 => "Message too large",
        1011 => "Internal server error",
        _ => "Protocol error",
    };
    ws::CloseReason {
        code: ws::CloseCode::from(code),
        description: Some(description.to_string()),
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
    use actix_http::ws::{OpCode, Parser};
    use actix_web::web::{Bytes, BytesMut};
    use futures_util::{StreamExt, stream};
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

    /// A frame of a client. The reserved bits are `rsv`.
    fn client_frame(op: OpCode, payload: &[u8], rsv: u8) -> BytesMut {
        let mut frame = BytesMut::new();
        Parser::write_message(&mut frame, payload, op, true, true);
        frame[0] |= rsv << 4;
        frame
    }

    /// The opcode and payload of each frame of the server.
    fn server_frames(mut data: BytesMut) -> Vec<(OpCode, Vec<u8>)> {
        let mut frames = Vec::new();
        while let Some((_, op, payload)) = Parser::parse(&mut data, false, usize::MAX).unwrap() {
            frames.push((op, payload.map(|p| p.to_vec()).unwrap_or_default()));
        }
        assert!(data.is_empty(), "a partial frame is left");
        frames
    }

    fn close_payload(code: u16, description: &str) -> Vec<u8> {
        let mut payload = code.to_be_bytes().to_vec();
        payload.extend_from_slice(description.as_bytes());
        payload
    }

    /// Run an actor that reads `input` in one read, with `handler` as the Python handler.
    ///
    /// Gives the frames of the server and the time until the server ends the connection.
    fn run<F, Fut>(input: BytesMut, handler: F) -> (Vec<(OpCode, Vec<u8>)>, Duration)
    where
        F: FnOnce(actix::Addr<WebSocketActor>, mpsc::Receiver<WsMessage>) -> Fut + 'static,
        Fut: std::future::Future<Output = ()> + 'static,
    {
        actix_web::rt::System::new().block_on(async move {
            let config = WsConfig {
                max_connections: 1,
                channel_buffer_size: 16,
                heartbeat_interval: Duration::from_secs(60),
                client_timeout: Duration::from_secs(60),
                max_message_size: 64,
            };
            let (tx, rx) = mpsc::channel(config.channel_buffer_size);
            let actor = WebSocketActor::new(tx, ConnectionSlot::acquire(), &config);
            // The client keeps the connection open after its frames.
            let read = stream::iter([Ok(input.freeze())]).chain(stream::pending());
            let (addr, output) = ws::WebsocketContext::create_with_addr(actor, read);
            actix_web::rt::spawn(handler(addr, rx));
            let start = Instant::now();
            let chunks: Vec<Bytes> = output.map(|chunk| chunk.unwrap()).collect().await;
            let mut data = BytesMut::new();
            for chunk in chunks {
                data.extend_from_slice(&chunk);
            }
            (server_frames(data), start.elapsed())
        })
    }

    /// The Python handler of an echo route: it replies to each message and ends at the disconnect.
    async fn echo(addr: actix::Addr<WebSocketActor>, mut rx: mpsc::Receiver<WsMessage>) {
        while let Some(message) = rx.recv().await {
            let reply = match message {
                WsMessage::Text(text) => WsMessage::SendText(text),
                WsMessage::Binary(data) => WsMessage::SendBinary(data),
                _ => break,
            };
            addr.send(SendToClient(reply)).await.unwrap();
        }
        // The handler ends. `close_accepted` sends the close of the handler.
        let _ = addr
            .send(SendToClient(WsMessage::Close {
                code: 1011,
                reason: String::new(),
            }))
            .await;
    }

    #[test]
    fn the_reply_to_a_message_goes_before_the_close_of_a_protocol_error() {
        let mut input = client_frame(OpCode::Text, b"one", 0);
        input.extend_from_slice(&client_frame(OpCode::Text, b"two", 0b100));
        let (frames, elapsed) = run(input, echo);
        assert_eq!(
            frames,
            vec![
                (OpCode::Text, b"one".to_vec()),
                (OpCode::Close, close_payload(1002, "Protocol error")),
            ]
        );
        // The handler ended, so the close did not wait for `CLOSE_GRACE`.
        assert!(elapsed < CLOSE_GRACE, "{elapsed:?}");
    }

    #[test]
    fn the_reply_to_a_message_goes_before_the_echo_of_a_client_close() {
        let mut input = client_frame(OpCode::Text, b"one", 0);
        input.extend_from_slice(&client_frame(OpCode::Close, &close_payload(4000, "bye"), 0));
        // The frames after the close are ignored.
        input.extend_from_slice(&client_frame(OpCode::Text, b"two", 0));
        let (frames, _) = run(input, echo);
        assert_eq!(
            frames,
            vec![
                (OpCode::Text, b"one".to_vec()),
                (OpCode::Close, close_payload(4000, "bye")),
            ]
        );
    }

    #[test]
    fn the_handler_gets_the_messages_then_the_disconnect() {
        let mut input = client_frame(OpCode::Text, b"one", 0);
        input.extend_from_slice(&client_frame(OpCode::Binary, &[0; 65], 0));
        let received = std::rc::Rc::new(std::cell::RefCell::new(Vec::new()));
        let seen = received.clone();
        let (frames, _) = run(input, move |addr, mut rx| async move {
            while let Some(message) = rx.recv().await {
                let disconnect = matches!(message, WsMessage::Disconnect { .. });
                seen.borrow_mut().push(format!("{message:?}"));
                if disconnect {
                    break;
                }
            }
            let _ = addr
                .send(SendToClient(WsMessage::Close {
                    code: 1000,
                    reason: String::new(),
                }))
                .await;
        });
        assert_eq!(
            *received.borrow(),
            vec![r#"Text("one")"#, "Disconnect { code: 1009 }"]
        );
        assert_eq!(
            frames,
            vec![(OpCode::Close, close_payload(1009, "Message too large"))]
        );
    }

    #[test]
    fn a_full_channel_keeps_the_replies_and_the_disconnect() {
        // 16 messages fill the channel. The close has no place in it.
        let mut input = BytesMut::new();
        for _ in 0..16 {
            input.extend_from_slice(&client_frame(OpCode::Text, b"m", 0));
        }
        input.extend_from_slice(&client_frame(OpCode::Close, &close_payload(4000, "bye"), 0));
        let codes = std::rc::Rc::new(std::cell::RefCell::new(Vec::new()));
        let seen = codes.clone();
        let (frames, elapsed) = run(input, move |addr, mut rx| async move {
            while let Some(message) = rx.recv().await {
                match message {
                    WsMessage::Text(text) => {
                        addr.send(SendToClient(WsMessage::SendText(text)))
                            .await
                            .unwrap();
                    }
                    WsMessage::Disconnect { code } => {
                        seen.borrow_mut().push(code);
                        let _ = addr.send(DisconnectRead).await;
                        break;
                    }
                    _ => break,
                }
            }
        });
        let (last, replies) = frames.split_last().unwrap();
        assert_eq!(replies.len(), 16);
        assert_eq!(*last, (OpCode::Close, close_payload(4000, "bye")));
        assert_eq!(*codes.borrow(), vec![4000]);
        assert!(elapsed < CLOSE_GRACE, "{elapsed:?}");
    }

    #[test]
    fn a_handler_that_got_no_message_gets_no_grace_time() {
        let input = client_frame(OpCode::Close, &close_payload(1000, ""), 0);
        let (frames, elapsed) = run(input, |addr, _rx| async move {
            // The handler sends and never reads.
            while addr
                .send(SendToClient(WsMessage::SendText("tick".to_string())))
                .await
                .is_ok()
            {
                actix_web::rt::time::sleep(Duration::from_millis(10)).await;
            }
        });
        assert_eq!(
            frames.last(),
            Some(&(OpCode::Close, close_payload(1000, "")))
        );
        assert!(elapsed < CLOSE_GRACE / 2, "{elapsed:?}");
    }

    #[test]
    fn the_close_goes_when_the_handler_reads_the_disconnect() {
        let mut input = client_frame(OpCode::Text, b"one", 0);
        input.extend_from_slice(&client_frame(OpCode::Close, &close_payload(1000, ""), 0));
        let (frames, elapsed) = run(input, |addr, mut rx| async move {
            while let Some(message) = rx.recv().await {
                match message {
                    WsMessage::Text(text) => {
                        addr.send(SendToClient(WsMessage::SendText(text)))
                            .await
                            .unwrap();
                    }
                    _ => break,
                }
            }
            // `receive` tells the actor, then the handler works for a long time.
            let _ = addr.send(DisconnectRead).await;
            actix_web::rt::time::sleep(Duration::from_secs(5)).await;
        });
        assert_eq!(
            frames,
            vec![
                (OpCode::Text, b"one".to_vec()),
                (OpCode::Close, close_payload(1000, "")),
            ]
        );
        assert!(elapsed < CLOSE_GRACE / 2, "{elapsed:?}");
    }

    #[test]
    fn a_handler_that_does_not_end_gets_the_close_after_the_grace_time() {
        let mut input = client_frame(OpCode::Text, b"one", 0);
        input.extend_from_slice(&client_frame(OpCode::Text, b"two", 0b100));
        let (frames, elapsed) = run(input, |addr, mut rx| async move {
            // The handler sends until the connection is gone, and never reads again.
            let _message = rx.recv().await;
            while addr
                .send(SendToClient(WsMessage::SendText("tick".to_string())))
                .await
                .is_ok()
            {
                actix_web::rt::time::sleep(Duration::from_millis(10)).await;
            }
        });
        let (last, ticks) = frames.split_last().unwrap();
        assert_eq!(
            *last,
            (OpCode::Close, close_payload(1002, "Protocol error"))
        );
        assert!(!ticks.is_empty());
        assert!(
            ticks
                .iter()
                .all(|frame| *frame == (OpCode::Text, b"tick".to_vec()))
        );
        assert!(elapsed >= CLOSE_GRACE, "{elapsed:?}");
        assert!(
            elapsed < CLOSE_GRACE + Duration::from_millis(500),
            "{elapsed:?}"
        );
    }
}
