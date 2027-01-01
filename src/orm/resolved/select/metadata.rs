//! compiler.select exposes each expression's original parameter container.
//! Final statement parameters are still a tuple on all Django versions.

use super::*;
use pyo3::types::PyBool;

enum Parameters<'py> {
    List,
    Tuple,
    Raw(Bound<'py, PyAny>),
}

impl<'py> Compiler<'py> {
    pub(super) fn selection_pair(
        &self,
        formats: &Bound<'py, PyDict>,
        col: &Column<'py>,
    ) -> Result<Bound<'py, PyTuple>> {
        let py = self.py;
        let params = match col.pair {
            PairFormat::Value if self.version < (6, 1) => Parameters::List,
            PairFormat::Literal | PairFormat::Value => Parameters::Tuple,
            PairFormat::Expression => self.expression_parameters(formats, &col.expr, &col.sql)?,
        };
        Ok(match params {
            Parameters::List => {
                (&col.sql.text, PyList::new(py, &col.sql.params)?).into_pyobject(py)?
            }
            Parameters::Tuple => col.sql.pair(py)?,
            Parameters::Raw(params) => (&col.sql.text, params).into_pyobject(py)?,
        })
    }

    pub(in crate::orm::resolved) fn tuple_parameters(
        &self,
        node: &Bound<'py, PyAny>,
        sql: &Sql<'py>,
    ) -> Result<bool> {
        let formats = self
            .kinds
            .get_item(intern!(self.py, "select_params"))?
            .ok_or(Error::Unsupported)?;
        Ok(
            match self.expression_parameters(formats.cast_exact::<PyDict>()?, node, sql)? {
                Parameters::List => false,
                Parameters::Tuple => true,
                Parameters::Raw(params) => params.is_exact_instance_of::<PyTuple>(),
            },
        )
    }

    fn expression_parameters(
        &self,
        formats: &Bound<'py, PyDict>,
        expression: &Bound<'py, PyAny>,
        sql: &Sql<'py>,
    ) -> Result<Parameters<'py>> {
        let py = self.py;
        let mut node = expression.clone();
        // The column owns the whole chain. Compare identities at doubling
        // intervals (Brent's algorithm) without hashing Django expressions.
        let mut checkpoint = node.as_ptr();
        let mut depth = 0usize;
        loop {
            let format = match formats.get_item(node.get_type())? {
                Some(format) => format,
                None if self.version < (6, 0) && !self.kinds.contains(node.get_type())? => formats
                    .get_item(intern!(py, "postgres"))?
                    .ok_or(Error::Unsupported)?
                    .call1((&node,))?,
                None => return Ok(Parameters::Tuple),
            };
            let list = match format.cast_exact::<PyString>()?.to_str()? {
                child @ ("expression" | "lhs" | "config") => {
                    // Wrappers forward the parameter object of the inner expression.
                    let attribute = match child {
                        "lhs" => intern!(py, "lhs"),
                        "config" => intern!(py, "config"),
                        _ => intern!(py, "expression"),
                    };
                    node = node.getattr(attribute)?;
                    if node.as_ptr() == checkpoint {
                        return Err(Error::Unsupported);
                    }
                    depth += 1;
                    if depth.is_power_of_two() {
                        checkpoint = node.as_ptr();
                    }
                    continue;
                }
                "raw" => {
                    return Ok(Parameters::Raw(node.getattr(intern!(py, "params"))?));
                }
                "aggregate" => !node.getattr(intern!(py, "filter"))?.is_truthy()?,
                // Exists compiles an empty subquery as Value(False). A live
                // subquery selects Value(1) and keeps its tuple of parameters.
                "exists" => {
                    matches!(sql.params.as_slice(), [value] if value.is(PyBool::new(py, false)))
                }
                "list" => true,
                "tuple" => false,
                _ => return Err(Error::Unsupported),
            };
            return Ok(if list {
                Parameters::List
            } else {
                Parameters::Tuple
            });
        }
    }
}
