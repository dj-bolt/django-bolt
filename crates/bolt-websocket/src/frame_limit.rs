//! Refuse a frame over the size limit when its header arrives.
//!
//! actix-http checks the size of a frame after it has the whole payload, and
//! actix-web-actors buffers each byte until then. A client can thus make the
//! server hold a frame of any size. `FrameLimit` reads the frame headers of
//! the byte stream before the codec does. For a frame over the limit, it gives
//! the codec a length that the codec refuses at once, and it reads no more.

use std::pin::Pin;
use std::task::{Context, Poll};

use actix_web::error::PayloadError;
use actix_web::web::{Bytes, BytesMut};
use futures_util::Stream;

/// The length field that replaces the length of a frame over the limit.
///
/// Its first bit is set, which RFC 6455 section 5.2 forbids. The codec gives
/// `ProtocolError::Overflow` for it when it reads the header.
const REFUSED_LENGTH: [u8; 8] = [0xff; 8];

/// The length of the mask of a client frame.
const MASK_LEN: u64 = 4;

/// Where the stream is in a frame.
enum Position {
    /// At the first byte of a header.
    First,
    /// At the second byte of a header.
    Second,
    /// In a length field of 2 bytes. `got` bytes gave `length`.
    Short { got: u8, length: u64, mask: u64 },
    /// In a length field of 8 bytes. `got` bytes gave `length`.
    ///
    /// The stream keeps these bytes until it has all 8, so that it can
    /// replace them.
    Long { got: u8, length: u64, mask: u64 },
    /// In the mask and the payload, with `left` bytes to go.
    Payload { left: u64 },
    /// After a frame over the limit. The stream ended.
    Refused,
}

/// The bytes of a WebSocket connection, cut at the first frame over `max_size`.
pub(crate) struct FrameLimit<S> {
    stream: S,
    max_size: u64,
    position: Position,
}

impl<S> FrameLimit<S> {
    /// Refuse a frame with a payload of more than `max_size` bytes.
    pub(crate) fn new(stream: S, max_size: usize) -> Self {
        FrameLimit {
            stream,
            max_size: max_size as u64,
            position: Position::First,
        }
    }

    /// Give the bytes of `chunk` that the codec can have now.
    ///
    /// The result is `chunk` itself, with no copy, unless a length field of 8
    /// bytes starts or ends in `chunk` and another chunk has the rest of it.
    fn pass(&mut self, chunk: Bytes) -> Bytes {
        // A length field that earlier chunks started: its value and its number of bytes.
        let (kept_length, kept) = match self.position {
            Position::Long { got, length, .. } => (length, usize::from(got)),
            _ => (0, 0),
        };
        // The number of kept bytes that go before `chunk`: all of them when
        // their field ends in `chunk` and its frame is in the limit.
        let mut before = 0;
        // The start of the last length field of 8 bytes in `chunk`.
        let mut field_start = 0;
        let mut index = 0;
        while index < chunk.len() {
            let byte = chunk[index];
            match &mut self.position {
                Position::First => {
                    self.position = Position::Second;
                    index += 1;
                }
                Position::Second => {
                    index += 1;
                    let mask = if byte & 0x80 == 0 { 0 } else { MASK_LEN };
                    self.position = match byte & 0x7f {
                        126 => Position::Short {
                            got: 0,
                            length: 0,
                            mask,
                        },
                        127 => {
                            field_start = index;
                            Position::Long {
                                got: 0,
                                length: 0,
                                mask,
                            }
                        }
                        // A frame of at most 125 bytes is not a risk. The codec checks it.
                        length => payload(u64::from(length) + mask),
                    };
                }
                Position::Short { got, length, mask } => {
                    index += 1;
                    *length = *length << 8 | u64::from(byte);
                    *got += 1;
                    if *got == 2 {
                        // A frame of at most 65535 bytes is not a risk. The codec checks it.
                        self.position = payload(*length + *mask);
                    }
                }
                Position::Long { got, length, mask } => {
                    index += 1;
                    *length = *length << 8 | u64::from(byte);
                    *got += 1;
                    if *got == 8 {
                        if *length > self.max_size {
                            self.position = Position::Refused;
                            break;
                        }
                        if field_start == 0 {
                            before = kept;
                        }
                        self.position = payload(length.saturating_add(*mask));
                    }
                }
                Position::Payload { left } => {
                    let rest = (chunk.len() - index) as u64;
                    if *left > rest {
                        *left -= rest;
                        index = chunk.len();
                    } else {
                        // `left` is at most `rest`, so it is not too large for `usize`.
                        index += *left as usize;
                        self.position = Position::First;
                    }
                }
                Position::Refused => break,
            }
        }
        let (end, after): (usize, &[u8]) = match self.position {
            // The field is not complete: keep its bytes.
            Position::Long { .. } => (field_start, &[]),
            Position::Refused => (field_start, &REFUSED_LENGTH),
            _ => (chunk.len(), &[]),
        };
        if before == 0 && after.is_empty() {
            return chunk.slice(..end);
        }
        let mut out = BytesMut::with_capacity(before + end + after.len());
        out.extend_from_slice(&kept_length.to_be_bytes()[8 - before..]);
        out.extend_from_slice(&chunk[..end]);
        out.extend_from_slice(after);
        out.freeze()
    }
}

/// The position after a header, before `left` bytes of mask and payload.
fn payload(left: u64) -> Position {
    if left == 0 {
        Position::First
    } else {
        Position::Payload { left }
    }
}

impl<S> Stream for FrameLimit<S>
where
    S: Stream<Item = Result<Bytes, PayloadError>> + Unpin,
{
    type Item = Result<Bytes, PayloadError>;

    fn poll_next(self: Pin<&mut Self>, cx: &mut Context<'_>) -> Poll<Option<Self::Item>> {
        let this = self.get_mut();
        loop {
            if matches!(this.position, Position::Refused) {
                return Poll::Ready(None);
            }
            match Pin::new(&mut this.stream).poll_next(cx) {
                Poll::Ready(Some(Ok(chunk))) => {
                    let out = this.pass(chunk);
                    // An empty result means that the stream keeps all of the chunk.
                    if !out.is_empty() {
                        return Poll::Ready(Some(Ok(out)));
                    }
                }
                other => return other,
            }
        }
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    use actix_http::ws::{OpCode, Parser};
    use actix_web::rt::System;
    use futures_util::{StreamExt, stream};
    use proptest::prelude::*;
    use std::cell::Cell;
    use std::rc::Rc;

    const LIMIT: usize = 70_000;

    /// A masked frame of a client with a payload of `length` bytes.
    fn frame(opcode: OpCode, length: usize, fin: bool) -> Vec<u8> {
        let mut out = BytesMut::new();
        Parser::write_message(&mut out, vec![b'a'; length], opcode, fin, true);
        out.to_vec()
    }

    /// The header of a masked binary frame that declares `length` bytes, in the 8-byte form.
    fn long_header(length: u64) -> Vec<u8> {
        let mut out = vec![0x82, 0x80 | 127];
        out.extend_from_slice(&length.to_be_bytes());
        out.extend_from_slice(b"mask");
        out
    }

    /// Cut `data` at `cuts` and run the chunks through a `FrameLimit`.
    ///
    /// Gives the output and the number of chunks that the stream read.
    fn run(data: &[u8], cuts: &[usize], max_size: usize) -> (Vec<u8>, usize) {
        let mut chunks = Vec::new();
        let mut start = 0;
        let mut cuts: Vec<usize> = cuts.iter().map(|cut| cut % (data.len() + 1)).collect();
        cuts.sort_unstable();
        for cut in cuts.into_iter().chain([data.len()]) {
            if cut > start {
                chunks.push(Bytes::copy_from_slice(&data[start..cut]));
                start = cut;
            }
        }
        let read = Rc::new(Cell::new(0));
        let counter = read.clone();
        let source = stream::iter(chunks).map(move |chunk| {
            counter.set(counter.get() + 1);
            Ok::<_, PayloadError>(chunk)
        });
        let out = System::new().block_on(async move {
            let mut out = Vec::new();
            let mut limited = FrameLimit::new(source, max_size);
            while let Some(chunk) = limited.next().await {
                out.extend_from_slice(&chunk.unwrap());
            }
            out
        });
        (out, read.get())
    }

    /// What the parser of the server makes of `data`: the number of frames, then the error.
    fn decode(data: &[u8], max_size: usize) -> (usize, Option<String>) {
        let mut buf = BytesMut::from(data);
        let mut frames = 0;
        loop {
            match Parser::parse(&mut buf, true, max_size) {
                Ok(Some(_)) => frames += 1,
                Ok(None) => return (frames, None),
                Err(error) => return (frames, Some(format!("{error:?}"))),
            }
        }
    }

    #[test]
    fn frames_in_the_limit_pass_unchanged() {
        let mut data = frame(OpCode::Text, 5, true);
        data.extend(frame(OpCode::Binary, 300, false));
        data.extend(frame(OpCode::Continue, LIMIT, true));
        data.extend(frame(OpCode::Ping, 0, true));
        for cuts in [vec![], vec![1], vec![2, 3, 9, 12, 320, 321, 322, 330]] {
            assert_eq!(run(&data, &cuts, LIMIT).0, data, "{cuts:?}");
        }
    }

    #[test]
    fn a_chunk_with_whole_frames_passes_with_no_copy() {
        let data = Bytes::from(frame(OpCode::Binary, LIMIT, true));
        let mut limited = FrameLimit::new(stream::empty::<Result<Bytes, PayloadError>>(), LIMIT);
        let out = limited.pass(data.clone());
        assert_eq!(out.as_ptr(), data.as_ptr());
        assert_eq!(out.len(), data.len());
    }

    #[test]
    fn a_frame_over_the_limit_ends_the_stream_at_its_header() {
        let first = frame(OpCode::Text, 5, true);
        let mut data = first.clone();
        data.extend(long_header(LIMIT as u64 + 1));
        data.extend(vec![0; 4096]);
        let mut expected = first.clone();
        expected.extend([0x82, 0xff]);
        expected.extend(REFUSED_LENGTH);
        // Each cut inside the header gives the same result.
        for cut in 0..first.len() + 14 {
            let (out, _) = run(&data, &[cut], LIMIT);
            assert_eq!(out, expected, "cut at {cut}");
        }
        // The codec gives the frame before, then the error of a frame over the limit.
        let (frames, error) = decode(&expected, LIMIT);
        assert_eq!(frames, 1);
        assert_eq!(error.as_deref(), Some("Overflow"));
    }

    #[test]
    fn the_stream_reads_no_payload_of_a_frame_over_the_limit() {
        let mut data = long_header(1 << 40);
        let header = data.len();
        data.extend(vec![0; 1000]);
        let cuts: Vec<usize> = (header..header + 1000).step_by(10).collect();
        let (out, read) = run(&data, &cuts, LIMIT);
        assert_eq!(out.len(), 10);
        // The stream read the chunk with the header, and no chunk after it.
        assert_eq!(read, 1);
    }

    #[test]
    fn a_frame_of_the_limit_passes() {
        let mut data = long_header(LIMIT as u64);
        data.extend(vec![0; LIMIT]);
        for cuts in [vec![], vec![1, 2, 3, 4, 5, 6, 7, 8, 9, 10, 11]] {
            assert_eq!(run(&data, &cuts, LIMIT).0, data);
        }
    }

    #[test]
    fn a_length_over_each_limit_goes_to_the_codec_which_refuses_it() {
        let data = long_header(u64::MAX);
        let (out, _) = run(&data, &[], usize::MAX);
        assert_eq!(out, data);
        assert_eq!(decode(&out, usize::MAX), (0, Some("Overflow".to_string())));
    }

    proptest! {
        #![proptest_config(ProptestConfig::with_cases(256))]

        /// For each way to cut the bytes, the codec gets the same frames, and
        /// the same error or no error, with the stream and with no stream.
        #[test]
        fn the_codec_gives_the_same_frames_and_error(
            lengths in proptest::collection::vec(
                prop_oneof![0usize..200, 65_000usize..66_000, 69_990usize..70_020],
                1..5,
            ),
            cuts in proptest::collection::vec(any::<usize>(), 0..12),
        ) {
            let mut data = Vec::new();
            for (index, length) in lengths.iter().enumerate() {
                let opcode = if index % 2 == 0 { OpCode::Binary } else { OpCode::Ping };
                let opcode = if *length > 125 { OpCode::Binary } else { opcode };
                data.extend(frame(opcode, *length, true));
            }
            let (out, _) = run(&data, &cuts, LIMIT);
            let direct = decode(&data, LIMIT);
            let limited = decode(&out, LIMIT);
            prop_assert_eq!(limited.0, direct.0);
            prop_assert_eq!(&limited.1, &direct.1);
            if direct.1.is_none() {
                prop_assert_eq!(out, data);
            } else {
                prop_assert!(out.len() < data.len());
            }
        }
    }
}
