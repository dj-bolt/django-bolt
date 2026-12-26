//! Compile a resolved SELECT and its Django-compatible result layout.
//! Collect all metadata locally so a decline cannot publish partial state.

use super::*;

mod aliases;
mod locks;
mod metadata;
mod projection;
use pyo3::types::PyInt;

enum PairFormat {
    Expression,
    Literal,
    Value,
}

pub(super) struct Column<'py> {
    pair: PairFormat,
    pub expr: Bound<'py, PyAny>,
    pub sql: Sql<'py>,
    pub alias: Option<String>,
}

struct Layout<'py> {
    columns: Vec<Column<'py>>,
    info: Bound<'py, PyAny>,
    annotations: Bound<'py, PyDict>,
}

impl<'py> Compiler<'py> {
    // PostgreSQL leaves the text of a selected expression unchanged, but
    // BaseExpression.select_format still resolves its output_field. This is
    // where Django raises FieldError for ambiguous type combinations.
    pub(super) fn validate_output(
        &self,
        expr: &Bound<'py, PyAny>,
        checked: &mut Vec<usize>,
    ) -> Result<()> {
        let py = self.py;
        let fixed = self
            .kinds
            .get_item(intern!(py, "fixed_select"))?
            .ok_or(Error::Unsupported)?;
        if expr.is_instance(&fixed)? {
            return Ok(());
        }
        self.validate_field(expr, checked)
    }

    fn validate_field(&self, expr: &Bound<'py, PyAny>, checked: &mut Vec<usize>) -> Result<()> {
        let py = self.py;
        let field = expr.getattr(intern!(py, "output_field"))?;
        let cls = field.get_type();
        let key = cls.as_ptr() as usize;
        if !checked.contains(&key) {
            let formats = self
                .kinds
                .get_item(intern!(py, "field_formats"))?
                .ok_or(Error::Unsupported)?;
            if let Some(guard) = formats.cast_exact::<PyDict>()?.get_item(cls)? {
                if !guard.call_method0(intern!(py, "unchanged"))?.is_truthy()? {
                    return Err(Error::Unsupported);
                }
                // The guard registry owns these class objects for the lifetime
                // of the statement. Repeated column types need only one check.
                checked.push(key);
            }
        }
        Ok(())
    }

    fn column(
        &self,
        expr: &Bound<'py, PyAny>,
        checked: &mut Vec<usize>,
    ) -> Result<(Sql<'py>, PairFormat)> {
        let mut forwarded = None;
        let capture = (self.version < (6, 1)).then_some(&mut forwarded);
        match self.expr_forwarding(expr, capture) {
            Err(Error::Empty) => {
                let Some(value) = expr.getattr_opt(intern!(self.py, "empty_result_set_value"))?
                else {
                    return Ok((Sql::new("0"), PairFormat::Literal));
                };
                if value.is(self.py.NotImplemented()) {
                    return Ok((Sql::new("0"), PairFormat::Literal));
                }
                Ok((self.constant(&value)?, PairFormat::Value))
            }
            Err(Error::Full) => {
                let value = true.into_pyobject(self.py)?.to_owned().into_any();
                Ok((Sql::parameter(value), PairFormat::Value))
            }
            Ok(_) if self.extensions && self.kind(expr)? == "UserExpression" => {
                Ok((self.user_format(expr)?, PairFormat::Expression))
            }
            Ok(sql) => {
                self.validate_output(expr, checked)?;
                if self.extensions
                    && self.kind(expr)? == "ExpressionWrapper"
                    && let Some(plan) = &self.projections
                {
                    plan.call_method1(intern!(self.py, "forward"), (expr,))?;
                }
                let pair = match forwarded {
                    Some(true) => PairFormat::Literal,
                    Some(false) => PairFormat::Value,
                    None => PairFormat::Expression,
                };
                Ok((sql, pair))
            }
            Err(other) => Err(other),
        }
    }

    pub(super) fn membership_columns(&self) -> Result<Vec<Bound<'py, PyAny>>> {
        let mut selected = Vec::new();
        for column in self.layout(false)?.columns {
            if self.kind(&column.expr)? == "ColPairs" {
                selected.extend(
                    column
                        .expr
                        .call_method0(intern!(self.py, "get_cols"))?
                        .extract::<Vec<_>>()?,
                );
            } else {
                selected.push(column.expr);
            }
        }
        Ok(selected)
    }

    fn layout(&self, with_aliases: bool) -> Result<Layout<'py>> {
        let py = self.py;
        let q = &self.query;
        let mask = q.call_method0(intern!(py, "get_select_mask"))?;
        let cols = if q.getattr(intern!(py, "default_cols"))?.is_truthy()? {
            self.default_columns(&mask)?
        } else {
            q.getattr(intern!(py, "select"))?.extract::<Vec<_>>()?
        };
        let selected = q.getattr(intern!(py, "selected"))?;
        let mut fields = Vec::with_capacity(cols.len());
        let mut selections = Vec::with_capacity(cols.len());
        if selected.is_none() {
            let extra = q.getattr(intern!(py, "extra_select"))?;
            for (alias, args) in extra.cast::<PyDict>()? {
                let raw = self.kinds.get_item("RawSQL")?.ok_or(Error::Unsupported)?;
                selections.push((raw.call1(args.cast::<PyTuple>()?)?, Some(alias.extract()?)));
            }
            fields.extend(selections.len()..selections.len() + cols.len());
            selections.extend(cols.into_iter().map(|col| (col, None)));
            let annotations = q.getattr(intern!(py, "annotation_select"))?;
            for (alias, expr) in annotations.cast::<PyDict>()? {
                selections.push((expr, Some(alias.extract()?)));
            }
        } else {
            let annotations = q.getattr(intern!(py, "annotations"))?;
            for (name, source) in selected.cast::<PyDict>()? {
                let expr = if source.is_exact_instance_of::<PyString>() {
                    annotations.get_item(source)?
                } else if source.is_exact_instance_of::<PyInt>() {
                    fields.push(selections.len());
                    cols.get(source.extract::<usize>()?)
                        .ok_or(Error::Unsupported)?
                        .clone()
                } else {
                    source
                };
                let alias = if self.kind(&expr)? == "ColPairs" {
                    None
                } else {
                    Some(name.extract()?)
                };
                selections.push((expr, alias));
            }
        }
        let annotations = PyDict::new(py);
        let info = if fields.is_empty() {
            py.None().into_bound(py)
        } else {
            let info = PyDict::new(py);
            info.set_item(intern!(py, "model"), q.getattr(intern!(py, "model"))?)?;
            info.set_item(intern!(py, "select_fields"), fields)?;
            if q.getattr(intern!(py, "select_related"))?.is_truthy()? {
                self.related(&mask, &mut selections, &info)?;
            }
            info.into_any()
        };
        let mut columns = Vec::with_capacity(selections.len());
        let mut serial = 0;
        let mut checked = Vec::new();
        // Base and joined fields usually return the exact same expression
        // class. Keep subclasses and live worker hooks on the general path.
        let col_type = if self.extensions {
            None
        } else {
            self.kinds.get_item(intern!(py, "Col"))?
        };
        for (expr, mut alias) in selections {
            if let Some(name) = &alias {
                // Django retains an empty alias in compiler.select, without
                // emitting AS or adding it to the model annotation map.
                if !name.is_empty() {
                    annotations.set_item(name, columns.len())?;
                }
            } else if with_aliases {
                serial += 1;
                alias = Some(format!("col{serial}"));
            }
            let (sql, pair) = if col_type.as_ref().is_some_and(|cls| expr.get_type().is(cls)) {
                let sql = {
                    let _frame = self.enter()?;
                    self.col_sql(&expr)?
                };
                self.validate_field(&expr, &mut checked)?;
                (sql, PairFormat::Expression)
            } else {
                self.column(&expr, &mut checked)?
            };
            columns.push(Column {
                expr,
                alias,
                sql,
                pair,
            });
        }
        Ok(Layout {
            columns,
            info,
            annotations,
        })
    }

    fn apply_columns(&self, layout: &Layout<'py>) -> Result<()> {
        let py = self.py;
        let c = &self.compiler;
        let select = PyList::empty(py);
        let formats = self
            .kinds
            .get_item(intern!(py, "select_params"))?
            .ok_or(Error::Unsupported)?;
        let formats = formats.cast_exact::<PyDict>()?;
        for col in &layout.columns {
            let pair = self.selection_pair(formats, col)?;
            let pair = if let Some(plan) = &self.projections {
                plan.call_method1(intern!(py, "pair"), (&col.expr, pair))?
            } else {
                pair.into_any()
            };
            select.append((&col.expr, pair, &col.alias))?;
        }
        c.setattr(intern!(py, "select"), select)?;
        c.setattr(intern!(py, "klass_info"), &layout.info)?;
        c.setattr(intern!(py, "annotation_col_map"), &layout.annotations)?;
        c.setattr(intern!(py, "col_count"), layout.columns.len())?;
        Ok(())
    }

    fn apply_layout(
        &self,
        layout: &Layout<'py>,
        hidden: bool,
        clauses: &Bound<'py, PyTuple>,
    ) -> Result<()> {
        if self.depth != 0 && !self.extensions {
            return Ok(());
        }
        let py = self.py;
        let c = &self.compiler;
        if self.projections.is_none() {
            self.apply_columns(layout)?;
        }
        c.setattr(intern!(py, "has_extra_select"), hidden)?;
        let original_where = if self.extensions {
            c.getattr(intern!(py, "query"))?
                .getattr(intern!(py, "where"))?
        } else {
            clauses.get_item(0)?
        };
        c.setattr(intern!(py, "where"), original_where)?;
        c.setattr(intern!(py, "having"), clauses.get_item(1)?)?;
        c.setattr(intern!(py, "qualify"), clauses.get_item(2)?)?;
        self.retain_aliases()?;
        Ok(())
    }

    fn condition_sql(
        &self,
        sql: &mut Sql<'py>,
        keyword: &str,
        clause: &Bound<'py, PyAny>,
    ) -> Result<()> {
        if !clause.is_none() {
            match self.expr(clause) {
                Err(Error::Full) => (),
                Err(Error::Empty) if !self.elide_empty => {
                    sql.text.push_str(keyword);
                    sql.text.push_str("0 = 1");
                }
                result => {
                    let expr = result?;
                    if !expr.text.is_empty() {
                        sql.text.push_str(keyword);
                        sql.append(expr);
                    }
                }
            }
        }
        Ok(())
    }

    // DISTINCT ON resolves names as field paths, even when a hidden
    // alias with the same name exists. Only selected annotations can be
    // referenced by alias, unlike values() aliases and masked annotations.
    fn distinct_on(&self, sql: &mut Sql<'py>, names: &Bound<'py, PyAny>) -> Result<()> {
        let py = self.py;
        let q = &self.query;
        let meta = q.call_method0(intern!(py, "get_meta"))?;
        let annotations = q.getattr(intern!(py, "annotation_select"))?;
        let mut separator = "ON (";
        for name in names.try_iter()? {
            let name = name?.extract::<String>()?;
            let parts = PyList::new(py, name.split("__").collect::<Vec<_>>())?;
            let base = q.call_method0(intern!(py, "get_initial_alias"))?;
            let info = q.call_method1(intern!(py, "setup_joins"), (parts, &meta, base))?;
            let trimmed = q.call_method1(
                intern!(py, "trim_joins"),
                (
                    info.getattr(intern!(py, "targets"))?,
                    info.getattr(intern!(py, "joins"))?,
                    info.getattr(intern!(py, "path"))?,
                ),
            )?;
            let alias = trimmed.get_item(1)?;
            let transform = info.getattr(intern!(py, "transform_function"))?;
            for target in trimmed.get_item(0)?.try_iter()? {
                let target = target?;
                sql.text.push_str(separator);
                separator = ", ";
                if annotations.contains(&name)? {
                    Self::quote_into(&mut sql.text, &name);
                } else {
                    sql.append(self.expr(&transform.call1((target, &alias))?)?);
                }
            }
        }
        sql.text.push_str(") ");
        Ok(())
    }

    pub(super) fn select_at(&self, with_aliases: bool, limits: bool) -> Result<Sql<'py>> {
        let _frame = self.enter()?;
        let py = self.py;
        let q = &self.query;
        self.detach_tables(&self.query)?;
        let lock = q.getattr(intern!(py, "select_for_update"))?.is_truthy()?;
        if lock && self.transaction.is_none() {
            return Err(Error::Unsupported);
        }
        let counts = q.getattr(intern!(py, "alias_refcount"))?;
        if !q.getattr(intern!(py, "model"))?.is_none()
            && !counts
                .cast::<PyDict>()?
                .iter()
                .any(|(_, n)| n.is_truthy().unwrap_or(false))
        {
            q.call_method0(intern!(py, "get_initial_alias"))?;
        }
        let combined = q.getattr(intern!(py, "combinator"))?.is_truthy()?;
        let layout = self.layout(with_aliases || combined)?;
        let result = self.select_body(&layout, combined, lock, limits);
        // EmptyResultSet still returns an iterator to ModelIterable. It needs
        // the original column layout, including aliases for combined queries.
        // Never recompile the projection (or run a hook twice) for an empty set.
        if matches!(result, Err(Error::Empty))
            && self.depth == 0
            && self.projections.is_none()
            && (!self.extensions || self.compiler.getattr(intern!(py, "select"))?.is_none())
        {
            self.apply_columns(&layout)?;
            self.retain_aliases()?;
        }
        result
    }

    fn select_body(
        &self,
        layout: &Layout<'py>,
        combined: bool,
        lock: bool,
        limits: bool,
    ) -> Result<Sql<'py>> {
        let py = self.py;
        let q = &self.query;
        if self.projections.is_some() {
            // A transform used by ORDER BY sees Django's completed selections.
            self.apply_columns(layout)?;
        }
        let mut ordering = self.ordering(&layout.columns)?;
        let mut where_node = q.getattr(intern!(py, "where"))?;
        if let Some(plan) = &self.projections
            && q.is(&self.compiler.getattr(intern!(py, "query"))?)
        {
            where_node = plan.call_method1(intern!(py, "live_where"), (where_node,))?;
        }
        let kwargs = PyDict::new(py);
        let grouped = !q.getattr(intern!(py, "group_by"))?.is_none();
        kwargs.set_item(intern!(py, "must_group_by"), grouped)?;
        let clauses =
            where_node.call_method(intern!(py, "split_having_qualify"), (), Some(&kwargs))?;
        let mut clauses = clauses.cast_into::<PyTuple>()?;
        let mut sql;
        let mut trailing_lock = None;
        let mut restrictions = Vec::new();
        let mut hidden = false;
        let qualified = clauses.get_item(2)?.is_truthy()?;
        let projected = |value: &Sql<'py>| value.listed(layout.columns.iter().map(|c| &c.sql));
        if (combined || qualified)
            && q.getattr(intern!(py, "distinct"))?.is_truthy()?
            && !q.getattr(intern!(py, "distinct_fields"))?.is_truthy()?
        {
            // Django compares every ordering column. Equality on a parameter
            // supplied by a worker expression can raise an application error.
            for item in &ordering.keys {
                if !item.reference && !projected(&item.value)? {
                    hidden = true;
                }
            }
        }
        if combined {
            sql = self.combined()?;
        } else if qualified {
            (sql, clauses) = self.qualify(&layout.columns, &clauses, &mut ordering)?;
        } else {
            // The projection is already rendered. Leave room for a short
            // FROM and WHERE without repeatedly growing the statement.
            let projection_len = layout
                .columns
                .iter()
                .map(|col| {
                    col.sql.text.len() + 2 + col.alias.as_ref().map_or(0, |alias| alias.len() + 6)
                })
                .sum::<usize>();
            sql = Sql::new(String::with_capacity(projection_len + 64));
            sql.text.push_str("SELECT ");
            let distinct = q.getattr(intern!(py, "distinct"))?.is_truthy()?;
            let distinct_fields = q.getattr(intern!(py, "distinct_fields"))?;
            let on = distinct_fields.is_truthy()?;
            if distinct {
                sql.text.push_str("DISTINCT ");
                if on {
                    self.distinct_on(&mut sql, &distinct_fields)?;
                }
            }
            for (i, col) in layout.columns.iter().enumerate() {
                if i != 0 {
                    sql.text.push_str(", ");
                }
                sql.append_ref(&col.sql);
                if let Some(alias) = &col.alias
                    && !alias.is_empty()
                {
                    sql.text.push_str(" AS ");
                    Self::quote_into(&mut sql.text, alias);
                }
            }
            let mut extra_select = Vec::new();
            if distinct && !on {
                for item in &ordering.keys {
                    if item.reference || projected(&item.value)? {
                        continue;
                    }
                    hidden = true;
                    if grouped && let Some(expr) = &item.expr {
                        extra_select.push(expr);
                    }
                    sql.text.push_str(", ");
                    sql.append_ref(&item.value);
                }
            }
            self.append_from(&mut sql, &mut restrictions)?;
            let after_from = sql.text.len();
            if self.extensions && restrictions.is_empty() {
                // Application lookup hooks see Django's normal column metadata
                // and aliases. Join hooks and their layout are deferred together.
                self.apply_layout(layout, hidden, &clauses)?;
            }
            if let Err(err) = self.condition_sql(&mut sql, " WHERE ", &clauses.get_item(0)?) {
                // Django builds JOINs before compiling the WHERE clause. A
                // terminal error or an empty result still runs those hooks.
                if !restrictions.is_empty() && matches!(err, Error::Empty | Error::Python(_)) {
                    self.apply_layout(layout, hidden, &clauses)?;
                    self.finish_restrictions(&mut sql, restrictions)?;
                }
                return Err(err);
            }
            let having = clauses.get_item(1)?;
            if grouped {
                let group = self.group_by(&layout.columns, &extra_select, &ordering, &having)?;
                if !group.text.is_empty() {
                    if on {
                        return Err(pyo3::exceptions::PyNotImplementedError::new_err(
                            "annotate() + distinct(fields) is not implemented.",
                        )
                        .into());
                    }
                    sql.text.push_str(" GROUP BY ");
                    sql.append(group);
                    if ordering.implicit {
                        ordering.keys.clear();
                    }
                }
            }
            self.condition_sql(&mut sql, " HAVING ", &having)?;
            if lock {
                let (clause, early) = self.lock(layout)?;
                if early {
                    sql.text.insert_str(after_from, &clause);
                } else {
                    trailing_lock = Some(clause);
                }
            }
        }
        let explain = q.getattr(intern!(py, "explain_info"))?;
        if !explain.is_none() {
            // Backend-specific option validation is also responsible for
            // rejecting unsupported formats, before any SQL is submitted.
            let options = explain.getattr(intern!(py, "options"))?;
            let prefix = self.connection.getattr(intern!(py, "ops"))?.call_method(
                intern!(py, "explain_query_prefix"),
                (explain.getattr(intern!(py, "format"))?,),
                Some(options.cast::<PyDict>()?),
            )?;
            sql.text.insert(0, ' ');
            sql.text.insert_str(0, prefix.cast::<PyString>()?.to_str()?);
        }
        for (i, item) in ordering.keys.into_iter().enumerate() {
            sql.text.push_str(if i == 0 { " ORDER BY " } else { ", " });
            sql.append(item.value);
            sql.text.push_str(item.suffix);
        }
        if limits {
            let start = q.getattr(intern!(py, "low_mark"))?.extract::<usize>()?;
            if let Some(stop) = q
                .getattr(intern!(py, "high_mark"))?
                .extract::<Option<usize>>()?
            {
                write!(
                    sql.text,
                    " LIMIT {}",
                    stop.checked_sub(start).ok_or(Error::Unsupported)?
                )
                .unwrap();
            }
            if start > 0 {
                write!(sql.text, " OFFSET {start}").unwrap();
            }
        }
        if let Some(clause) = trailing_lock {
            sql.text.push_str(&clause);
        }
        if hidden && q.getattr(intern!(py, "subquery"))?.is_truthy()? {
            sql = self.visible_subquery(layout, sql)?;
        }
        if !self.extensions || !restrictions.is_empty() {
            self.apply_layout(layout, hidden, &clauses)?;
        }
        if !restrictions.is_empty() {
            self.finish_restrictions(&mut sql, restrictions)?;
        }
        Ok(sql)
    }

    pub(super) fn summary(&self) -> Result<Sql<'py>> {
        let py = self.py;
        let annotations = self.query.getattr(intern!(py, "annotation_select"))?;
        let inner = self.query.getattr(intern!(py, "inner_query"))?;
        let mut sql = Sql::new("SELECT ");
        let mut checked = Vec::new();
        for (index, (_, annotation)) in annotations.cast::<PyDict>()?.iter().enumerate() {
            if index != 0 {
                sql.text.push_str(", ");
            }
            let part = self.expr(&annotation)?;
            if self.extensions && self.kind(&annotation)? == "UserExpression" {
                sql.append(self.user_format(&annotation)?);
            } else {
                self.validate_output(&annotation, &mut checked)?;
                sql.append(part);
            }
        }
        sql.text.push_str(" FROM (");
        let child = self.nested(&inner)?;
        if self.extensions
            && let Some(plan) = inner.getattr_opt(intern!(py, "_bolt_projections"))?
        {
            sql.append(self.worker_inner(child, &plan)?);
        } else {
            sql.append(child.select_at(true, true)?);
        }
        sql.text.push_str(") subquery");
        if self.depth == 0 {
            self.compiler
                .setattr(intern!(py, "col_count"), annotations.len()?)?;
        }
        Ok(sql)
    }

    pub(super) fn subselect(&self, kind: &str, node: &Bound<'py, PyAny>) -> Result<Sql<'py>> {
        let py = self.py;
        let (prefix, template) = match kind {
            "Query" => ("(", None),
            "Exists" => ("EXISTS(", Some("EXISTS(%(subquery)s)")),
            "PostgresArraySubquery" => ("ARRAY(", Some("ARRAY(%(subquery)s)")),
            _ => ("(", Some("(%(subquery)s)")),
        };
        let (query, context) = if let Some(template) = template {
            (
                node.getattr(intern!(py, "query"))?,
                self.expression_template(node, template)?,
            )
        } else {
            (node.clone(), None)
        };
        let mut child = self.nested(&query)?;
        if self.extensions
            && let Some(original) = query.getattr_opt(intern!(self.py, "_bolt_predicate_origin"))?
        {
            // A hook inside a subquery sees that query's own compiler, aliases
            // and selection. The outer preview already checked its SQL shape.
            let kwargs = PyDict::new(self.py);
            kwargs.set_item(intern!(self.py, "connection"), &self.connection)?;
            child.compiler =
                original.call_method(intern!(self.py, "get_compiler"), (), Some(&kwargs))?;
            if self.kind(&child.compiler)? != "SQLCompiler" {
                return Err(Error::Unsupported);
            }
            child.elide_empty = true;
            child.extensions = true;
            child.projections = query.getattr_opt(intern!(self.py, "_bolt_projections"))?;
        }
        let mut body = match child.select_at(false, true) {
            Err(Error::Empty) if kind == "Exists" => {
                return Ok(Sql::parameter(
                    false.into_pyobject(py)?.to_owned().into_any(),
                ));
            }
            result => result?,
        };
        if let Some(context) = context {
            context.data.set_item(intern!(py, "subquery"), &body.text)?;
            body.text = context.render()?;
        } else {
            body.text.insert_str(0, prefix);
            body.text.push(')');
        }
        Ok(body)
    }
}
