//! Join the fragments of a WebSocket message (RFC 6455 section 5.4).
//!
//! actix-http gives each fragment as one `Item`. It does not join them. The
//! codec also refuses a continuation frame with no message in progress, and a
//! new data frame while a message is in progress. The joiner refuses these
//! cases too, so that it does not depend on the codec for its own state.

use actix_http::ws::Item;

/// A message that the joiner completed.
#[derive(Debug, PartialEq, Eq)]
pub(crate) enum Joined {
    Text(String),
    Binary(Vec<u8>),
}

/// Why the joiner refused a fragment. The connection must then close.
#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub(crate) enum JoinError {
    /// The fragment does not continue the message in progress.
    Protocol,
    /// The joined message is larger than the limit.
    TooLarge,
    /// The joined text is not valid UTF-8.
    InvalidUtf8,
}

impl JoinError {
    /// The close code of RFC 6455 section 7.4.1 for this error.
    pub(crate) fn close_code(self) -> u16 {
        match self {
            JoinError::Protocol => 1002,
            JoinError::InvalidUtf8 => 1007,
            JoinError::TooLarge => 1009,
        }
    }
}

/// The type of the message in progress.
#[derive(Clone, Copy, PartialEq, Eq)]
enum Kind {
    Text,
    Binary,
}

/// Joins the fragments of one message at a time.
///
/// The joiner keeps one buffer. The buffer never holds more than `max_size`
/// bytes. It checks text as each fragment arrives, so invalid UTF-8 fails at
/// the fragment that contains the first invalid byte.
pub(crate) struct FragmentJoiner {
    max_size: usize,
    /// The type of the message in progress, or `None` between messages.
    kind: Option<Kind>,
    buf: Vec<u8>,
    /// The length of the start of `buf` that holds only complete characters.
    checked: usize,
}

impl FragmentJoiner {
    /// A joiner that refuses a message of more than `max_size` bytes.
    pub(crate) fn new(max_size: usize) -> Self {
        FragmentJoiner {
            max_size,
            kind: None,
            buf: Vec::new(),
            checked: 0,
        }
    }

    /// Each lookahead uses one place in the batch, even if it finds a control frame.
    pub(crate) fn push_buffered(
        &mut self,
        first: Item,
        remaining: &mut usize,
        mut next: impl FnMut() -> Option<Item>,
    ) -> Result<Option<Joined>, JoinError> {
        let mut joined = self.push(first)?;
        while joined.is_none() && *remaining > 0 {
            *remaining -= 1;
            let Some(item) = next() else {
                break;
            };
            joined = self.push(item)?;
        }
        Ok(joined)
    }

    /// Add one fragment. The last fragment gives the joined message.
    ///
    /// After an error, the joiner drops the message in progress.
    pub(crate) fn push(&mut self, item: Item) -> Result<Option<Joined>, JoinError> {
        let result = self.add(item);
        if result.is_err() {
            self.reset();
        }
        result
    }

    fn add(&mut self, item: Item) -> Result<Option<Joined>, JoinError> {
        let (data, last) = match (item, self.kind) {
            (Item::FirstText(data), None) => {
                self.kind = Some(Kind::Text);
                (data, false)
            }
            (Item::FirstBinary(data), None) => {
                self.kind = Some(Kind::Binary);
                (data, false)
            }
            (Item::Continue(data), Some(_)) => (data, false),
            (Item::Last(data), Some(_)) => (data, true),
            _ => return Err(JoinError::Protocol),
        };
        // `buf` never holds more than `max_size` bytes, so this does not underflow.
        if data.len() > self.max_size - self.buf.len() {
            return Err(JoinError::TooLarge);
        }
        self.buf.extend_from_slice(&data);
        let kind = self.kind.unwrap_or(Kind::Binary);
        if kind == Kind::Text {
            self.check_utf8(last)?;
        }
        if !last {
            return Ok(None);
        }
        let buf = std::mem::take(&mut self.buf);
        self.reset();
        Ok(Some(match kind {
            // SAFETY: `check_utf8` found that all of `buf` is complete,
            // valid UTF-8. A second check would read the whole message again.
            Kind::Text => Joined::Text(unsafe { String::from_utf8_unchecked(buf) }),
            Kind::Binary => Joined::Binary(buf),
        }))
    }

    /// Check the bytes after the last complete character.
    ///
    /// A character that the end of the buffer cuts is not an error until the
    /// message ends. A byte that no valid character can contain is an error.
    fn check_utf8(&mut self, last: bool) -> Result<(), JoinError> {
        match std::str::from_utf8(&self.buf[self.checked..]) {
            Ok(_) => self.checked = self.buf.len(),
            // `error_len()` is `None` when the bytes stop inside a character.
            Err(error) if error.error_len().is_none() && !last => {
                self.checked += error.valid_up_to();
            }
            Err(_) => return Err(JoinError::InvalidUtf8),
        }
        Ok(())
    }

    fn reset(&mut self) {
        self.kind = None;
        self.buf = Vec::new();
        self.checked = 0;
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    use actix_web::web::Bytes;
    use proptest::prelude::*;

    fn first_text(data: &[u8]) -> Item {
        Item::FirstText(Bytes::copy_from_slice(data))
    }
    fn first_binary(data: &[u8]) -> Item {
        Item::FirstBinary(Bytes::copy_from_slice(data))
    }
    fn cont(data: &[u8]) -> Item {
        Item::Continue(Bytes::copy_from_slice(data))
    }
    fn last(data: &[u8]) -> Item {
        Item::Last(Bytes::copy_from_slice(data))
    }

    #[test]
    fn buffered_fragments_stop_at_the_budget_and_the_message_boundary() {
        let mut joiner = FragmentJoiner::new(64);
        let mut remaining = (0..16)
            .map(|_| cont(b"a"))
            .chain([last(b"b"), first_text(b"next")]);
        assert_eq!(
            joiner.push_buffered(first_text(b"x"), &mut 15, || remaining.next()),
            Ok(None)
        );
        assert_eq!(remaining.size_hint().0, 3);
        assert_eq!(
            joiner.push_buffered(remaining.next().unwrap(), &mut 15, || remaining.next()),
            Ok(Some(Joined::Text(format!("x{}b", "a".repeat(16)))))
        );
        assert_eq!(remaining.size_hint().0, 1);
    }

    #[test]
    fn a_fragment_error_stops_the_batch_before_another_read() {
        let mut joiner = FragmentJoiner::new(1);
        let mut remaining = [cont(b"b"), last(b"c")].into_iter();
        assert_eq!(
            joiner.push_buffered(first_binary(b"a"), &mut 15, || remaining.next()),
            Err(JoinError::TooLarge)
        );
        assert_eq!(remaining.size_hint().0, 1);
    }

    #[test]
    fn joins_text_fragments() {
        let mut joiner = FragmentJoiner::new(64);
        assert_eq!(joiner.push(first_text(b"Hel")), Ok(None));
        assert_eq!(joiner.push(cont(b"lo, ")), Ok(None));
        assert_eq!(
            joiner.push(last(b"world")),
            Ok(Some(Joined::Text("Hello, world".to_string())))
        );
    }

    #[test]
    fn joins_binary_fragments() {
        let mut joiner = FragmentJoiner::new(64);
        assert_eq!(joiner.push(first_binary(&[0, 0xff])), Ok(None));
        assert_eq!(
            joiner.push(last(&[0xfe])),
            Ok(Some(Joined::Binary(vec![0, 0xff, 0xfe])))
        );
    }

    #[test]
    fn empty_fragments_give_an_empty_message() {
        let mut joiner = FragmentJoiner::new(64);
        assert_eq!(joiner.push(first_text(b"")), Ok(None));
        assert_eq!(joiner.push(cont(b"")), Ok(None));
        assert_eq!(
            joiner.push(last(b"")),
            Ok(Some(Joined::Text(String::new())))
        );
    }

    #[test]
    fn a_second_message_starts_empty() {
        let mut joiner = FragmentJoiner::new(64);
        joiner.push(first_text(b"one")).unwrap();
        joiner.push(last(b"")).unwrap();
        joiner.push(first_binary(b"two")).unwrap();
        assert_eq!(
            joiner.push(last(b"")),
            Ok(Some(Joined::Binary(b"two".to_vec())))
        );
    }

    #[test]
    fn a_continuation_with_no_message_is_a_protocol_error() {
        let mut joiner = FragmentJoiner::new(64);
        assert_eq!(joiner.push(cont(b"x")), Err(JoinError::Protocol));
        let mut joiner = FragmentJoiner::new(64);
        assert_eq!(joiner.push(last(b"x")), Err(JoinError::Protocol));
    }

    #[test]
    fn a_new_message_in_a_message_is_a_protocol_error() {
        let mut joiner = FragmentJoiner::new(64);
        joiner.push(first_text(b"a")).unwrap();
        assert_eq!(joiner.push(first_text(b"b")), Err(JoinError::Protocol));
        let mut joiner = FragmentJoiner::new(64);
        joiner.push(first_binary(b"a")).unwrap();
        assert_eq!(joiner.push(first_text(b"b")), Err(JoinError::Protocol));
    }

    #[test]
    fn the_limit_applies_to_the_joined_message() {
        let mut joiner = FragmentJoiner::new(4);
        assert_eq!(joiner.push(first_binary(b"ab")), Ok(None));
        assert_eq!(joiner.push(cont(b"cd")), Ok(None));
        assert_eq!(joiner.push(last(b"e")), Err(JoinError::TooLarge));
        // A message of exactly the limit passes.
        let mut joiner = FragmentJoiner::new(4);
        joiner.push(first_text(b"ab")).unwrap();
        assert_eq!(
            joiner.push(last(b"cd")),
            Ok(Some(Joined::Text("abcd".to_string())))
        );
    }

    #[test]
    fn an_error_drops_the_message_in_progress() {
        let mut joiner = FragmentJoiner::new(4);
        joiner.push(first_binary(b"abc")).unwrap();
        assert_eq!(joiner.push(cont(&[0; 1000])), Err(JoinError::TooLarge));
        assert_eq!(joiner.buf.capacity(), 0);
        joiner.push(first_text(b"x")).unwrap();
        assert_eq!(
            joiner.push(last(b"")),
            Ok(Some(Joined::Text("x".to_string())))
        );
    }

    #[test]
    fn a_character_split_over_fragments_is_valid() {
        // U+20AC EURO SIGN is E2 82 AC, U+1F600 is F0 9F 98 80.
        let mut joiner = FragmentJoiner::new(64);
        assert_eq!(joiner.push(first_text(b"\xe2")), Ok(None));
        assert_eq!(joiner.push(cont(b"\x82")), Ok(None));
        assert_eq!(joiner.push(cont(b"\xac\xf0\x9f")), Ok(None));
        assert_eq!(joiner.push(cont(b"")), Ok(None));
        assert_eq!(
            joiner.push(last(b"\x98\x80")),
            Ok(Some(Joined::Text("\u{20ac}\u{1f600}".to_string())))
        );
    }

    #[test]
    fn invalid_utf8_fails_at_the_fragment_with_the_invalid_byte() {
        let mut joiner = FragmentJoiner::new(64);
        assert_eq!(joiner.push(first_text(b"ok")), Ok(None));
        assert_eq!(joiner.push(cont(b"\xff")), Err(JoinError::InvalidUtf8));
    }

    #[test]
    fn an_impossible_prefix_fails_before_the_character_ends() {
        // F4 90 starts a code point above U+10FFFF, ED A0 a surrogate.
        for prefix in [&b"\xf4\x90"[..], b"\xed\xa0", b"\xc0", b"\xe0\x80"] {
            let mut joiner = FragmentJoiner::new(64);
            assert_eq!(
                joiner.push(first_text(prefix)),
                Err(JoinError::InvalidUtf8),
                "{prefix:x?}"
            );
        }
    }

    #[test]
    fn text_that_ends_inside_a_character_is_invalid() {
        let mut joiner = FragmentJoiner::new(64);
        assert_eq!(joiner.push(first_text(b"a\xe2\x82")), Ok(None));
        assert_eq!(joiner.push(last(b"")), Err(JoinError::InvalidUtf8));
    }

    #[test]
    fn binary_is_not_checked_for_utf8() {
        let mut joiner = FragmentJoiner::new(64);
        joiner.push(first_binary(b"\xff")).unwrap();
        assert_eq!(
            joiner.push(last(b"\xe2")),
            Ok(Some(Joined::Binary(b"\xff\xe2".to_vec())))
        );
    }

    #[test]
    fn close_codes() {
        assert_eq!(JoinError::Protocol.close_code(), 1002);
        assert_eq!(JoinError::InvalidUtf8.close_code(), 1007);
        assert_eq!(JoinError::TooLarge.close_code(), 1009);
    }

    /// The index of the first byte after which `data` cannot start valid UTF-8.
    fn first_invalid_byte(data: &[u8]) -> Option<usize> {
        (0..data.len())
            .find(|&end| std::str::from_utf8(&data[..=end]).is_err_and(|e| e.error_len().is_some()))
    }

    /// Bytes that are mostly UTF-8, with some invalid bytes and cut characters.
    fn message_bytes() -> impl Strategy<Value = Vec<u8>> {
        prop::collection::vec(
            prop_oneof![
                4 => any::<char>().prop_map(|c| c.to_string().into_bytes()),
                1 => any::<u8>().prop_map(|b| vec![b]),
                1 => any::<char>().prop_map(|c| {
                    let bytes = c.to_string().into_bytes();
                    bytes[..bytes.len().saturating_sub(1).max(1)].to_vec()
                }),
            ],
            0..12,
        )
        .prop_map(|parts| parts.concat())
    }

    proptest! {
        /// Fragments give the result of a check of the whole message, at the
        /// fragment where the whole message first becomes wrong.
        #[test]
        fn fragments_match_the_whole_message(
            data in message_bytes(),
            cuts in prop::collection::vec(any::<prop::sample::Index>(), 0..6),
            text in any::<bool>(),
            max_size in 0usize..40,
        ) {
            let mut cuts: Vec<usize> = cuts.iter().map(|i| i.index(data.len() + 1)).collect();
            cuts.sort_unstable();
            let mut bounds = vec![0];
            bounds.extend(cuts);
            bounds.push(data.len());
            let pieces: Vec<&[u8]> = bounds.windows(2).map(|w| &data[w[0]..w[1]]).collect();

            // The expected result: the index of the fragment that fails, and why.
            let invalid_at = if text { first_invalid_byte(&data) } else { None };
            let mut expected = None;
            for (index, window) in bounds.windows(2).enumerate() {
                let (start, end) = (window[0], window[1]);
                if end > max_size {
                    expected = Some((index, JoinError::TooLarge));
                    break;
                }
                if invalid_at.is_some_and(|at| start <= at && at < end) {
                    expected = Some((index, JoinError::InvalidUtf8));
                    break;
                }
            }
            let last_index = pieces.len() - 1;
            if expected.is_none() && text && std::str::from_utf8(&data).is_err() {
                expected = Some((last_index, JoinError::InvalidUtf8));
            }

            let mut joiner = FragmentJoiner::new(max_size);
            for (index, piece) in pieces.iter().enumerate() {
                let item = match (index, index == last_index) {
                    (0, false) if text => first_text(piece),
                    (0, false) => first_binary(piece),
                    // One piece: an empty first fragment, then the last one.
                    (0, true) => {
                        let first = if text { first_text(b"") } else { first_binary(b"") };
                        prop_assert_eq!(joiner.push(first), Ok(None));
                        last(piece)
                    }
                    (_, false) => cont(piece),
                    (_, true) => last(piece),
                };
                let result = joiner.push(item);
                match expected {
                    Some((at, error)) if at == index => {
                        prop_assert_eq!(result, Err(error));
                        return Ok(());
                    }
                    _ if index == last_index => {
                        let joined = if text {
                            Joined::Text(String::from_utf8(data.clone()).unwrap())
                        } else {
                            Joined::Binary(data.clone())
                        };
                        prop_assert_eq!(result, Ok(Some(joined)));
                    }
                    _ => prop_assert_eq!(result, Ok(None)),
                }
                prop_assert!(joiner.buf.len() <= max_size);
            }
        }
    }
}
