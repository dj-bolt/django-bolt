//! Drive one WebSocket on the Actix response stream.
//!
//! Actix polls this stream when the socket can take more data. Dropping the
//! response drops both channels and releases the connection slot.

use std::sync::Arc;
use std::time::Duration;

use actix_http::ws::{CloseReason, Codec, Frame, Item, Message, ProtocolError};
use actix_web::error::PayloadError;
use actix_web::web::{Bytes, BytesMut};
use futures_util::{Stream, StreamExt, stream};
use tokio::sync::mpsc;
use tokio::time::{Instant, Interval, interval_at, timeout_at};
use tokio_util::codec::{Decoder, Encoder};

use super::ConnectionSlot;
use super::config::WsConfig;
use super::fragments::{FragmentJoiner, JoinError, Joined};
use super::frame_limit::FrameLimit;
use super::messages::WsMessage;
use super::replies::{self, Replies, ReplySender};

/// Check replies and timers after at most this many frames, including the first frame.
const MAX_BATCH: usize = 16;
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
    replies: Replies,
    remaining: usize,
    pending_frame: Option<Result<Frame, ProtocolError>>,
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
    Arc<ReplySender>,
    impl Stream<Item = Result<Bytes, ProtocolError>> + use<S>,
)
where
    S: Stream<Item = Result<Bytes, PayloadError>> + Unpin,
{
    let (sender, replies) = replies::channel();
    let connection = Connection::new(input, to_python, replies, slot, config);

    // Move only the pointer between the stream and its future for each reply.
    let output = stream::unfold(Some(Box::new(connection)), |state| async move {
        let mut connection = state?;
        let message = connection.next_message().await?;
        let close = matches!(message, Message::Close(_));
        let result = connection.encode(message);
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
            Err(error) => {
                log::debug!("WebSocket transport error: {error}");
                return None;
            }
        }
    }
}

impl<S> Connection<S>
where
    S: Stream<Item = Result<Bytes, PayloadError>> + Unpin,
{
    fn new(
        input: S,
        to_python: mpsc::Sender<WsMessage>,
        replies: Replies,
        slot: ConnectionSlot,
        config: &WsConfig,
    ) -> Self {
        let now = Instant::now();
        Self {
            input: FrameLimit::new(input, config.max_message_size),
            buffer: BytesMut::new(),
            codec: Codec::new().max_size(config.max_message_size),
            fragments: FragmentJoiner::new(config.max_message_size),
            to_python,
            replies,
            remaining: 0,
            pending_frame: None,
            _slot: slot,
            heartbeat: interval_at(now + config.heartbeat_interval, config.heartbeat_interval),
            last_frame: now,
            client_timeout: config.client_timeout,
            drain: interval_at(now + DRAIN_POLL_INTERVAL, DRAIN_POLL_INTERVAL),
            forwarded: false,
            closing: None,
        }
    }

    /// Decode one buffered frame. Count it once, even if the main loop must handle it.
    /// The caller returns an unmatched frame so we can keep it in order.
    fn take_buffered<T>(&mut self, take: impl FnOnce(Frame) -> Result<T, Frame>) -> Option<T> {
        if self.remaining == 0 {
            return None;
        }
        let next = self.codec.decode(&mut self.buffer).transpose()?;
        self.remaining -= 1;
        self.pending_frame = Some(match next.map(take) {
            Ok(Ok(value)) => return Some(value),
            Ok(Err(other)) => Ok(other),
            Err(error) => Err(error),
        });
        None
    }

    fn join_buffered(&mut self, first: Item) -> Result<Option<Joined>, JoinError> {
        let mut joined = self.fragments.push(first)?;
        while joined.is_none() {
            let Some(item) = self.take_buffered(|frame| match frame {
                Frame::Continuation(item) => Ok(item),
                other => Err(other),
            }) else {
                break;
            };
            joined = self.fragments.push(item)?;
        }
        Ok(joined)
    }

    fn encode(&mut self, message: Message) -> Result<Bytes, ProtocolError> {
        let mut bytes = BytesMut::new();
        let Message::Pong(first) = message else {
            self.codec.encode(message, &mut bytes)?;
            return Ok(bytes.freeze());
        };

        // A pong has a two-byte header and at most 125 bytes of payload.
        bytes.reserve(2 + first.len() + self.buffer.len().min(self.remaining * 127));
        self.codec.encode(Message::Pong(first), &mut bytes)?;
        while let Some(data) = self.take_buffered(|frame| match frame {
            Frame::Ping(data) => Ok(data),
            other => Err(other),
        }) {
            self.codec.encode(Message::Pong(data), &mut bytes)?;
        }
        Ok(bytes.freeze())
    }

    async fn next_message(&mut self) -> Option<Message> {
        loop {
            if let Some((deadline, reason)) = self.closing.take() {
                if Instant::now() < deadline
                    && let Ok(Some(reply)) = timeout_at(deadline, self.replies.recv()).await
                    && !matches!(reply, Message::Close(_))
                {
                    self.closing = Some((deadline, reason));
                    return Some(reply);
                }
                return Some(Message::Close(reason));
            }
            // A batch already decoded this frame before the handler could reply.
            if let Some(frame) = self.pending_frame.take() {
                if let Some(reply) = self.handle_frame(frame) {
                    return Some(reply);
                }
                continue;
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
                    self.remaining = MAX_BATCH - 1;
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
            Ok(Frame::Continuation(item)) => match self.join_buffered(item) {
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
    use futures_util::{FutureExt, StreamExt, stream};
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

    fn test_config() -> WsConfig {
        WsConfig {
            max_connections: 1,
            channel_buffer_size: 16,
            heartbeat_interval: Duration::from_secs(60),
            client_timeout: Duration::from_secs(60),
            max_message_size: 64,
        }
    }

    fn buffered_connection() -> Connection<stream::Pending<Result<Bytes, PayloadError>>> {
        let (tx, _rx) = python_channel(1);
        let (_sender, replies) = replies::channel();
        Connection::new(
            stream::pending(),
            tx,
            replies,
            ConnectionSlot::try_acquire(usize::MAX).unwrap(),
            &test_config(),
        )
    }

    #[test]
    fn a_partial_frame_does_not_consume_a_batch_position() {
        actix_web::rt::System::new().block_on(async {
            let mut conn = buffered_connection();
            conn.remaining = 1;
            conn.buffer
                .extend_from_slice(&client_frame(OpCode::Ping, b"x", 0)[..2]);
            conn.encode(Message::Pong(Bytes::new())).unwrap();
            assert_eq!(conn.remaining, 1);
            assert!(conn.pending_frame.is_none());
        });
    }

    fn start_fragment_batch<S>(conn: &mut Connection<S>) -> Item {
        conn.remaining = MAX_BATCH - 1;
        let Some(Frame::Continuation(item)) = conn.codec.decode(&mut conn.buffer).unwrap() else {
            panic!("expected a fragment");
        };
        item
    }

    #[test]
    fn buffered_fragments_stop_at_the_budget_and_the_message_boundary() {
        actix_web::rt::System::new().block_on(async {
            let mut conn = buffered_connection();
            Parser::write_message(&mut conn.buffer, b"x", OpCode::Text, false, true);
            for _ in 0..16 {
                Parser::write_message(&mut conn.buffer, b"a", OpCode::Continue, false, true);
            }
            Parser::write_message(&mut conn.buffer, b"b", OpCode::Continue, true, true);
            let next = client_frame(OpCode::Text, b"next", 0);
            conn.buffer.extend_from_slice(&next);
            let first = start_fragment_batch(&mut conn);
            assert_eq!(conn.join_buffered(first), Ok(None));
            assert_eq!(conn.remaining, 0);
            let item = start_fragment_batch(&mut conn);
            assert_eq!(
                conn.join_buffered(item),
                Ok(Some(Joined::Text(format!("x{}b", "a".repeat(16)))))
            );
            assert_eq!(conn.remaining, MAX_BATCH - 2);
            assert_eq!(conn.buffer, next);
        });
    }

    #[test]
    fn a_fragment_error_stops_the_batch_before_another_read() {
        actix_web::rt::System::new().block_on(async {
            let mut conn = buffered_connection();
            Parser::write_message(&mut conn.buffer, [0; 64], OpCode::Binary, false, true);
            Parser::write_message(&mut conn.buffer, b"b", OpCode::Continue, false, true);
            let last = client_frame(OpCode::Continue, b"c", 0);
            conn.buffer.extend_from_slice(&last);
            let first = start_fragment_batch(&mut conn);
            assert_eq!(conn.join_buffered(first), Err(JoinError::TooLarge));
            assert_eq!(conn.buffer, last);
        });
    }

    #[test]
    fn buffered_pings_share_a_chunk_and_flush_before_a_partial_frame() {
        actix_web::rt::System::new().block_on(async {
            let mut input = client_frame(OpCode::Ping, b"one", 0);
            input.extend_from_slice(&client_frame(OpCode::Ping, b"two", 0));
            input.extend_from_slice(&client_frame(OpCode::Ping, b"three", 0)[..7]);
            let (tx, _rx) = python_channel(1);
            let (_sender, output) = connect(
                stream::iter([Ok(input.freeze())]).chain(stream::pending()),
                tx,
                ConnectionSlot::try_acquire(usize::MAX).unwrap(),
                &test_config(),
            );
            let mut output = std::pin::pin!(output);
            let chunk = output.next().now_or_never().unwrap().unwrap().unwrap();
            assert_eq!(
                server_frames(chunk.into()),
                vec![
                    (OpCode::Pong, b"one".to_vec()),
                    (OpCode::Pong, b"two".to_vec())
                ]
            );
            assert!(output.next().now_or_never().is_none());
        });
    }

    #[test]
    fn a_decoded_close_wins_over_a_later_handler_close() {
        actix_web::rt::System::new().block_on(async {
            for _ in 0..32 {
                let mut input = client_frame(OpCode::Ping, b"one", 0);
                let close = close_payload(4000, "bye");
                input.extend_from_slice(&client_frame(OpCode::Close, &close, 0));
                let (tx, _rx) = python_channel(1);
                let (sender, output) = connect(
                    stream::iter([Ok(input.freeze())]),
                    tx,
                    ConnectionSlot::try_acquire(usize::MAX).unwrap(),
                    &test_config(),
                );
                let mut output = std::pin::pin!(output);
                let pong = output.next().await.unwrap().unwrap();
                assert_eq!(
                    server_frames(pong.into()),
                    [(OpCode::Pong, b"one".to_vec())]
                );
                let mut send = std::pin::pin!(sender.send(Message::Close(None)));
                assert!(futures_util::poll!(&mut send).is_pending());
                let end = output.next().await.unwrap().unwrap();
                assert_eq!(server_frames(end.into()), [(OpCode::Close, close)]);
            }
        });
    }

    #[test]
    fn a_ping_batch_leaves_room_for_other_work() {
        actix_web::rt::System::new().block_on(async {
            let mut input = BytesMut::new();
            for i in 0..40 {
                input.extend_from_slice(&client_frame(OpCode::Ping, &[i], 0));
            }
            input.extend_from_slice(&client_frame(OpCode::Ping, b"bad", 0b100));
            let (tx, _rx) = python_channel(1);
            let (_sender, output) = connect(
                stream::iter([Ok(input.freeze())]),
                tx,
                ConnectionSlot::try_acquire(usize::MAX).unwrap(),
                &test_config(),
            );
            let mut output = std::pin::pin!(output);
            let mut frames = Vec::new();
            let mut chunks = Vec::new();
            while let Some(chunk) = output.next().await {
                let batch = server_frames(chunk.unwrap().into());
                chunks.push(batch.len());
                frames.extend(batch);
            }
            assert_eq!(chunks, [16, 16, 8, 1]);
            let mut expected: Vec<_> = (0..40).map(|i| (OpCode::Pong, vec![i])).collect();
            expected.push((OpCode::Close, close_payload(1002, "Protocol error")));
            assert_eq!(frames, expected);
        });
    }

    #[test]
    fn mixed_fragments_and_pings_share_one_batch_limit() {
        actix_web::rt::System::new().block_on(async {
            let mut input = BytesMut::new();
            for i in 0..7 {
                let opcode = if i == 0 {
                    OpCode::Text
                } else {
                    OpCode::Continue
                };
                Parser::write_message(&mut input, b"a", opcode, false, true);
                input.extend_from_slice(&client_frame(OpCode::Ping, &[i], 0));
            }
            for i in 7..20 {
                input.extend_from_slice(&client_frame(OpCode::Ping, &[i], 0));
            }
            input.extend_from_slice(&client_frame(OpCode::Continue, b"b", 0));
            let (tx, mut rx) = python_channel(1);
            let (_sender, output) = connect(
                stream::iter([Ok(input.freeze())]).chain(stream::pending()),
                tx,
                ConnectionSlot::try_acquire(usize::MAX).unwrap(),
                &test_config(),
            );
            let mut output = std::pin::pin!(output);
            let mut pongs = Vec::new();
            for count in [1, 1, 1, 1, 1, 1, 3, 11] {
                let chunk = output.next().await.unwrap().unwrap();
                let frames = server_frames(chunk.into());
                assert_eq!(frames.len(), count);
                pongs.extend(frames);
            }
            let expected: Vec<_> = (0..20).map(|i| (OpCode::Pong, vec![i])).collect();
            assert_eq!(pongs, expected);
            assert!(output.next().now_or_never().is_none());
            assert!(matches!(rx.try_recv(), Ok(WsMessage::Text(t)) if t == "aaaaaaab"));
        });
    }

    #[test]
    fn overlapping_sends_keep_order_and_fail_if_the_stream_ends() {
        actix_web::rt::System::new().block_on(async {
            let (tx, _rx) = python_channel(1);
            let (sender, output) = connect(
                stream::pending(),
                tx,
                ConnectionSlot::try_acquire(usize::MAX).unwrap(),
                &test_config(),
            );
            let mut output = Box::pin(output);
            let mut first = Box::pin(sender.send(Message::Text("one".into())));
            let mut second = Box::pin(sender.send(Message::Text("two".into())));
            assert!(futures_util::poll!(&mut first).is_pending());
            assert!(futures_util::poll!(&mut second).is_pending());
            let first_chunk = output.next().await.unwrap().unwrap();
            first.await.unwrap();
            assert_eq!(
                server_frames(first_chunk.into()),
                [(OpCode::Text, b"one".to_vec())]
            );
            assert!(futures_util::poll!(&mut second).is_pending());
            let mut third = Box::pin(sender.send(Message::Text("three".into())));
            assert!(futures_util::poll!(&mut third).is_pending());
            drop(output);
            assert!(second.await.is_err());
            assert!(third.await.is_err());
        });
    }

    #[test]
    fn a_reply_waits_until_the_stream_takes_it() {
        actix_web::rt::System::new().block_on(async {
            for message in [
                Message::Text("push".into()),
                Message::Close(Some(ws::CloseCode::Normal.into())),
            ] {
                let (tx, _rx) = python_channel(1);
                let (sender, output) = connect(
                    stream::pending(),
                    tx,
                    ConnectionSlot::try_acquire(usize::MAX).unwrap(),
                    &test_config(),
                );
                let mut send = std::pin::pin!(sender.send(message));
                assert!(futures_util::poll!(&mut send).is_pending());
                drop(output);
                assert!(send.await.is_err());
            }
        });
    }

    #[test]
    fn reading_a_disconnect_does_not_wait_for_or_overtake_a_queued_reply() {
        actix_web::rt::System::new().block_on(async {
            let (tx, mut rx) = python_channel(1);
            let mut input = client_frame(OpCode::Text, b"one", 0);
            input.extend_from_slice(&client_frame(OpCode::Close, &close_payload(4000, "bye"), 0));
            let read = stream::iter([Ok(input.freeze())]);
            let (sender, output) = connect(
                read,
                tx,
                ConnectionSlot::try_acquire(usize::MAX).unwrap(),
                &test_config(),
            );
            let mut output = std::pin::pin!(output);
            assert!(futures_util::poll!(output.next()).is_pending());
            assert!(matches!(rx.recv().await, Some(WsMessage::Text(_))));
            let mut send = std::pin::pin!(sender.send(Message::Text("one".into())));
            assert!(futures_util::poll!(&mut send).is_pending());
            assert!(matches!(
                rx.recv().await,
                Some(WsMessage::Disconnect { code: 4000 })
            ));
            sender.disconnect_read();
            let reply = output.next().await.unwrap().unwrap();
            send.await.unwrap();
            assert_eq!(
                server_frames(reply.into()),
                vec![(OpCode::Text, b"one".to_vec())]
            );
            let close = output.next().now_or_never().unwrap().unwrap().unwrap();
            assert_eq!(
                server_frames(close.into()),
                vec![(OpCode::Close, close_payload(4000, "bye"))]
            );
        });
    }

    /// Run a connection that reads `input` in one read, with `handler` as the Python handler.
    ///
    /// Gives the frames of the server and the time until the server ends the connection.
    fn run<F, Fut>(input: BytesMut, handler: F) -> (Vec<(OpCode, Vec<u8>)>, Duration)
    where
        F: FnOnce(Arc<ReplySender>, mpsc::Receiver<WsMessage>) -> Fut + 'static,
        Fut: std::future::Future<Output = ()> + 'static,
    {
        actix_web::rt::System::new().block_on(async move {
            let config = test_config();
            let (tx, rx) = python_channel(config.channel_buffer_size);
            // The client keeps the connection open after its frames.
            let read = stream::iter([Ok(input.freeze())]).chain(stream::pending());
            let (sender, output) = connect(
                read,
                tx,
                ConnectionSlot::try_acquire(usize::MAX).unwrap(),
                &config,
            );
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
    async fn echo(sender: Arc<ReplySender>, mut rx: mpsc::Receiver<WsMessage>) {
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
                        sender.disconnect_read();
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
            sender.disconnect_read();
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
