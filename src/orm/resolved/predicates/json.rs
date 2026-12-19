//! Native PostgreSQL jsonb lookups over resolved Django expressions. A
//! single integer key is an array subscript. Multiple keys bind as a path,
//! while a key tested for existence always stays a string.

use super::*;
use pyo3::exceptions::PyValueError;

impl<'py> Compiler<'py> {
    fn check_json(&self, node: &Bound<'py, PyAny>) -> Result<()> {
        if self
            .kinds
            .get_item(intern!(self.py, "json_guard"))?
            .ok_or(Error::Unsupported)?
            .call1((node, &self.connection))?
            .is_truthy()?
        {
            Ok(())
        } else {
            Err(Error::Unsupported)
        }
    }

    fn json_path(
        &self,
        node: &Bound<'py, PyAny>,
    ) -> Result<(Bound<'py, PyAny>, Vec<Bound<'py, PyAny>>)> {
        let path = self
            .kinds
            .get_item(intern!(self.py, "json_path"))?
            .ok_or(Error::Unsupported)?
            .call1((node,))?;
        let path = path.cast_exact::<PyTuple>()?;
        Ok((path.get_item(0)?, path.get_item(1)?.extract()?))
    }

    pub(in crate::orm::resolved) fn json_key(
        &self,
        node: &Bound<'py, PyAny>,
        text: bool,
    ) -> Result<Sql<'py>> {
        let (source, keys) = self.json_path(node)?;
        self.key_sql(&source, keys, text)
    }

    fn key_sql(
        &self,
        source: &Bound<'py, PyAny>,
        mut keys: Vec<Bound<'py, PyAny>>,
        text: bool,
    ) -> Result<Sql<'py>> {
        let mut sql = self.expr(source)?;
        if keys.len() > 1 {
            sql.text.push_str(if text { " #>> " } else { " #> " });
            sql.bind(PyList::new(self.py, keys)?.into_any());
        } else {
            let key = keys.pop().ok_or(Error::Unsupported)?;
            sql.text.push_str(if text { " ->> " } else { " -> " });
            sql.bind(match self.py.get_type::<PyInt>().call1((&key,)) {
                Ok(index) => index,
                Err(err) if err.is_instance_of::<PyValueError>(self.py) => key,
                Err(err) => return Err(err.into()),
            });
        }
        Ok(sql.wrap())
    }

    pub(in crate::orm::resolved) fn json_null(&self, node: &Bound<'py, PyAny>) -> Result<Sql<'py>> {
        self.check_json(node)?;
        let field = node.getattr(intern!(self.py, "output_field"))?;
        self.field_value(node.getattr(intern!(self.py, "value"))?, &field, false)
    }

    pub(super) fn json_lookup(
        &self,
        node: &Bound<'py, PyAny>,
        lhs: &Bound<'py, PyAny>,
        rhs: &Bound<'py, PyAny>,
        kind: &str,
        name: &str,
    ) -> Result<Option<Sql<'py>>> {
        self.check_json(node)?;
        let py = self.py;
        let op = match name {
            "contains" => " @> ",
            "contained_by" => " <@ ",
            "has_key" => " ? ",
            "has_keys" => " ?& ",
            "has_any_keys" => " ?| ",
            "iexact" if rhs.is_none() && kind == "KeyTextTransform" => {
                // On 6.1+, key__iexact=None delegates to JSON equality.
                let mut sql = self.json_key(lhs, false)?;
                sql.text.push_str(" = ");
                sql.bind(
                    self.connection
                        .getattr(intern!(py, "ops"))?
                        .call_method1(intern!(py, "adapt_json_value"), (py.None(), py.None()))?,
                );
                return Ok(Some(sql));
            }
            _ => {
                if name == "exact"
                    && rhs.is_none()
                    && self.version >= (6, 1)
                    && !matches!(kind, "KeyTransform" | "KeyTextTransform")
                {
                    self.json_none_warnings
                        .set(self.json_none_warnings.get() + 1);
                }
                // Reuse the ordinary comparisons, IN, and LIKE operators.
                return Ok(None);
            }
        };
        let direct = node
            .call_method0(intern!(py, "rhs_is_direct_value"))?
            .is_truthy()?;
        if name.starts_with("has_")
            && !direct
            && matches!(
                self.kind(rhs)?.as_str(),
                "KeyTransform" | "KeyTextTransform"
            )
        {
            // Django preprocesses the RHS source before folding its keys
            // onto the LHS. Preserve errors such as EmptyResultSet, but
            // discard the source SQL and bindings along with its column.
            let (source, mut right) = self.json_path(rhs)?;
            self.expr(&source)?;
            let last = right.pop().ok_or(Error::Unsupported)?;
            let mut sql = if right.is_empty() {
                self.lookup_lhs(lhs, kind)?
            } else {
                let (base, mut keys) = self.json_path(lhs)?;
                keys.extend(right);
                self.key_sql(&base, keys, false)?
            };
            sql.text.push_str(op);
            sql.bind(last);
            return Ok(Some(sql));
        }
        let mut sql = self.lookup_lhs(lhs, kind)?;
        sql.text.push_str(op);
        sql.append(self.lookup_rhs(node, rhs, direct)?);
        Ok(Some(sql))
    }
}
