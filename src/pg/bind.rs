//! Bind positional values with the adapters of the active psycopg cursor.

use pyo3::intern;
use pyo3::prelude::*;
use pyo3::types::{PyBytes, PyString, PyTuple};
use std::io::Write;

/// psycopg consumes a pair of bytes at each percent, including inside a quoted string.
fn markers(sql: &str) -> impl Iterator<Item = (usize, Option<u8>)> + '_ {
    let mut start = 0;
    std::iter::from_fn(move || {
        let rest = sql.get(start..)?;
        let bytes = rest.as_bytes();
        // IN lists can have a marker every few bytes. Probe a short prefix
        // inline, then use the standard library's byte search on longer SQL.
        let next = bytes
            .get(..8)
            .unwrap_or(bytes)
            .iter()
            .position(|&b| b == b'%')
            .or_else(|| rest.find('%'))?;
        let offset = start + next;
        start = offset + 2;
        Some((offset, bytes.get(next + 1).copied()))
    })
}

fn positional(sql: &str, count: usize) -> bool {
    let mut seen = 0;
    for (_, marker) in markers(sql) {
        match marker {
            Some(b's') => seen += 1,
            Some(b'%') => (),
            _ => return false,
        }
    }
    seen == count
}

/// Return None before calling any dumper for a layout that psycopg must handle.
/// A custom dumper may have side effects. Never run it twice after a failure.
pub(super) fn client(
    cursor: &Bound<'_, PyAny>,
    transformer: &Bound<'_, PyAny>,
    sql: &Bound<'_, PyString>,
    params: &Bound<'_, PyTuple>,
) -> PyResult<Option<Vec<u8>>> {
    let py = sql.py();
    let sql = sql.to_str()?;
    if !positional(sql, params.len()) {
        return Ok(None);
    }
    let tx = transformer.call1((cursor,))?;
    if tx.getattr(intern!(py, "encoding"))?.extract::<&str>()? != "utf-8" {
        return Ok(None);
    }
    let mut rendered = Vec::with_capacity(sql.len() + params.len() * 4 + 1);
    let mut start = 0;
    let mut index = 0;
    for (offset, marker) in markers(sql) {
        rendered.extend_from_slice(&sql.as_bytes()[start..offset]);
        start = offset + 2;
        if marker == Some(b'%') {
            rendered.push(b'%');
            continue;
        }
        let value = params.get_borrowed_item(index)?;
        if value.is_none() {
            rendered.extend_from_slice(b"NULL");
        } else {
            // Only psycopg can quote a value. Keep its type casts and connection settings.
            let literal = tx.call_method1(intern!(py, "as_literal"), (value,))?;
            rendered.extend_from_slice(literal.cast::<PyBytes>()?.as_bytes());
        }
        index += 1;
    }
    rendered.extend_from_slice(&sql.as_bytes()[start..]);
    // On invalid custom output, let CPython report the same reason and
    // byte range as ClientCursor.mogrify() without decoding valid SQL twice.
    if std::str::from_utf8(&rendered).is_err() {
        PyString::from_bytes(py, &rendered)?;
    }
    Ok(Some(rendered))
}

/// A server layout depends only on SQL. The cursor adapts the values on every execution.
pub(super) fn server(sql: &str) -> Option<(Vec<u8>, usize)> {
    let mut rendered = Vec::with_capacity(sql.len());
    let mut start = 0;
    let mut index = 0;
    for (offset, marker) in markers(sql) {
        rendered.extend_from_slice(&sql.as_bytes()[start..offset]);
        match marker {
            Some(b'%') => rendered.push(b'%'),
            Some(b's') => {
                index += 1;
                write!(rendered, "${index}").unwrap();
            }
            _ => return None,
        }
        start = offset + 2;
    }
    rendered.extend_from_slice(&sql.as_bytes()[start..]);
    Some((rendered, index))
}

#[cfg(test)]
mod tests {
    use super::{positional, server};

    #[test]
    fn leave_parameter_values_to_the_server() {
        let layout = server("世界 %s%%%s%%s").unwrap();
        assert_eq!(layout.0, "世界 $1%$2%s".as_bytes());
        assert_eq!(layout.1, 2);
        assert!(server("%s %t").is_none());
        assert!(server("%s %").is_none());
    }

    #[test]
    fn marker_offsets_count_bytes_across_short_and_long_prefixes() {
        for width in 0..=64 {
            let prefix = "x".repeat(width);
            let sql = format!("{prefix}雪%s%%s '%s' %%%s");
            let (layout, count) = server(&sql).unwrap();
            assert_eq!(layout, format!("{prefix}雪$1%s '$2' %$3").as_bytes());
            assert_eq!(count, 3);
            assert!(positional(&sql, count));
            assert!(server(&format!("{prefix}%雪%s")).is_none());
            assert!(!positional(&format!("{prefix}%雪%s"), 1));
        }
    }

    #[test]
    fn validate_before_binding_any_value() {
        assert!(positional("SELECT '世界', %s, 17 %% %s", 2));
        assert!(positional("%%%s%%%s%%%%", 2));
        assert!(positional("SELECT '%%%%'", 0));
        for invalid in ["%", "%s%%%", "%(key)s", "%s %x", "%b", "%t", "%s%s", "%%s"] {
            assert!(!positional(invalid, 1), "{invalid}");
        }
    }
}
