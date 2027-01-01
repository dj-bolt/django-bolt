//! PostgreSQL applies a filter on a window result through a derived table.
//! Keep ordinary WHERE and HAVING clauses inside it, repeat ORDER BY on the
//! outside, and remove temporary columns before returning the result.

use super::ordering::Ordering;
use super::select::Column;
use super::*;

struct References<'py> {
    selected: Bound<'py, PyDict>,
    replacements: Bound<'py, PyDict>,
    lookup: Bound<'py, PyAny>,
    reference: Bound<'py, PyAny>,
    hidden: usize,
}

impl<'py> References<'py> {
    fn new(compiler: &Compiler<'py>, columns: &[Column<'py>]) -> Result<Self> {
        let py = compiler.py;
        let selected = PyDict::new(py);
        let mut serial = 0;
        for col in columns {
            if let Some(name) = &col.alias {
                selected.set_item(&col.expr, name)?;
            } else {
                serial += 1;
                selected.set_item(&col.expr, format!("col{serial}"))?;
            }
        }
        Ok(Self {
            selected,
            replacements: PyDict::new(py),
            lookup: compiler
                .kinds
                .get_item("Lookup")?
                .ok_or(Error::Unsupported)?,
            reference: compiler.kinds.get_item("Ref")?.ok_or(Error::Unsupported)?,
            hidden: 0,
        })
    }

    /// Django expressions implement structural equality. Reuse their own
    /// dictionary keys to deduplicate aliases, including equivalent windows.
    fn collect(
        &mut self,
        inner: &Compiler<'py>,
        mut pending: Vec<Bound<'py, PyAny>>,
    ) -> Result<()> {
        let py = inner.py;
        while let Some(expr) = pending.pop() {
            if self.replacements.contains(&expr)? {
                continue;
            }
            let alias = if let Some(alias) = self.selected.get_item(&expr)? {
                alias
            } else if expr.is_instance(&self.lookup)? || expr.is_instance(&self.reference)? {
                if expr.is_instance(&self.reference)?
                    && self
                        .selected
                        .values()
                        .contains(expr.getattr(intern!(py, "refs"))?)?
                {
                    continue;
                }
                let sources = expr.call_method0(intern!(py, "get_source_expressions"))?;
                pending.extend(sources.extract::<Vec<Bound<'py, PyAny>>>()?);
                continue;
            } else {
                let alias = format!("qual{}", self.hidden);
                self.hidden += 1;
                inner
                    .query
                    .call_method1(intern!(py, "add_annotation"), (&expr, &alias))?;
                PyString::new(py, &alias).into_any()
            };
            self.replacements
                .set_item(&expr, self.reference.call1((alias, &expr))?)?;
        }
        Ok(())
    }

    fn replace(&self, expr: &Bound<'py, PyAny>) -> Result<Bound<'py, PyAny>> {
        Ok(expr.call_method1(
            intern!(expr.py(), "replace_expressions"),
            (&self.replacements,),
        )?)
    }
}

impl<'py> Compiler<'py> {
    pub(super) fn qualify(
        &self,
        columns: &[Column<'py>],
        clauses: &Bound<'py, PyTuple>,
        ordering: &mut Ordering<'py>,
    ) -> Result<(Sql<'py>, Bound<'py, PyTuple>)> {
        let py = self.py;
        let inner = self.nested(&self.query)?;
        inner.query.setattr(intern!(py, "subquery"), true)?;
        // Query.clone() shares the selection dictionary. Hidden annotations
        // must never change the caller's projection, even on a later decline.
        let selected = inner.query.getattr(intern!(py, "selected"))?;
        if !selected.is_none() {
            inner.query.setattr(
                intern!(py, "selected"),
                selected.cast_exact::<PyDict>()?.copy()?,
            )?;
        }
        let parts = PyList::empty(py);
        for i in 0..2 {
            let clause = clauses.get_item(i)?;
            if clause.is_truthy()? {
                parts.append(clause)?;
            }
        }
        let node = inner.query.getattr(intern!(py, "where"))?.get_type();
        inner
            .query
            .setattr(intern!(py, "where"), node.call1((parts,))?)?;

        let mut refs = References::new(self, columns)?;
        let condition = clauses.get_item(2)?;
        let leaves = condition.call_method0(intern!(py, "leaves"))?;
        refs.collect(&inner, leaves.try_iter()?.collect::<PyResult<Vec<_>>>()?)?;
        let condition = refs.replace(&condition)?;

        // Positional references remain valid after masking. Every other
        // ordering term must refer to a column of the inner SELECT.
        for key in &mut ordering.keys {
            if key.reference {
                continue;
            }
            let source = key.expr.as_ref().ok_or(Error::Unsupported)?;
            refs.collect(&inner, vec![source.clone()])?;
            key.value = self.expr(&refs.replace(source)?)?;
        }

        let mut sql = Sql::default();
        if refs.hidden != 0 {
            sql.text.push_str("SELECT ");
            for (i, (_, alias)) in refs.selected.iter().enumerate() {
                if i != 0 {
                    sql.text.push_str(", ");
                }
                sql.text
                    .push_str(&self.quote(alias.cast_exact::<PyString>()?.to_str()?));
            }
            sql.text.push_str(" FROM ( ");
        }
        sql.text.push_str("SELECT * FROM ( ");
        sql.append(inner.select_at(true, false)?);
        sql.text.push_str(" ) \"qualify\" WHERE ");
        sql.append(self.expr(&condition)?);
        if refs.hidden != 0 {
            sql.text.push_str(" ) \"qualify_mask\"");
        }
        let clauses = PyTuple::new(py, [clauses.get_item(0)?, clauses.get_item(1)?, condition])?;
        Ok((sql, clauses))
    }
}
