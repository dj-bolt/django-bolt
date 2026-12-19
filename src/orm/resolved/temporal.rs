//! Calendar functions share the native transform renderer. A timezone is
//! always bound after the input, while DATE_TRUNC's unit comes before it.

use super::*;
use crate::orm::temporal::Transform;
use pyo3::exceptions::PyValueError;

impl<'py> Compiler<'py> {
    pub(super) fn temporal(&self, kind: &str, node: &Bound<'py, PyAny>) -> Result<Sql<'py>> {
        let py = self.py;
        let details = self
            .kinds
            .get_item(intern!(py, "temporal"))?
            .ok_or(Error::Unsupported)?
            .call1((node, self.connection.getattr(intern!(py, "ops"))?))?;
        let details = details.cast_exact::<PyTuple>()?;
        if kind == "Now" {
            return Ok(Sql::new("STATEMENT_TIMESTAMP()"));
        }
        let unit = details.get_item(0)?;
        let zone = details.get_item(2)?;
        let source = node
            .getattr(intern!(py, "source_expressions"))?
            .get_item(0)?;
        let mut sql = self.expr(&source)?;
        if unit.is_none() {
            return Err(
                PyValueError::new_err("tzinfo can only be used with DateTimeField.").into(),
            );
        }
        let unit = unit.cast_exact::<PyString>()?;
        if !zone.is_none() {
            sql.text.push_str(" AT TIME ZONE ");
            sql.bind(zone);
        }
        match kind {
            "TruncDate" => sql.text = format!("({})::date", sql.text),
            "TruncTime" => sql.text = format!("({})::time", sql.text),
            name if name.starts_with("Trunc") => {
                let suffix = if details.get_item(1)?.is_truthy()? {
                    "::time"
                } else {
                    ""
                };
                sql.text = format!("DATE_TRUNC(%s, {}){suffix}", sql.text);
                sql.params.insert(0, unit.clone().into_any());
            }
            name if name.starts_with("Extract") => {
                let name = unit.to_str().ok();
                let Some(rendered) =
                    name.and_then(|name| Transform::resolved_extract(name, &sql.text))
                else {
                    // Python's repr() also handles unpaired Unicode surrogates.
                    // No unvalidated identifier reaches the SQL renderer.
                    let invalid = unit.call_method0(intern!(py, "upper"))?.repr()?;
                    return Err(PyValueError::new_err(format!(
                        "Invalid lookup type: {}",
                        invalid.to_str()?
                    ))
                    .into());
                };
                sql.text = rendered;
                if name == Some("second") {
                    sql.params
                        .insert(0, intern!(py, "second").clone().into_any());
                }
            }
            _ => return Err(Error::Unsupported),
        }
        Ok(sql)
    }
}
