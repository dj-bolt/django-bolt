//! Resolve named ordering paths before trimming their joins. A bare relation
//! can expand to its target's Meta.ordering, including nested and reverse
//! paths. The column alone loses this information for a many-to-many join.

use super::*;
use pyo3::types::PySet;

impl<'py> Compiler<'py> {
    pub(super) fn path_order(
        &self,
        name: &str,
        descending: bool,
        output: &mut Ordering<'py>,
    ) -> Result<bool> {
        let py = self.py;
        let annotations = self.query.getattr(intern!(py, "annotations"))?;
        if annotations.contains(name)?
            || (name.contains("__")
                && annotations.contains(name.split("__").next().unwrap_or(name))?)
        {
            return Ok(false);
        }
        let opts = self.query.call_method0(intern!(py, "get_meta"))?;
        if opts.is_none() {
            return Ok(false);
        }
        let alias = self.query.call_method0(intern!(py, "get_initial_alias"))?;
        Paths {
            compiler: self,
            output,
            seen: None,
        }
        .resolve(name, descending, &opts, &alias, "")?;
        Ok(true)
    }
}

struct Paths<'a, 'py> {
    compiler: &'a Compiler<'py>,
    output: &'a mut Ordering<'py>,
    seen: Option<Bound<'py, PySet>>,
}

impl<'py> Paths<'_, 'py> {
    fn resolve(
        &mut self,
        name: &str,
        descending: bool,
        opts: &Bound<'py, PyAny>,
        alias: &Bound<'py, PyAny>,
        prefix: &str,
    ) -> Result<()> {
        let py = self.compiler.py;
        let query = &self.compiler.query;
        let parts = PyList::new(py, name.split("__").collect::<Vec<_>>())?;
        let join = query.call_method1(intern!(py, "setup_joins"), (&parts, opts, alias))?;
        let field = join.getattr(intern!(py, "final_field"))?;
        let joins = join.getattr(intern!(py, "joins"))?;
        let transform = join.getattr(intern!(py, "transform_function"))?;
        let target = join.getattr(intern!(py, "opts"))?;
        if name != "pk"
            && field.getattr(intern!(py, "is_relation"))?.is_truthy()?
            && !field
                .getattr_opt(intern!(py, "attname"))?
                .map(|v| v.eq(name.rsplit("__").next().unwrap_or(name)))
                .transpose()?
                .unwrap_or(false)
            && !transform
                .getattr_opt(intern!(py, "has_transforms"))?
                .map(|v| v.is_truthy())
                .transpose()?
                .unwrap_or(false)
            && target.getattr(intern!(py, "ordering"))?.is_truthy()?
        {
            self.check_path(&joins)?;
            // Django shares seen paths across sibling ordering keys. Bound
            // the actual recursion, independent of the number of siblings.
            let _frame = self.compiler.enter()?;
            let alias = joins.get_item(-1)?;
            let prefix = format!("{prefix}{name}__");
            for item in target.getattr(intern!(py, "ordering"))?.try_iter()? {
                let item = item?;
                if let Ok(text) = item.cast_exact::<PyString>() {
                    let term = text.to_str()?;
                    let reversed = descending ^ term.starts_with('-');
                    self.resolve(
                        term.strip_prefix('-').unwrap_or(term),
                        reversed,
                        &target,
                        &alias,
                        &prefix,
                    )?;
                } else {
                    // An explicit OrderBy carries its own direction. Other
                    // expressions inherit the direction of the parent key.
                    let order = if self.compiler.kind(&item)? == "OrderBy" {
                        item
                    } else if descending {
                        item.call_method0(intern!(py, "desc"))?
                    } else {
                        item.call_method0(intern!(py, "asc"))?
                    };
                    let suffix = self.compiler.order_suffix(&order, false)?;
                    let expr = order
                        .call_method1(intern!(py, "prefix_references"), (&prefix,))?
                        .getattr(intern!(py, "expression"))?
                        .call_method1(intern!(py, "resolve_expression"), (query,))?;
                    self.push(expr, suffix)?;
                }
            }
        } else {
            let trimmed = query.call_method1(
                intern!(py, "trim_joins"),
                (
                    join.getattr(intern!(py, "targets"))?,
                    &joins,
                    join.getattr(intern!(py, "path"))?,
                ),
            )?;
            let alias = trimmed.get_item(1)?;
            for target in trimmed.get_item(0)?.try_iter()? {
                let mut expr = transform.call1((target?, &alias))?;
                if self.compiler.extensions && self.compiler.kind(&expr)? == "UserExpression" {
                    expr = expr.call_method1(intern!(py, "resolve_expression"), (query,))?;
                }
                self.push(expr, direction(descending))?;
            }
        }
        Ok(())
    }

    fn push(&mut self, expr: Bound<'py, PyAny>, suffix: &'static str) -> Result<()> {
        self.compiler.order_expression(self.output, expr, suffix)
    }

    fn check_path(&mut self, joins: &Bound<'py, PyAny>) -> Result<()> {
        let py = self.compiler.py;
        let aliases = self.compiler.query.getattr(intern!(py, "alias_map"))?;
        let mut fields = Vec::with_capacity(joins.len()?);
        for name in joins.try_iter()? {
            fields.push(
                aliases
                    .get_item(name?)?
                    .getattr_opt(intern!(py, "join_cols"))?,
            );
        }
        let identity = PyTuple::new(py, fields)?;
        if self.seen.is_none() {
            self.seen = Some(PySet::empty(py)?);
        }
        let seen = self.seen.as_ref().ok_or(Error::Unsupported)?;
        if seen.contains(&identity)? {
            let error = self
                .compiler
                .kinds
                .get_item(intern!(py, "FieldError"))?
                .ok_or(Error::Unsupported)?;
            return Err(
                PyErr::from_value(error.call1(("Infinite loop caused by ordering.",))?).into(),
            );
        }
        seen.add(identity)?;
        Ok(())
    }
}

fn direction(descending: bool) -> &'static str {
    if descending { " DESC" } else { " ASC" }
}
