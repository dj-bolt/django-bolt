//! PostgreSQL permits other columns of a managed table to be elided when
//! its primary key is grouped. HAVING may explicitly need those columns.

use super::{ordering::Ordering, select::Column, *};
use pyo3::types::PySet;

impl<'py> Compiler<'py> {
    pub(super) fn group_by(
        &self,
        columns: &[Column<'py>],
        extra_select: &[&Bound<'py, PyAny>],
        ordering: &Ordering<'py>,
        having: &Bound<'py, PyAny>,
    ) -> Result<Sql<'py>> {
        let py = self.py;
        let group = self.query.getattr(intern!(py, "group_by"))?;
        let refs = PySet::empty(py)?;
        let positions = PyDict::new(py);
        let mut expressions = Vec::new();
        if !group.is(true.into_pyobject(py)?) {
            for expr in group.try_iter()? {
                let mut expr = expr?;
                if expr.is_exact_instance_of::<PyString>() {
                    expr = self
                        .query
                        .call_method1(intern!(py, "resolve_ref"), (expr,))?;
                }
                if self.kind(&expr)? == "Ref" {
                    let name = expr.getattr(intern!(py, "refs"))?;
                    if refs.contains(&name)? {
                        continue;
                    }
                    refs.add(name)?;
                    expr = expr.getattr(intern!(py, "source"))?;
                }
                expressions.push(expr);
            }
        }
        let group_cols = |expr: &Bound<'py, PyAny>| {
            expr.call_method0(intern!(py, "get_group_by_cols"))?
                .extract::<Vec<Bound<'py, PyAny>>>()
        };
        for (index, col) in columns.iter().enumerate() {
            if let Some(name) = &col.alias {
                if !name.is_empty() {
                    positions.set_item(&col.expr, index + 1)?;
                }
                if refs.contains(name)? {
                    continue;
                }
            }
            expressions.extend(group_cols(&col.expr)?);
        }
        // DISTINCT adds hidden selections before grouping. These still
        // count when GROUP BY later suppresses the model's default ordering.
        for expr in extra_select {
            expressions.extend(group_cols(expr)?);
        }
        if !ordering.implicit {
            for item in &ordering.keys {
                if let Some(expr) = &item.expr {
                    expressions.extend(group_cols(expr)?);
                }
            }
        }
        let keep = if !having.is_none() {
            group_cols(having)?
        } else {
            Vec::new()
        };
        expressions.extend(keep.iter().cloned());
        let primary = PySet::empty(py)?;
        let aliases = PySet::empty(py)?;
        let features = self.connection.getattr(intern!(py, "features"))?;
        let collapse = features
            .getattr(intern!(py, "allows_group_by_selected_pks"))?
            .is_truthy()?;
        if collapse {
            for expr in &expressions {
                if let Some(field) = expr.getattr_opt(intern!(py, "target"))?
                    && field.getattr(intern!(py, "primary_key"))?.is_truthy()?
                    && features
                        .call_method1(
                            intern!(py, "allows_group_by_selected_pks_on_model"),
                            (field.getattr(intern!(py, "model"))?,),
                        )?
                        .is_truthy()?
                {
                    primary.add(expr)?;
                    aliases.add(expr.getattr(intern!(py, "alias"))?)?;
                }
            }
        }
        let allow_position = features
            .getattr(intern!(py, "allows_group_by_select_index"))?
            .is_truthy()?;
        let unique = self.worker_keys()?;
        let mut seen = Vec::<Sql<'py>>::new();
        let mut result = Sql::default();
        let mut checked = Vec::new();
        for expr in expressions {
            // Preserve Django's membership order. Even a failed set lookup
            // can hash a lazy parameter on the live worker pass.
            if collapse && !primary.contains(&expr)? {
                let mut retained = false;
                for item in &keep {
                    if item.is(&expr) || item.eq(&expr)? {
                        retained = true;
                        break;
                    }
                }
                if !retained
                    && let Some(alias) = expr.getattr_opt(intern!(py, "alias"))?
                    && aliases.contains(alias)?
                {
                    continue;
                }
            }
            let sql = match self.expr(&expr) {
                Err(Error::Empty | Error::Full) => continue,
                result => result?,
            };
            let position = if allow_position {
                positions.get_item(&expr)?
            } else {
                None
            };
            let sql = match position {
                Some(pos) => Sql::new(pos.extract::<usize>()?.to_string()),
                None if self.extensions && self.kind(&expr)? == "UserExpression" => {
                    self.user_format(&expr)?
                }
                None => {
                    self.validate_output(&expr, &mut checked)?;
                    sql
                }
            };
            if !sql.unique(unique.as_ref(), &seen)? {
                continue;
            }
            if !result.text.is_empty() {
                result.text.push_str(", ");
            }
            if unique.is_none() {
                seen.push(sql.clone());
            }
            result.append(sql);
        }
        Ok(result)
    }
}
