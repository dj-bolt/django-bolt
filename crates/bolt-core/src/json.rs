//! Nesting depth check of JSON documents from requests.
//!
//! msgspec decodes each nesting level with one C call, and each call uses C stack.
//! A request body with thousands of levels overflows the 2 MiB stack of a worker
//! thread before the recursion limit of Python stops msgspec, and the process
//! stops with SIGSEGV. Python calls `json_depth_error` before msgspec decodes a
//! document from a request, and rejects the document when it is too deep.

use memchr::{memchr2, memchr2_iter};
use pyo3::buffer::PyBuffer;
use pyo3::exceptions::PyTypeError;
use pyo3::prelude::*;
use pyo3::types::{PyBytes, PyString};

/// Return the byte offset of the first `[` or `{` that opens level `max_depth + 1`.
///
/// Return `None` when no container opens below level `max_depth`.
/// A bracket in a string does not count. A backslash in a string escapes the next byte.
/// The scan does not validate the JSON. Up to the first syntax error, it counts the
/// same levels as a JSON parser. A parser stops at that error, so it never goes deeper.
pub fn depth_exceeded_at(data: &[u8], max_depth: usize) -> Option<usize> {
    // The depth cannot exceed the number of opening brackets, in strings or not.
    // A SIMD count stops after `max_depth + 1` brackets, so a typical body skips the scan,
    // and a body with many brackets pays only for the start of the count.
    if memchr2_iter(b'[', b'{', data).take(max_depth + 1).count() <= max_depth {
        return None;
    }
    let mut depth = 0usize;
    let mut index = 0usize;
    while index < data.len() {
        match data[index] {
            b'[' | b'{' => {
                depth += 1;
                if depth > max_depth {
                    return Some(index);
                }
            }
            b']' | b'}' => depth = depth.saturating_sub(1),
            b'"' => {
                // Skip the string: find each quote or backslash with SIMD.
                index += 1;
                loop {
                    match memchr2(b'"', b'\\', &data[index..]) {
                        None => return None,
                        Some(offset) if data[index + offset] == b'"' => {
                            index += offset;
                            break;
                        }
                        // The backslash escapes the next byte.
                        Some(offset) => index += offset + 2,
                    }
                    if index >= data.len() {
                        return None;
                    }
                }
            }
            _ => {}
        }
        index += 1;
    }
    None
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

    /// The reference: a byte loop with an explicit string state, and no SIMD skip.
    fn reference(data: &[u8], max_depth: usize) -> Option<usize> {
        let (mut depth, mut in_string, mut escaped) = (0usize, false, false);
        for (index, &byte) in data.iter().enumerate() {
            if in_string {
                if escaped {
                    escaped = false;
                } else if byte == b'\\' {
                    escaped = true;
                } else if byte == b'"' {
                    in_string = false;
                }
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

    proptest! {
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
                0..128,
            ),
            max_depth in 0usize..16,
        ) {
            prop_assert_eq!(depth_exceeded_at(&data, max_depth), reference(&data, max_depth));
        }
    }
}
