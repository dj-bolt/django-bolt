//! Drive one WebSocket on the Actix response stream.
//!
//! Actix polls this stream when the socket can take more data. Dropping the
//! response drops both channels and releases the connection slot.

use std::time::Duration;

use actix_http::ws::{CloseReason, Codec, Frame, Message, ProtocolError};
use actix_web::error::PayloadError;
use actix_web::web::{Bytes, BytesMut};
use futures_util::{Stream, StreamExt, stream};
use tokio::sync::mpsc;
use tokio::time::{Instant, Interval, interval_at, timeout_at};
use tokio_util::codec::{Decoder, Encoder};

use super::ConnectionSlot;
use super::config::WsConfig;
use super::fragments::{FragmentJoiner, Joined};
use super::frame_limit::FrameLimit;
use super::messages::WsMessage;

const DRAIN_POLL_INTERVAL: Duration = Duration::from_millis(250);
/// Give the handler time to reply to messages that preceded a close.
const CLOSE_GRACE: Duration = Duration::from_secs(1);

/// Keep one place for the disconnect even when the data queue is full.
pub(crate) fn python_channel(size: usize) -> (mpsc::Sender<WsMessage>, mpsc::Receiver<WsMessage>) {
    mpsc::channel(size + 1)
}

struct Connection<S> {
    input: FrameLimit<S>,
    buffer: BytesMut,
    codec: Codec,
    fragments: FragmentJoiner,
    to_python: mpsc::Sender<WsMessage>,
    replies: mpsc::Receiver<Message>,
    _slot: ConnectionSlot,
    heartbeat: Interval,
    last_frame: Instant,
    client_timeout: Duration,
    drain: Interval,
    forwarded: bool,
    closing: Option<(Instant, Option<CloseReason>)>,
}

/// Return the bounded sender for Python and the body of the 101 response.
pub(crate) fn connect<S>(
    input: S,
    to_python: mpsc::Sender<WsMessage>,
    slot: ConnectionSlot,
    config: &WsConfig,
) -> (
    mpsc::Sender<Message>,
    impl Stream<Item = Result<Bytes, ProtocolError>> + use<S>,
)
where
    S: Stream<Item = Result<Bytes, PayloadError>> + Unpin,
{
    let (sender, replies) = mpsc::channel(1);
    let now = Instant::now();
    let connection = Connection {
        input: FrameLimit::new(input, config.max_message_size),
        buffer: BytesMut::new(),
        codec: Codec::new().max_size(config.max_message_size),
        fragments: FragmentJoiner::new(config.max_message_size),
        to_python,
        replies,
        _slot: slot,
        heartbeat: interval_at(now + config.heartbeat_interval, config.heartbeat_interval),
        last_frame: now,
        client_timeout: config.client_timeout,
        drain: interval_at(now + DRAIN_POLL_INTERVAL, DRAIN_POLL_INTERVAL),
        forwarded: false,
        closing: None,
    };

    let output = stream::unfold(Some(connection), |state| async move {
        let mut connection = state?;
        let message = connection.next_message().await?;
        let close = matches!(message, Message::Close(_));
        let mut bytes = BytesMut::new();
        let result = connection
            .codec
            .encode(message, &mut bytes)
            .map(|()| bytes.freeze());
        let next = (!close && result.is_ok()).then_some(connection);
        Some((result, next))
    });
    (sender, output)
}

/// Decode one frame at a time. A later error in the same read must not hide an earlier message.
async fn read_frame<S>(
    input: &mut FrameLimit<S>,
    buffer: &mut BytesMut,
    codec: &mut Codec,
) -> Option<Result<Frame, ProtocolError>>
where
    S: Stream<Item = Result<Bytes, PayloadError>> + Unpin,
{
    loop {
        match codec.decode(buffer) {
            Ok(None) => {}
            frame => return frame.transpose(),
        }
        match input.next().await? {
            Ok(chunk) if buffer.is_empty() => *buffer = BytesMut::from(chunk),
            Ok(chunk) => buffer.extend_from_slice(&chunk),
            Err(error) => return Some(Err(ProtocolError::Io(std::io::Error::other(error)))),
        }
    }
}

impl<S> Connection<S>
where
    S: Stream<Item = Result<Bytes, PayloadError>> + Unpin,
{
    async fn next_message(&mut self) -> Option<Message> {
        loop {
            if let Some((deadline, reason)) = self.closing.take() {
                // Python sends Close when it reads the disconnect or returns.
                // The peer's close takes precedence over the handler's close.
                if Instant::now() < deadline
                    && let Ok(Some(reply)) = timeout_at(deadline, self.replies.recv()).await
                    && !matches!(reply, Message::Close(_))
                {
                    self.closing = Some((deadline, reason));
                    return Some(reply);
                }
                return Some(Message::Close(reason));
            }
            tokio::select! {
                _ = self.drain.tick() => {
                    if super::is_draining() {
                        return Some(self.finish(1012, "server restarting"));
                    }
                }
                _ = self.heartbeat.tick() => {
                    if self.last_frame.elapsed() > self.client_timeout {
                        return Some(self.finish(1001, ""));
                    }
                    return Some(Message::Ping(Bytes::new()));
                }
                reply = self.replies.recv() => {
                    if let Some(Message::Close(reason)) = &reply {
                        self.disconnect(reason);
                    }
                    return reply;
                }
                frame = read_frame(&mut self.input, &mut self.buffer, &mut self.codec) => {
                    self.last_frame = Instant::now();
                    if let Some(reply) = self.handle_frame(frame?) {
                        return Some(reply);
                    }
                }
            }
        }
    }

    fn handle_frame(&mut self, frame: Result<Frame, ProtocolError>) -> Option<Message> {
        let message = match frame {
            Ok(Frame::Ping(data)) => return Some(Message::Pong(data)),
            Ok(Frame::Pong(_)) => return None,
            Ok(Frame::Close(reason)) => return self.begin_close(reason),
            Ok(Frame::Text(bytes)) => match String::from_utf8(bytes.into()) {
                Ok(text) => WsMessage::Text(text),
                Err(_) => return self.refuse(1007),
            },
            Ok(Frame::Binary(data)) => WsMessage::Binary(data.into()),
            Ok(Frame::Continuation(item)) => match self.fragments.push(item) {
                Ok(None) => return None,
                Ok(Some(Joined::Text(text))) => WsMessage::Text(text),
                Ok(Some(Joined::Binary(data))) => WsMessage::Binary(data),
                Err(error) => return self.refuse(error.close_code()),
            },
            Err(error) => {
                log::debug!("WebSocket protocol error: {error}");
                return self.refuse(protocol_error_close_code(&error));
            }
        };
        if self.to_python.capacity() <= 1 || self.to_python.try_send(message).is_err() {
            return Some(self.finish(1011, "Internal server error"));
        }
        self.forwarded = true;
        None
    }

    fn disconnect(&self, reason: &Option<CloseReason>) {
        let code = reason.as_ref().map_or(1000, |r| r.code.into());
        // Only this stream writes to the channel. An absent receiver means the handler ended.
        let _ = self.to_python.try_send(WsMessage::Disconnect { code });
    }

    fn finish(&self, code: u16, description: &str) -> Message {
        let reason = Some(CloseReason {
            code: code.into(),
            description: (!description.is_empty()).then(|| description.to_owned()),
        });
        self.disconnect(&reason);
        Message::Close(reason)
    }

    fn refuse(&mut self, code: u16) -> Option<Message> {
        let description = match code {
            1007 => "Invalid UTF-8",
            1009 => "Message too large",
            _ => "Protocol error",
        };
        self.begin_close(Some(CloseReason {
            code: code.into(),
            description: Some(description.to_owned()),
        }))
    }

    fn begin_close(&mut self, reason: Option<CloseReason>) -> Option<Message> {
        self.disconnect(&reason);
        if self.forwarded {
            self.closing = Some((Instant::now() + CLOSE_GRACE, reason));
            None
        } else {
            Some(Message::Close(reason))
        }
    }
}

fn protocol_error_close_code(error: &ProtocolError) -> u16 {
    match error {
        ProtocolError::Overflow => 1009,
        _ => 1002,
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    use actix_http::ws::{self, OpCode, Parser};
    use actix_web::web::{Bytes, BytesMut};
    use futures_util::{StreamExt, stream};
    use std::io;

    #[test]
    fn invalid_text_closes_with_1007() {
        for bytes in [&b"\xff"[..], &b"a\xe2\x82"[..]] {
            let (frames, _) = run(client_frame(OpCode::Text, bytes, 0), echo);
            assert_eq!(
                frames,
                vec![(OpCode::Close, close_payload(1007, "Invalid UTF-8"))]
            );
        }
    }

    #[test]
    fn protocol_errors_map_to_close_codes() {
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

    /// Run a connection that reads `input` in one read, with `handler` as the Python handler.
    ///
    /// Gives the frames of the server and the time until the server ends the connection.
    fn run<F, Fut>(input: BytesMut, handler: F) -> (Vec<(OpCode, Vec<u8>)>, Duration)
    where
        F: FnOnce(mpsc::Sender<Message>, mpsc::Receiver<WsMessage>) -> Fut + 'static,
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
            let (tx, rx) = python_channel(config.channel_buffer_size);
            // The client keeps the connection open after its frames.
            let read = stream::iter([Ok(input.freeze())]).chain(stream::pending());
            let (sender, output) = connect(read, tx, ConnectionSlot::acquire(), &config);
            actix_web::rt::spawn(handler(sender, rx));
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
    async fn echo(sender: mpsc::Sender<Message>, mut rx: mpsc::Receiver<WsMessage>) {
        while let Some(message) = rx.recv().await {
            let reply = match message {
                WsMessage::Text(text) => Message::Text(text.into()),
                WsMessage::Binary(data) => Message::Binary(data.into()),
                _ => break,
            };
            sender.send(reply).await.unwrap();
        }
        // The handler ends. `close_accepted` sends the close of the handler.
        let _ = sender
            .send(Message::Close(Some(ws::CloseCode::from(1011).into())))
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
        let (frames, _) = run(input, move |sender, mut rx| async move {
            while let Some(message) = rx.recv().await {
                let disconnect = matches!(message, WsMessage::Disconnect { .. });
                seen.borrow_mut().push(format!("{message:?}"));
                if disconnect {
                    break;
                }
            }
            let _ = sender
                .send(Message::Close(Some(ws::CloseCode::from(1000).into())))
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
        let (frames, elapsed) = run(input, move |sender, mut rx| async move {
            while let Some(message) = rx.recv().await {
                match message {
                    WsMessage::Text(text) => {
                        sender.send(Message::Text(text.into())).await.unwrap();
                    }
                    WsMessage::Disconnect { code } => {
                        seen.borrow_mut().push(code);
                        let _ = sender.send(Message::Close(None)).await;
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
        let (frames, elapsed) = run(input, |sender, _rx| async move {
            // The handler sends and never reads.
            while sender.send(Message::Text("tick".into())).await.is_ok() {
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
        let (frames, elapsed) = run(input, |sender, mut rx| async move {
            while let Some(message) = rx.recv().await {
                match message {
                    WsMessage::Text(text) => {
                        sender.send(Message::Text(text.into())).await.unwrap();
                    }
                    _ => break,
                }
            }
            // `receive` notifies the stream, then the handler works for a long time.
            let _ = sender.send(Message::Close(None)).await;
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
        let (frames, elapsed) = run(input, |sender, mut rx| async move {
            // The handler sends until the connection is gone, and never reads again.
            let _message = rx.recv().await;
            while sender.send(Message::Text("tick".into())).await.is_ok() {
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
