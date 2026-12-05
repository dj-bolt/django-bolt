//! Nesting depth check of JSON documents from requests.
//!
//! msgspec decodes each nesting level with one C call, and each call uses C stack.
//! A request body with thousands of levels overflows the 2 MiB stack of a worker
//! thread before the recursion limit of Python stops msgspec, and the process
//! stops with SIGSEGV. Python calls `json_depth_error` before msgspec decodes a
//! document from a request, and rejects the document when it is too deep.

use pyo3::buffer::PyBuffer;
use pyo3::exceptions::PyTypeError;
use pyo3::prelude::*;
use pyo3::types::{PyBytes, PyString};

/// The scan reads the document in blocks of 64 bytes. One `u64` has one bit for each byte.
const BLOCK: usize = 64;

/// The bytes of one block that the scan uses. Bit `i` is for byte `i`.
#[derive(Debug, PartialEq, Eq, Clone, Copy)]
struct BlockMasks {
    /// Each `"`.
    quotes: u64,
    /// Each `\`.
    backslashes: u64,
    /// Each `[` and `{`.
    openers: u64,
    /// Each `]` and `}`.
    closers: u64,
}

/// `|` with this byte makes `[` equal to `{`, and `]` equal to `}`. No other byte becomes `{` or `}`.
const BRACE_BIT: u8 = 0x20;

/// Find the bytes of `block` with 16-byte SSE2 compares. Each x86-64 processor has SSE2.
#[cfg(target_arch = "x86_64")]
#[inline(always)]
fn block_masks(block: &[u8; BLOCK]) -> BlockMasks {
    use std::arch::x86_64::{
        __m128i, _mm_cmpeq_epi8, _mm_loadu_si128, _mm_movemask_epi8, _mm_or_si128, _mm_set1_epi8,
    };
    let mut masks = BlockMasks {
        quotes: 0,
        backslashes: 0,
        openers: 0,
        closers: 0,
    };
    for (part, bytes) in block.as_chunks::<16>().0.iter().enumerate() {
        // SAFETY: `bytes` has 16 bytes, and `_mm_loadu_si128` reads 16 bytes with no alignment.
        // SSE2 is in the baseline of each x86-64 target.
        let (quotes, backslashes, openers, closers) = unsafe {
            let vector = _mm_loadu_si128(bytes.as_ptr().cast::<__m128i>());
            let braces = _mm_or_si128(vector, _mm_set1_epi8(BRACE_BIT as i8));
            (
                _mm_movemask_epi8(_mm_cmpeq_epi8(vector, _mm_set1_epi8(b'"' as i8))),
                _mm_movemask_epi8(_mm_cmpeq_epi8(vector, _mm_set1_epi8(b'\\' as i8))),
                _mm_movemask_epi8(_mm_cmpeq_epi8(braces, _mm_set1_epi8(b'{' as i8))),
                _mm_movemask_epi8(_mm_cmpeq_epi8(braces, _mm_set1_epi8(b'}' as i8))),
            )
        };
        // `_mm_movemask_epi8` sets only the low 16 bits.
        let shift = part * 16;
        masks.quotes |= (quotes as u64) << shift;
        masks.backslashes |= (backslashes as u64) << shift;
        masks.openers |= (openers as u64) << shift;
        masks.closers |= (closers as u64) << shift;
    }
    masks
}

/// Find the bytes of `block` with 16-byte NEON compares. Each AArch64 processor has NEON.
#[cfg(target_arch = "aarch64")]
#[inline(always)]
fn block_masks(block: &[u8; BLOCK]) -> BlockMasks {
    use std::arch::aarch64::{
        uint8x16_t, vandq_u8, vceqq_u8, vdupq_n_u8, vgetq_lane_u64, vld1q_u8, vorrq_u8, vpaddq_u8,
        vreinterpretq_u64_u8,
    };
    const BIT_OF_BYTE: [u8; 16] = [1, 2, 4, 8, 16, 32, 64, 128, 1, 2, 4, 8, 16, 32, 64, 128];
    // SAFETY: each load reads 16 bytes from an array of 16 or 64 bytes.
    // NEON is in the baseline of each AArch64 target.
    unsafe {
        let bit_of_byte = vld1q_u8(BIT_OF_BYTE.as_ptr());
        let vectors = [
            vld1q_u8(block.as_ptr()),
            vld1q_u8(block.as_ptr().add(16)),
            vld1q_u8(block.as_ptr().add(32)),
            vld1q_u8(block.as_ptr().add(48)),
        ];
        // Three pairwise sums move the 64 compare results to the 64 bits of the low half.
        let mask_of = |equal: [uint8x16_t; 4]| -> u64 {
            let low = vpaddq_u8(
                vandq_u8(equal[0], bit_of_byte),
                vandq_u8(equal[1], bit_of_byte),
            );
            let high = vpaddq_u8(
                vandq_u8(equal[2], bit_of_byte),
                vandq_u8(equal[3], bit_of_byte),
            );
            let sums = vpaddq_u8(low, high);
            vgetq_lane_u64::<0>(vreinterpretq_u64_u8(vpaddq_u8(sums, sums)))
        };
        let brace_bit = vdupq_n_u8(BRACE_BIT);
        let braces = vectors.map(|vector| vorrq_u8(vector, brace_bit));
        BlockMasks {
            quotes: mask_of(vectors.map(|vector| vceqq_u8(vector, vdupq_n_u8(b'"')))),
            backslashes: mask_of(vectors.map(|vector| vceqq_u8(vector, vdupq_n_u8(b'\\')))),
            openers: mask_of(braces.map(|vector| vceqq_u8(vector, vdupq_n_u8(b'{')))),
            closers: mask_of(braces.map(|vector| vceqq_u8(vector, vdupq_n_u8(b'}')))),
        }
    }
}

/// Find the bytes of `block` on a target with no SIMD code here.
#[cfg(not(any(target_arch = "x86_64", target_arch = "aarch64")))]
#[inline(always)]
fn block_masks(block: &[u8; BLOCK]) -> BlockMasks {
    block_masks_portable(block)
}

/// Find the bytes of `block` with 64-bit arithmetic, 8 bytes at a time.
#[cfg(any(test, not(any(target_arch = "x86_64", target_arch = "aarch64"))))]
fn block_masks_portable(block: &[u8; BLOCK]) -> BlockMasks {
    const ONES: u64 = 0x0101_0101_0101_0101;
    const LOW_7_BITS: u64 = 0x7F7F_7F7F_7F7F_7F7F;
    /// One bit for each byte of `word` that is equal to `needle`. Byte 0 is the lowest byte.
    fn equal_bytes(word: u64, needle: u8) -> u64 {
        let difference = word ^ (u64::from(needle) * ONES);
        // The sum sets bit 7 of each byte that has a low bit. No carry leaves a byte.
        let top_bits = !(((difference & LOW_7_BITS) + LOW_7_BITS) | difference | LOW_7_BITS);
        // The product collects bit 7 of the 8 bytes in the highest byte.
        ((top_bits >> 7).wrapping_mul(0x0102_0408_1020_4080)) >> 56
    }
    let mut masks = BlockMasks {
        quotes: 0,
        backslashes: 0,
        openers: 0,
        closers: 0,
    };
    for (part, bytes) in block.as_chunks::<8>().0.iter().enumerate() {
        let word = u64::from_le_bytes(*bytes);
        let braces = word | (u64::from(BRACE_BIT) * ONES);
        let shift = part * 8;
        masks.quotes |= equal_bytes(word, b'"') << shift;
        masks.backslashes |= equal_bytes(word, b'\\') << shift;
        masks.openers |= equal_bytes(braces, b'{') << shift;
        masks.closers |= equal_bytes(braces, b'}') << shift;
    }
    masks
}

/// Return true when `data` has more than `limit` bytes that are `[` or `{`.
///
/// The compiler makes SIMD code from the inner loop. The count stops after a block that passes the limit.
fn has_more_openers_than(data: &[u8], limit: usize) -> bool {
    let is_opener = |byte: &u8| byte | BRACE_BIT == b'{';
    let mut count = 0usize;
    let (blocks, rest) = data.as_chunks::<BLOCK>();
    for block in blocks {
        // A block has 64 bytes, so the count of one block fits in a `u8`.
        let mut in_block = 0u8;
        for byte in block {
            in_block += u8::from(is_opener(byte));
        }
        count += usize::from(in_block);
        if count > limit {
            return true;
        }
    }
    count + rest.iter().filter(|byte| is_opener(byte)).count() > limit
}

/// Return the byte offset of the first `[` or `{` that opens level `max_depth + 1`.
///
/// Return `None` when no container opens below level `max_depth`.
/// A bracket in a string does not count. A backslash escapes the next byte, in a string or not.
/// The scan does not validate the JSON. Up to the first syntax error, it counts the
/// same levels as a JSON parser. A parser stops at that error, so it never goes deeper.
/// A backslash that is not in a string is such an error.
pub fn depth_exceeded_at(data: &[u8], max_depth: usize) -> Option<usize> {
    // The depth cannot exceed the number of opening brackets, in strings or not.
    // So a typical body skips the scan, and a body with many brackets pays only
    // for the start of the count.
    if !has_more_openers_than(data, max_depth) {
        return None;
    }
    // The scan uses the method of simdjson. It finds the quotes, backslashes and brackets
    // of a block as bit masks, and then finds the bytes in strings with bit arithmetic.
    // A block whose brackets cannot pass the limit costs no loop over its bytes.
    const EVEN_BITS: u64 = 0x5555_5555_5555_5555;
    let mut depth = 0usize;
    // All bits are set when the block starts in a string.
    let mut in_string = 0u64;
    // Bit 0 is set when a backslash of the block before escapes the first byte of this block.
    let mut first_is_escaped = 0u64;
    let mut tail = [0u8; BLOCK];
    for start in (0..data.len()).step_by(BLOCK) {
        let block = match data[start..].first_chunk::<BLOCK>() {
            Some(block) => block,
            None => {
                // The zero bytes after the end of the document are not in a mask.
                let rest = &data[start..];
                tail[..rest.len()].copy_from_slice(rest);
                &tail
            }
        };
        let BlockMasks {
            mut quotes,
            backslashes,
            mut openers,
            mut closers,
        } = block_masks(block);
        if (backslashes | first_is_escaped) != 0 {
            // A byte after a run of backslashes with an odd length is escaped.
            // A backslash that is escaped does not start a run.
            let backslashes = backslashes & !first_is_escaped;
            let after_backslash = (backslashes << 1) | first_is_escaped;
            let odd_run_starts = backslashes & !EVEN_BITS & !after_backslash;
            // The carry of the sum goes through each run that starts at an odd bit.
            let (even_start_runs, into_next_block) = odd_run_starts.overflowing_add(backslashes);
            first_is_escaped = u64::from(into_next_block);
            let escaped = (EVEN_BITS ^ (even_start_runs << 1)) & after_backslash;
            quotes &= !escaped;
            openers &= !escaped;
            closers &= !escaped;
        }
        // Each bit from an opening quote to the byte before its closing quote.
        let strings = prefix_xor(quotes) ^ in_string;
        in_string = if strings >> 63 == 0 { 0 } else { u64::MAX };
        openers &= !strings;
        closers &= !strings;
        let opened = openers.count_ones() as usize;
        let closed = closers.count_ones() as usize;
        if depth + opened <= max_depth && closed <= depth {
            // The block cannot pass the limit, and the depth cannot go below zero.
            depth = depth + opened - closed;
            continue;
        }
        // Read the brackets of this block in their sequence.
        let mut brackets = openers | closers;
        while brackets != 0 {
            let offset = brackets.trailing_zeros();
            if openers & (1 << offset) == 0 {
                depth = depth.saturating_sub(1);
            } else {
                depth += 1;
                if depth > max_depth {
                    return Some(start + offset as usize);
                }
            }
            brackets &= brackets - 1;
        }
    }
    None
}

/// Return the XOR of each bit of `bits` with all the lower bits.
///
/// With one bit for each quote, the result has one bit for each byte in a string.
#[inline(always)]
fn prefix_xor(mut bits: u64) -> u64 {
    bits ^= bits << 1;
    bits ^= bits << 2;
    bits ^= bits << 4;
    bits ^= bits << 8;
    bits ^= bits << 16;
    bits ^= bits << 32;
    bits
}

/// Return the byte offset where the JSON document `data` goes deeper than `max_depth` levels.
///
/// `data` is `bytes`, `str`, or an object with the buffer protocol, such as `bytearray`
/// and `memoryview`. These are the types that msgspec decodes.
/// Return `None` when the document is not too deep.
#[pyfunction]
pub fn json_depth_error(data: &Bound<'_, PyAny>, max_depth: usize) -> PyResult<Option<usize>> {
    if let Ok(bytes) = data.cast::<PyBytes>() {
        return Ok(depth_exceeded_at(bytes.as_bytes(), max_depth));
    }
    if let Ok(text) = data.cast::<PyString>() {
        return Ok(depth_exceeded_at(text.to_str()?.as_bytes(), max_depth));
    }
    // Python code can change the bytes of a buffer, so the scan reads a copy.
    let Ok(buffer) = PyBuffer::<u8>::get(data) else {
        return Err(PyTypeError::new_err(format!(
            "a JSON document must be bytes, str or a bytes-like object, not {}",
            data.get_type().name()?
        )));
    };
    Ok(depth_exceeded_at(&buffer.to_vec(data.py())?, max_depth))
}

#[cfg(test)]
mod tests {
    use super::*;
    use proptest::prelude::*;

    /// The reference: a byte loop with an explicit string state and escape state.
    fn reference(data: &[u8], max_depth: usize) -> Option<usize> {
        let (mut depth, mut in_string, mut escaped) = (0usize, false, false);
        for (index, &byte) in data.iter().enumerate() {
            if escaped {
                escaped = false;
                continue;
            }
            if byte == b'\\' {
                escaped = true;
                continue;
            }
            if in_string {
                in_string = byte != b'"';
                continue;
            }
            match byte {
                b'"' => in_string = true,
                b'[' | b'{' => {
                    depth += 1;
                    if depth > max_depth {
                        return Some(index);
                    }
                }
                b']' | b'}' => depth = depth.saturating_sub(1),
                _ => {}
            }
        }
        None
    }

    /// The nesting depth of a decoded value: a scalar is 0, `[]` is 1.
    fn value_depth(value: &serde_json::Value) -> usize {
        match value {
            serde_json::Value::Array(items) => 1 + items.iter().map(value_depth).max().unwrap_or(0),
            serde_json::Value::Object(map) => 1 + map.values().map(value_depth).max().unwrap_or(0),
            _ => 0,
        }
    }

    /// Strings with many brackets, quotes and backslashes, so that the escapes matter.
    fn tricky_string() -> impl Strategy<Value = String> {
        proptest::collection::vec(
            prop_oneof![
                Just('['),
                Just(']'),
                Just('{'),
                Just('}'),
                Just('"'),
                Just('\\'),
                Just('é'),
                any::<char>()
            ],
            0..6,
        )
        .prop_map(|chars| chars.into_iter().collect())
    }

    fn json_value() -> impl Strategy<Value = serde_json::Value> {
        let leaf = prop_oneof![
            Just(serde_json::Value::Null),
            any::<bool>().prop_map(serde_json::Value::Bool),
            any::<i32>().prop_map(serde_json::Value::from),
            tricky_string().prop_map(serde_json::Value::String),
        ];
        leaf.prop_recursive(12, 64, 4, |inner| {
            prop_oneof![
                proptest::collection::vec(inner.clone(), 0..4).prop_map(serde_json::Value::Array),
                proptest::collection::vec((tricky_string(), inner), 0..4)
                    .prop_map(|pairs| serde_json::Value::Object(pairs.into_iter().collect())),
            ]
        })
    }

    #[test]
    fn counts_levels_outside_strings_only() {
        assert_eq!(depth_exceeded_at(b"[[1]]", 2), None);
        assert_eq!(depth_exceeded_at(b"[[1]]", 1), Some(1));
        assert_eq!(depth_exceeded_at(b"{\"a\":{\"b\":[]}}", 2), Some(10));
        assert_eq!(depth_exceeded_at(b"[\"[[[[\"]", 1), None);
        assert_eq!(depth_exceeded_at(br#"["\"[[[["]"#, 1), None);
        assert_eq!(depth_exceeded_at(br#"["\\",[[]]]"#, 2), Some(7));
        assert_eq!(depth_exceeded_at(b"]]]][[", 1), Some(5));
        assert_eq!(depth_exceeded_at(b"", 0), None);
        assert_eq!(depth_exceeded_at(b"1", 0), None);
        assert_eq!(depth_exceeded_at(b"[", 0), Some(0));
    }

    #[test]
    fn many_openers_in_a_shallow_document_are_not_too_deep() {
        let shallow = "[1],".repeat(50);
        assert_eq!(
            depth_exceeded_at(format!("[{shallow}1]").as_bytes(), 2),
            None
        );
        let objects = r#"{"a":{}},"#.repeat(50);
        assert_eq!(
            depth_exceeded_at(format!("[{objects}1]").as_bytes(), 3),
            None
        );
    }

    #[test]
    fn many_openers_in_a_string_only_are_not_too_deep() {
        let text = format!(r#"["{}"]"#, "[{".repeat(500));
        assert_eq!(depth_exceeded_at(text.as_bytes(), 1), None);
        assert_eq!(depth_exceeded_at(text.as_bytes(), 0), Some(0));
    }

    #[test]
    fn unterminated_strings_and_escapes_end_the_scan() {
        assert_eq!(depth_exceeded_at(b"[\"[[[", 1), None);
        assert_eq!(depth_exceeded_at(b"[\"\\", 1), None);
        assert_eq!(depth_exceeded_at(b"[\"ab\\", 1), None);
    }

    #[test]
    fn strings_and_escapes_go_across_blocks() {
        // The string starts in the first block, and the brackets in it are in the next blocks.
        let long_string = format!(r#"["{}{}",[]]"#, "a".repeat(BLOCK), "[{".repeat(BLOCK));
        assert_eq!(depth_exceeded_at(long_string.as_bytes(), 2), None);
        assert_eq!(
            depth_exceeded_at(long_string.as_bytes(), 1),
            Some(long_string.len() - 3)
        );
        // Each position of a backslash at the end of a block, with each run length.
        for padding in BLOCK - 8..BLOCK + 8 {
            for run in 1..6 {
                let text = format!(
                    r#"["{}{}"[[","x",[[]]]"#,
                    "a".repeat(padding),
                    "\\".repeat(run)
                );
                assert_eq!(
                    depth_exceeded_at(text.as_bytes(), 2),
                    reference(text.as_bytes(), 2),
                    "padding {padding}, run {run}"
                );
            }
        }
    }

    #[test]
    fn the_limit_and_one_more_level_in_a_long_document() {
        for (open, close) in [("[", "]"), ("{\"k\":", "}"), (" [\n", "\t] ")] {
            let at_limit = format!("{}1{}", open.repeat(1000), close.repeat(1000));
            assert_eq!(depth_exceeded_at(at_limit.as_bytes(), 1000), None);
            let too_deep = format!("{}1{}", open.repeat(1001), close.repeat(1001));
            let offset = open.len() * 1000 + open.find(['[', '{']).unwrap();
            assert_eq!(depth_exceeded_at(too_deep.as_bytes(), 1000), Some(offset));
        }
        // A long shallow document before the deep part.
        let shallow = r#"{"a":[1,"]]"],"b":{}},"#.repeat(500);
        let text = format!("[{shallow}{}", "[".repeat(1000));
        assert_eq!(
            depth_exceeded_at(text.as_bytes(), 1000),
            Some(text.len() - 1)
        );
        assert_eq!(depth_exceeded_at(text.as_bytes(), 1001), None);
    }

    #[test]
    fn the_opener_count_stops_at_the_limit() {
        assert!(!has_more_openers_than(b"", 0));
        assert!(has_more_openers_than(b"[", 0));
        assert!(!has_more_openers_than(b"[{", 2));
        assert!(has_more_openers_than(b"[{[", 2));
        assert!(!has_more_openers_than("]}\"\\;=".repeat(100).as_bytes(), 0));
        let text = format!("{}[{{", "a[".repeat(BLOCK * 2));
        assert!(has_more_openers_than(text.as_bytes(), BLOCK * 2 + 1));
        assert!(!has_more_openers_than(text.as_bytes(), BLOCK * 2 + 2));
    }

    proptest! {
        /// The SIMD code of this target finds the same bytes as the 64-bit arithmetic.
        #[test]
        fn simd_masks_are_the_portable_masks(
            bytes in proptest::collection::vec(
                prop_oneof![
                    Just(b'['), Just(b']'), Just(b'{'), Just(b'}'), Just(b'"'), Just(b'\\'),
                    // The bytes that differ from a bracket, a quote or a backslash in one bit.
                    Just(b';'), Just(b'='), Just(0xDB), Just(0xDD), Just(0xFB), Just(0xFD),
                    Just(0x02), Just(0xA2), Just(0x7C), Just(0xDC),
                    any::<u8>()
                ],
                BLOCK,
            ),
        ) {
            let block: [u8; BLOCK] = bytes.try_into().unwrap();
            let masks = block_masks(&block);
            prop_assert_eq!(masks, block_masks_portable(&block));
            for (index, byte) in block.iter().enumerate() {
                prop_assert_eq!(masks.quotes >> index & 1 == 1, *byte == b'"');
                prop_assert_eq!(masks.backslashes >> index & 1 == 1, *byte == b'\\');
                prop_assert_eq!(masks.openers >> index & 1 == 1, matches!(byte, b'[' | b'{'));
                prop_assert_eq!(masks.closers >> index & 1 == 1, matches!(byte, b']' | b'}'));
            }
        }

        /// The opener count gives the result of a count of all the bytes.
        #[test]
        fn opener_count_is_exact(
            data in proptest::collection::vec(
                prop_oneof![Just(b'['), Just(b'{'), Just(b';'), Just(0xDB), any::<u8>()],
                0..300,
            ),
            limit in 0usize..200,
        ) {
            let openers = data.iter().filter(|byte| matches!(byte, b'[' | b'{')).count();
            prop_assert_eq!(has_more_openers_than(&data, limit), openers > limit);
        }

        /// A serialized value goes exactly as deep as the value.
        #[test]
        fn depth_of_serialized_value(value in json_value(), pretty in any::<bool>()) {
            let text = if pretty {
                serde_json::to_string_pretty(&value).unwrap()
            } else {
                serde_json::to_string(&value).unwrap()
            };
            let depth = value_depth(&value);
            prop_assert_eq!(depth_exceeded_at(text.as_bytes(), depth), None);
            if depth > 0 {
                prop_assert!(depth_exceeded_at(text.as_bytes(), depth - 1).is_some());
            }
        }

        /// Any bytes give the result of the reference scan.
        #[test]
        fn same_as_reference(
            data in proptest::collection::vec(
                prop_oneof![
                    Just(b'['), Just(b']'), Just(b'{'), Just(b'}'),
                    Just(b'"'), Just(b'\\'), any::<u8>()
                ],
                // More than four blocks, so that strings and escapes go across blocks.
                0..300,
            ),
            max_depth in 0usize..16,
        ) {
            prop_assert_eq!(depth_exceeded_at(&data, max_depth), reference(&data, max_depth));
        }
    }
}
