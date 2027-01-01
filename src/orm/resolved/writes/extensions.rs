//! Django worker field adapters for literal writes. Validate every structural
//! part before the first callback. After that point a hook error must propagate
//! to the caller, never signal an unsupported statement and replay the write.

use super::*;

struct Column<'py> {
    name: String,
    field: Bound<'py, PyAny>,
}

enum Parameters<'py> {
    One(Bound<'py, PyAny>),
    Many(Bound<'py, PyAny>),
}

impl<'py> Compiler<'py> {
    fn prepared_fragment(fragment: Result<String>) -> PyResult<String> {
        match fragment {
            Ok(sql) => Ok(sql),
            Err(Error::Python(error)) => Err(error),
            Err(_) => Err(pyo3::exceptions::PyValueError::new_err(
                "A field hook introduced an unsupported write target.",
            )),
        }
    }

    fn worker_suffix(&self, sql: &mut Sql<'py>, table: &str, insert: bool) -> PyResult<()> {
        if !insert && self.version < (6, 0) {
            return Ok(());
        }
        // The initial checks used a private copy. Django looks up these
        // options on the actual compiler only after all placeholders ran.
        let adapters = self.query.getattr(intern!(self.py, "_bolt_adapters"))?;
        let query =
            adapters.call_method1(intern!(self.py, "suffix"), (&self.compiler, &self.query))?;
        let live = Self {
            query,
            ..self.clone()
        };
        if insert {
            sql.text
                .push_str(&Self::prepared_fragment(live.conflict_sql())?);
        }
        let returning = Self::prepared_fragment(live.returning(table))?;
        self.append_returning(sql, &returning)
    }

    fn preview_value(&self) -> Self {
        Self {
            preview_values: true,
            ..self.clone()
        }
    }

    // Once field hooks have started, a decline would replay application
    // code. Preserve SQL expression errors at their original position.
    fn live_expression(&self, result: Result<Sql<'py>>) -> PyResult<Sql<'py>> {
        match PreparedValue::expression(result, &self.kinds) {
            Ok(PreparedValue::Expression(sql)) => sql,
            Err(Error::Python(err)) => Err(err),
            _ => Err(pyo3::exceptions::PyValueError::new_err(
                "A field hook changed a write expression to an unsupported form.",
            )),
        }
    }

    fn worker_assignment(
        &self,
        field: &Bound<'py, PyAny>,
        mut value: Bound<'py, PyAny>,
        unresolved: bool,
    ) -> Result<Sql<'py>> {
        if unresolved {
            value = self.resolve_assignment(&value, &self.assignment_target()?)?;
        }
        let kind = self.kind(&value)?;
        if let Some(error) = self.assignment_error(field, &value, &kind)? {
            return Err(error.into());
        }
        if !self.preview_values {
            // Typed JSON NULL is a binding even though the input was an
            // expression. Other stock fields preserve the expression.
            let prepared = field.call_method1(
                intern!(self.py, "get_db_prep_save"),
                (&value, &self.connection),
            )?;
            if !prepared.is(&value) {
                if prepared.hasattr(intern!(self.py, "as_sql"))? {
                    return Err(Error::Unsupported);
                }
                return Ok(if prepared.is_none() && self.version < (6, 1) {
                    Sql::new("NULL")
                } else {
                    Sql::parameter(prepared)
                });
            }
        }
        let mut sql = if unresolved {
            self.expr(&value)?
        } else {
            self.resolved_lhs(&value, &kind)?
        };
        // The normal UPDATE renderer adds the PostgreSQL array or range
        // cast after the expression, including when the RHS is a column.
        self.write_placeholder(field)?.suffix(&mut sql.text);
        Ok(sql)
    }

    pub(super) fn worker_update(
        &self,
        table: &str,
        joined: bool,
        assignments: &Bound<'py, PyList>,
    ) -> Result<Sql<'py>> {
        let probes = self
            .query
            .getattr(intern!(self.py, "_bolt_updates"))?
            .cast_into_exact::<PyDict>()?;
        let keys = self.query.getattr_opt(intern!(self.py, "_bolt_keys"))?;
        let mut preview = self.preview_value();
        let owner;
        let live = if keys.is_some() {
            // A lock in a child assignment belongs to the actual worker
            // connection. Don't call get_autocommit() in a speculative pass:
            // Django can open a connection there, before selecting any keys.
            preview.transaction = Some(true);
            owner = Self {
                transaction: Some(false),
                ..self.clone()
            };
            &owner
        } else {
            self
        };
        let mut columns = Vec::with_capacity(assignments.len());
        for (index, entry) in assignments.iter().enumerate() {
            let field = entry.get_item(0)?;
            let probe = probes.get_item(index)?;
            if let Some(ref expression) = probe {
                // A legacy virtual relation has no SQL target. Preserve
                // Django's preparation error at its real assignment index.
                if expression.is_none() && self.version == (5, 2) {
                    columns.push((entry, false));
                    continue;
                }
                // Only the real assignment should emit lookup warnings.
                let warnings = self.json_none_warnings.get();
                let valid = preview.worker_assignment(
                    &field,
                    expression.clone(),
                    entry.get_item(1)?.is_none(),
                );
                self.json_none_warnings.set(warnings);
                if valid.is_err() {
                    return Err(Error::Unsupported);
                }
            }
            self.write_column(&field)?;
            columns.push((entry, probe.is_some()));
        }
        let py = self.py;
        let hooks = self.query.getattr(intern!(py, "_bolt_adapters"))?;
        if joined {
            let predicate = hooks.call_method1(intern!(py, "joined_where"), (&self.compiler,))?;
            if predicate.is_none() {
                return Err(Error::Unsupported);
            }
            self.query.setattr(intern!(py, "where"), predicate)?;
        }
        let warnings = self.json_none_warnings.get();
        // WHERE bindings run after the assignments. Preparing them here
        // would emit e.g. naive datetime warnings twice, or before a failing hook.
        let mut condition = preview.write_where();
        self.json_none_warnings.set(warnings);
        if matches!(condition, Err(Error::Unsupported | Error::Full)) {
            return Err(Error::Unsupported);
        }
        if self
            .query
            .getattr(intern!(py, "related_updates"))?
            .is_truthy()?
            != keys.is_some()
        {
            return Err(Error::Unsupported);
        }
        if let Some(ref selector) = keys {
            // The preview used the same pk__in lookup with an empty key
            // list. An annotation can change its LHS or even its operator.
            if matches!(&condition, Ok(sql) if sql.text.is_empty())
                || matches!(condition, Err(Error::Python(_)))
            {
                return Err(Error::Unsupported);
            }
            let predicate = selector.call_method1(intern!(py, "fetch"), (&self.compiler,))?;
            if !columns.is_empty() {
                self.query.setattr(intern!(py, "where"), predicate)?;
                // Never replay the key SELECT or execute an unrestricted UPDATE.
                condition = match self.write_where() {
                    Ok(sql) if !sql.text.is_empty() => Ok(sql),
                    Err(error @ (Error::Empty | Error::Python(_))) => Err(error),
                    _ => {
                        return Err(pyo3::exceptions::PyValueError::new_err(
                            "The inherited UPDATE lost its validated key predicate.",
                        )
                        .into());
                    }
                };
            }
        } else {
            // Only publish the predicate after every decline point. Django
            // also makes the base alias available to placeholder hooks.
            let live = self.compiler.getattr(intern!(py, "query"))?;
            live.call_method0(intern!(py, "get_initial_alias"))?;
            if joined {
                live.setattr(
                    intern!(py, "where"),
                    self.query.getattr(intern!(py, "where"))?,
                )?;
            }
        }
        if columns.is_empty() {
            return Ok(Sql::default());
        }
        let model = self.query.getattr(intern!(py, "model"))?;
        let mut result = Sql::new(format!("UPDATE {table} SET "));
        // Django iterates the live list. Earlier adapters can replace,
        // remove or append assignments before their turn.
        let mut index = 0;
        while index < assignments.len() {
            let entry = assignments.get_item(index)?;
            let expression = match columns.get(index) {
                Some((checked, expression)) if entry.is(checked) => *expression,
                _ => hooks
                    .call_method1(
                        intern!(py, "changed_assignment"),
                        (&self.compiler, &model, &entry),
                    )?
                    .is_truthy()?,
            };
            let field = entry.get_item(0)?;
            let value = entry.get_item(2)?;
            if index != 0 {
                result.text.push_str(", ");
            }
            index += 1;
            if expression {
                let name = Self::prepared_fragment(self.write_column(&field))?;
                write!(result.text, "{name} = ").unwrap();
                result.append(self.live_expression(live.worker_assignment(
                    &field,
                    value,
                    entry.get_item(1)?.is_none(),
                ))?);
                continue;
            }
            let pair =
                hooks.call_method1(intern!(self.py, "update"), (&self.compiler, field, value))?;
            let name = Self::prepared_fragment(self.write_name(&pair.get_item(2)?, false))?;
            write!(result.text, "{name} = ").unwrap();
            result
                .text
                .push_str(&pair.get_item(0)?.extract::<String>()?);
            for param in pair.get_item(1)?.try_iter()? {
                result.params.push(param?);
            }
        }
        if keys.is_none() {
            // A placeholder receives the real compiler and may narrow the
            // target rows. Never execute the preflight WHERE after a hook.
            let predicate =
                hooks.call_method1(intern!(py, "condition"), (&self.compiler, model))?;
            self.query.setattr(intern!(py, "where"), predicate)?;
            condition = match self.write_where() {
                Err(Error::Unsupported | Error::Full) => {
                    return Err(pyo3::exceptions::PyValueError::new_err(
                        "A field hook changed the UPDATE predicate to an unsupported expression.",
                    )
                    .into());
                }
                result => result,
            };
        }
        result.append(condition?);
        self.worker_suffix(&mut result, table, false)?;
        Ok(result)
    }

    pub(super) fn worker_insert(
        &self,
        table: &str,
        fields: &Bound<'py, PyAny>,
        rows: usize,
    ) -> Result<Vec<Sql<'py>>> {
        let py = self.py;
        let mut columns = Vec::with_capacity(fields.len()?);
        for field in fields.try_iter()? {
            let field = field?;
            let name = self.write_column(&field)?;
            columns.push(Column { name, field });
        }
        // Prove each expression independently before pre_save(). Two Func
        // instances of one class can have different arguments and SQL.
        let previews = self
            .query
            .getattr(intern!(py, "_bolt_insert_expressions"))?;
        if !previews.is_empty()? {
            let preview = self.preview_value();
            let warnings = self.json_none_warnings.get();
            let valid = preview.check_insert_expressions(&previews);
            self.json_none_warnings.set(warnings);
            if valid.is_err() {
                return Err(Error::Unsupported);
            }
        }
        let mut sql = self.worker_values(table, &columns, rows)?;
        self.worker_suffix(&mut sql, table, true)?;
        Ok(vec![sql])
    }

    fn check_insert_expressions(&self, previews: &Bound<'py, PyAny>) -> Result<()> {
        let target = self.assignment_target()?;
        for item in previews.try_iter()? {
            let value = self.resolve_assignment(&item?, &target)?;
            if value
                .getattr(intern!(self.py, "contains_column_references"))?
                .is_truthy()?
                || value
                    .getattr(intern!(self.py, "contains_aggregate"))?
                    .is_truthy()?
                || value
                    .getattr(intern!(self.py, "contains_over_clause"))?
                    .is_truthy()?
            {
                return Err(Error::Unsupported);
            }
            self.expr(&value)?;
        }
        Ok(())
    }

    fn can_render_prepared(
        &self,
        hooks: &Bound<'py, PyAny>,
        value: &Bound<'py, PyAny>,
    ) -> PyResult<bool> {
        // pre_save() can manufacture a stock expression whose SQL variant
        // wasn't in the initial preview. Decide how to render that one cell
        // before a live binding can run, without repeating the field hook.
        let probe = hooks.call_method1(
            intern!(self.py, "expression_probe"),
            (&self.compiler, value),
        )?;
        if probe.is_none() {
            return Ok(false);
        }
        let warnings = self.json_none_warnings.get();
        let rendered = self.preview_value().expr(&probe);
        self.json_none_warnings.set(warnings);
        Ok(!matches!(rendered, Err(Error::Unsupported)))
    }

    // PyResult makes it impossible to decline once pre_save() runs. A
    // custom hook can also generate a compilable value or a database default.
    fn worker_values(
        &self,
        table: &str,
        columns: &[Column<'py>],
        rows: usize,
    ) -> PyResult<Sql<'py>> {
        let py = self.py;
        let hooks = self.query.getattr(intern!(py, "_bolt_adapters"))?;
        let values: Vec<(usize, Vec<Bound<'py, PyAny>>)> = hooks
            .call_method1(intern!(py, "prepare"), (&self.compiler,))?
            .extract()?;
        let mut sql = Sql::new(format!("INSERT INTO {table} ("));
        let mut unnest = rows > 1;
        let method = if self.version >= (6, 1) {
            intern!(py, "get_placeholder_sql")
        } else {
            intern!(py, "get_placeholder")
        };
        // Django binds each placeholder once after pre_save(). Starting
        // in 6.0 it also looks up the target column at this point.
        let mut placeholders = Vec::with_capacity(values.len());
        for (position, (index, data)) in values.iter().enumerate() {
            if *index >= columns.len() || data.len() != rows {
                return Err(pyo3::exceptions::PyValueError::new_err(
                    "INSERT shape changed during pre_save()",
                ));
            }
            let column = &columns[*index];
            if position != 0 {
                sql.text.push_str(", ");
            }
            if self.version < (6, 0) {
                sql.text.push_str(&column.name);
            } else {
                sql.text
                    .push_str(&Self::prepared_fragment(self.write_column(&column.field))?);
            }
            let hook = column.field.getattr_opt(method)?;
            unnest &= hook.is_none();
            placeholders.push(hook.filter(|item| !item.is_none()));
        }
        if unnest {
            let types = self.connection.getattr(intern!(py, "data_types"))?;
            for (index, _) in &values {
                let field = &columns[*index].field;
                let target = if field.getattr(intern!(py, "is_relation"))?.is_truthy()? {
                    field.getattr(intern!(py, "target_field"))?
                } else {
                    field.clone()
                };
                if !types.contains(target.call_method0(intern!(py, "get_internal_type"))?)? {
                    unnest = false;
                    break;
                }
            }
        }
        if unnest {
            'rows: for row in 0..rows {
                for (_, data) in &values {
                    if data[row].hasattr(intern!(py, "as_sql"))? {
                        unnest = false;
                        break 'rows;
                    }
                }
            }
        }
        let mut array_types = Vec::new();
        if unnest {
            for (index, _) in &values {
                match self.unnest_type(&columns[*index].field) {
                    Ok(name) => array_types.push(name),
                    Err(Error::Python(error)) => return Err(error),
                    Err(_) => {
                        // The fallback VALUES form uses the prepared objects
                        // directly, without invoking the adapters again.
                        unnest = false;
                        break;
                    }
                }
            }
        }
        if unnest {
            sql.text.push_str(") SELECT * FROM UNNEST(");
            for (position, (_, data)) in values.into_iter().enumerate() {
                if position != 0 {
                    sql.text.push_str(", ");
                }
                let name = &array_types[position];
                write!(sql.text, "(%s)::{name}[]").unwrap();
                sql.params.push(PyList::new(py, data)?.into_any());
            }
            sql.text.push(')');
        } else {
            sql.text.push_str(") VALUES ");
            let mut params = Vec::with_capacity(rows * values.len());
            for row in 0..rows {
                sql.text.push_str(if row == 0 { "(" } else { ", (" });
                for (position, (index, data)) in values.iter().enumerate() {
                    if position != 0 {
                        sql.text.push_str(", ");
                    }
                    let hook = placeholders[position].as_ref();
                    let value = &data[row];
                    let expression = hook.is_none() && value.hasattr(intern!(py, "as_sql"))?;
                    if expression && self.can_render_prepared(&hooks, value)? {
                        let rendered = self.live_expression(self.expr(value))?;
                        sql.text.push_str(&rendered.text);
                        params.extend(rendered.params.into_iter().map(Parameters::One));
                    } else if hook.is_some() || expression {
                        let pair = hooks.call_method1(
                            intern!(py, "insert"),
                            (&self.compiler, &columns[*index].field, value, hook),
                        )?;
                        sql.text.push_str(&pair.get_item(0)?.extract::<String>()?);
                        params.push(Parameters::Many(pair.get_item(1)?));
                    } else {
                        sql.text.push_str("%s");
                        params.push(Parameters::One(value.clone()));
                    }
                }
                sql.text.push(')');
            }
            // assemble_as_sql() first asks all placeholders for their SQL,
            // then iterates parameters. An iterable may run application code.
            for group in params {
                match group {
                    Parameters::One(value) => sql.params.push(value),
                    Parameters::Many(values) => {
                        for value in values.try_iter()? {
                            sql.params.push(value?);
                        }
                    }
                }
            }
        }
        Ok(sql)
    }
}
