//! Compound SELECTs over Django's already resolved Query objects. Every
//! component gets its own cloned table aliases and positional parameters.

use super::select::Column;
use super::{Compiler, Error, Result, Sql};
use pyo3::exceptions::PyNotImplementedError;
use pyo3::intern;
use pyo3::prelude::*;
use pyo3::types::{PyBool, PyDict, PyString, PyTuple};

impl<'py> Compiler<'py> {
    /// String orderings normally resolve to F(name). Django supplies the
    /// same RawSQL expression to every operand for an extra selection.
    pub(super) fn combined_source(&self, name: &str) -> Result<Option<Bound<'py, PyAny>>> {
        let py = self.py;
        if let Some((alias, _)) = name.split_once("__") {
            let annotations = self.query.getattr(intern!(py, "annotations"))?;
            if !annotations.contains(name)? && annotations.contains(alias)? {
                return Err(PyNotImplementedError::new_err(
                    "Ordering combined queries by transforms is not implemented.",
                )
                .into());
            }
        }
        let extra = self.query.getattr(intern!(py, "extra"))?;
        if let Some(args) = extra.cast::<PyDict>()?.get_item(name)? {
            let raw = self.kinds.get_item("RawSQL")?.ok_or(Error::Unsupported)?;
            return Ok(Some(raw.call1(args.cast::<PyTuple>()?)?));
        }
        Ok(None)
    }

    /// An unresolved name on a compound query refers to the output alias
    /// of its column. If it is absent, resolve the original F() separately
    /// against each input model, just as Django does for a new annotation.
    pub(super) fn combined_order(
        &self,
        columns: &[Column<'py>],
        key: &Bound<'py, PyAny>,
        expr: &Bound<'py, PyAny>,
        extra: &mut usize,
    ) -> Result<Sql<'py>> {
        let py = self.py;
        let selected = self.query.getattr(intern!(py, "selected"))?;
        for col in columns {
            if !col.expr.eq(expr)? {
                continue;
            }
            let name = col.alias.as_deref().ok_or(Error::Unsupported)?;
            // References by annotation alias already took the ordinal
            // path. An equivalent expression is not the same reference.
            if !selected.is_none()
                && self
                    .query
                    .getattr(intern!(py, "annotation_select"))?
                    .contains(name)?
            {
                continue;
            }
            return Ok(Sql::new(self.quote(name)));
        }

        let source = if let Ok(key) = key.cast_exact::<PyString>() {
            let name = key.to_str()?;
            let reference = self.kinds.get_item("F")?.ok_or(Error::Unsupported)?;
            reference.call1((name.strip_prefix('-').unwrap_or(name),))?
        } else if self.kind(key)? == "OrderBy" {
            key.getattr(intern!(py, "expression"))?
        } else {
            key.clone()
        };
        *extra += 1;
        let index = self.query.getattr(intern!(py, "select"))?.len()?
            + if selected.is_none() { *extra } else { 1 };
        let alias = format!("__orderbycol{index}");
        let parts = self.query.getattr(intern!(py, "combined_queries"))?;
        for part in parts.cast_exact::<PyTuple>()? {
            if part
                .getattr(intern!(py, "has_select_fields"))?
                .is_truthy()?
            {
                let error = self
                    .kinds
                    .get_item(intern!(py, "DatabaseError"))?
                    .ok_or(Error::Unsupported)?;
                return Err(PyErr::from_value(
                    error.call1(("ORDER BY term does not match any column in the result set.",))?,
                )
                .into());
            }
            self.detach_tables(&part)?;
            part.call_method1(intern!(py, "add_annotation"), (&source, &alias))?;
        }
        if *extra == 1 && !selected.is_none() {
            // Query.clone() shares its selected dictionary. Copy it before
            // adding a key so a decline or a second compilation sees the
            // caller's original projection.
            let names = selected.cast_exact::<PyDict>()?.copy()?;
            self.query.setattr(intern!(py, "selected"), names)?;
        }
        if !selected.is_none() || self.version < (6, 1) {
            // Before 6.1 Django attempts this even without a selection.
            // Preserve Query.add_select_col's validation on the private copy.
            self.query
                .call_method1(intern!(py, "add_select_col"), (expr, &alias))?;
        }
        Ok(Sql::new(self.quote(&alias)))
    }

    /// Render only the body. The caller applies outer ordering and limits.
    pub(super) fn combined(&self) -> Result<Sql<'py>> {
        let py = self.py;
        let op = self.query.getattr(intern!(py, "combinator"))?;
        let op = op.cast_exact::<PyString>()?.to_str()?;
        let all = self
            .query
            .getattr(intern!(py, "combinator_all"))?
            .cast_exact::<PyBool>()?
            .is_true();
        let separator = match (op, all) {
            ("union", false) => " UNION ",
            ("union", true) => " UNION ALL ",
            ("intersection", false) => " INTERSECT ",
            ("difference", false) => " EXCEPT ",
            _ => return Err(Error::Unsupported),
        };
        // Share the live backend guard with the QuerySet builder. Reading
        // flags or operator tables directly can bind a user descriptor.
        let guard = self
            .kinds
            .get_item(intern!(py, "supports_combinations"))?
            .ok_or(Error::Unsupported)?;
        if !guard.call1((&self.connection,))?.is_truthy()? {
            return Err(Error::Unsupported);
        }
        let selected = self.query.getattr(intern!(py, "selected"))?;
        let parts = self
            .query
            .getattr(intern!(py, "combined_queries"))?
            .cast_into_exact::<PyTuple>()?;
        let mut sql = Sql::default();
        let mut count = 0;
        let mut empty = None;
        for query in parts.iter() {
            // Query.clone() already cloned every combined_queries branch.
            // Recursively cloning each remaining subtree here is quadratic.
            // A worker projection may be looking at the live Query instead.
            let part = self.child(&query, !self.extensions)?;
            // A projection attached after union() applies to operands
            // without their own selection. Explicit projections stay put.
            if !selected.is_none() && part.query.getattr(intern!(py, "selected"))?.is_none() {
                part.detach_tables(&part.query)?;
                part.query.call_method1(
                    intern!(py, "set_values"),
                    (selected.cast_exact::<PyDict>()?,),
                )?;
            }
            let body = match part.select_at(true, true) {
                Ok(statement) => statement,
                Err(Error::Empty) if op == "union" || (op == "difference" && count > 0) => {
                    empty = Some(part);
                    continue;
                }
                Err(err) => return Err(err),
            };
            if count > 0 {
                sql.text.push_str(separator);
            }
            // PostgreSQL supports ordering and slicing individual operands.
            // The parentheses also isolate the precedence of nested operators.
            sql.append(body.wrap());
            count += 1;
        }
        if count == 0 {
            return Err(Error::Empty);
        }
        if count == 1
            && op == "union"
            && self.query.getattr(intern!(py, "is_sliced"))?.is_truthy()?
        {
            // Retain an empty component so a slice on the remaining query
            // cannot collide with the outer LIMIT or change duplicate removal.
            let mut part = empty.ok_or(Error::Unsupported)?;
            part.elide_empty = false;
            sql.text.push_str(separator);
            sql.append(part.select_at(true, true)?.wrap());
        }
        Ok(sql)
    }
}
