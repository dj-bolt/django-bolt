//! Compile eligible PostgreSQL write queries. Validate the complete shape
//! before invoking field adapters: pre_save() can change the source objects.

use super::*;
use ahash::AHashSet;
use std::collections::HashMap;

mod extensions;

enum Placeholder {
    Plain,
    Binary,
    Cast(String),
}

impl Placeholder {
    fn suffix(&self, result: &mut String) {
        if let Self::Cast(ty) = self {
            result.push_str("::");
            result.push_str(ty);
        }
    }
}

enum PreparedValue<'py> {
    Expression(PyResult<Sql<'py>>),
    Literal(Bound<'py, PyAny>),
    Invalid(PyErr),
}

impl<'py> PreparedValue<'py> {
    // Eligibility must be known before a field can mutate its object.
    // Retain Python errors until the stage where Django would raise them.
    fn checked(value: Result<Self>) -> Result<Self> {
        match value {
            Err(Error::Python(error)) => Ok(Self::Invalid(error)),
            other => other,
        }
    }

    fn expression(rendered: Result<Sql<'py>>, kinds: &Bound<'py, PyDict>) -> Result<Self> {
        match rendered {
            Ok(sql) => Ok(Self::Expression(Ok(sql))),
            Err(Error::Python(error)) => Ok(Self::Expression(Err(error))),
            Err(Error::Unsupported) => Err(Error::Unsupported),
            Err(error @ (Error::Empty | Error::Full)) => {
                // A constant predicate in SET or VALUES is an expression
                // error. Preserve its position relative to field preparation
                // and don't interpret it as the outer write's WHERE clause.
                let key = if matches!(error, Error::Empty) {
                    "EmptyResultSet"
                } else {
                    "FullResultSet"
                };
                let class = kinds.get_item(key)?.ok_or(Error::Unsupported)?;
                Ok(Self::Expression(Err(PyErr::from_value(class.call0()?))))
            }
        }
    }
}

struct InsertColumn<'py> {
    placeholder: Placeholder,
    field: Bound<'py, PyAny>,
    attr: Bound<'py, PyString>,
    defaults: Vec<bool>,
    expressions: HashMap<usize, PreparedValue<'py>>,
    values: Vec<Bound<'py, PyAny>>,
}

// Django accepts prequoted PostgreSQL identifiers. Consume just one
// nonempty component, including doubled quotes, without treating arbitrary
// SQL between the first and last quote as an identifier.
fn after_quoted(name: &str) -> Option<&str> {
    let body = name.strip_prefix('"')?;
    let mut rest = body;
    loop {
        let (_, tail) = rest.split_once('"')?;
        if let Some(next) = tail.strip_prefix('"') {
            rest = next;
        } else {
            return (body.len() > tail.len() + 1).then_some(tail);
        }
    }
}

fn write_identifier(name: &str, table: bool) -> bool {
    if name.is_empty() || name == "*" || name.contains(['%', '\0']) {
        return false;
    }
    if !name.contains('"') {
        return true;
    }
    match after_quoted(name) {
        Some("") => true,
        Some(tail) if table => tail.strip_prefix('.').and_then(after_quoted) == Some(""),
        _ => false,
    }
}

impl<'py> Compiler<'py> {
    fn write_name(&self, name: &Bound<'py, PyAny>, table: bool) -> Result<String> {
        let name = name.cast_exact::<PyString>()?.to_str()?;
        if !write_identifier(name, table) {
            return Err(Error::Unsupported);
        }
        Ok(self.quote(name))
    }

    fn write_column(&self, field: &Bound<'py, PyAny>) -> Result<String> {
        self.write_name(&field.getattr(intern!(self.py, "column"))?, false)
    }

    fn write_table(&self) -> Result<(String, bool)> {
        let model = self.query.getattr(intern!(self.py, "model"))?;
        let opts = model.getattr(intern!(self.py, "_meta"))?;
        let name = opts.getattr(intern!(self.py, "db_table"))?;
        let table = self.write_name(&name, true)?;
        let aliases = self
            .query
            .getattr(intern!(self.py, "alias_map"))?
            .cast_into_exact::<PyDict>()?;
        let refs = self
            .query
            .getattr(intern!(self.py, "alias_refcount"))?
            .cast_into_exact::<PyDict>()?;
        // UPDATE and DELETE over joins need a key subquery. Count only
        // referenced tables; a trimmed forward foreign key has zero votes.
        let mut joined = false;
        for (i, (alias, entry)) in aliases.iter().enumerate() {
            if i == 0 {
                if !alias.eq(&name)? || !entry.getattr(intern!(self.py, "table_name"))?.eq(&name)? {
                    return Err(Error::Unsupported);
                }
            } else if refs
                .get_item(&alias)?
                .ok_or(Error::Unsupported)?
                .is_truthy()?
            {
                joined = true;
            }
        }
        Ok((table, joined))
    }

    fn assignment_target(&self) -> Result<Bound<'py, PyAny>> {
        let query = self.query.call_method0(intern!(self.py, "clone"))?;
        self.detach_tables(&query)?;
        Ok(query)
    }

    fn write_filter(&self, table: &str, joined: bool) -> Result<Sql<'py>> {
        if !joined {
            return self.write_where();
        }
        let py = self.py;
        let query = &self.query;
        if query.getattr(intern!(py, "is_sliced"))?.is_truthy()?
            || query.getattr(intern!(py, "combinator"))?.is_truthy()?
        {
            return Err(Error::Unsupported);
        }
        let opts = query
            .getattr(intern!(py, "model"))?
            .getattr(intern!(py, "_meta"))?;
        let fields = opts.getattr(intern!(py, "pk_fields"))?;
        // The inner statement is a SELECT, even when a window predicate
        // needs another SELECT to filter the ranked keys.
        let query_type = self
            .kinds
            .get_item(intern!(py, "Query"))?
            .ok_or(Error::Unsupported)?;
        let query = query.call_method1(intern!(py, "chain"), (query_type,))?;
        self.detach_tables(&query)?;
        // Access base_table only after relabeling the query. DISTINCT ON
        // also resolves field paths against this cached alias. An outer
        // reference here would correlate every target row.
        let original = opts.getattr(intern!(py, "db_table"))?;
        query.call_method1(intern!(py, "bump_prefix"), (&self.query,))?;
        let initial = query.call_method0(intern!(py, "get_initial_alias"))?;
        let aliases = query
            .getattr(intern!(py, "alias_map"))?
            .cast_into_exact::<PyDict>()?;
        let (base, entry) = aliases.iter().next().ok_or(Error::Unsupported)?;
        if !initial.eq(&base)?
            || base.eq(&original)?
            || self.kind(&entry)? != "BaseTable"
            || !entry.getattr(intern!(py, "table_name"))?.eq(&original)?
        {
            return Err(Error::Unsupported);
        }
        let mut keys = Vec::new();
        let columns = PyList::empty(py);
        for field in fields.try_iter()? {
            let field = field?;
            let col = field.call_method1(intern!(py, "get_col"), (&base,))?;
            if self.kind(&col)? != "Col" || !col.getattr(intern!(py, "alias"))?.eq(&base)? {
                return Err(Error::Unsupported);
            }
            keys.push(format!("{table}.{}", self.write_column(&field)?));
            columns.append(col)?;
        }
        let key = match keys.len() {
            0 => return Err(Error::Unsupported),
            1 => keys.pop().unwrap(),
            _ => format!("({})", keys.join(", ")),
        };
        // Project only the target keys. Django discards extra(select=...)
        // here but retains any extra tables and filters in the SELECT.
        query.call_method0(intern!(py, "clear_select_clause"))?;
        query.call_method1(intern!(py, "clear_ordering"), (true,))?;
        query.setattr(intern!(py, "select"), columns.to_tuple())?;
        query.setattr(intern!(py, "subquery"), true)?;
        let inner = Self {
            query,
            depth: self.depth + 1,
            extensions: false,
            ..self.clone()
        };
        let mut result = Sql::new(format!(" WHERE {key} IN "));
        result.append(inner.select_at(false, true)?.wrap());
        Ok(result)
    }

    fn write_where(&self) -> Result<Sql<'py>> {
        let condition = self.query.getattr(intern!(self.py, "where"))?;
        self.write_condition(&condition, true)
    }

    fn write_condition(&self, condition: &Bound<'py, PyAny>, allow_full: bool) -> Result<Sql<'py>> {
        match self.expr(condition) {
            Err(Error::Full) if allow_full => Ok(Sql::default()),
            Err(Error::Full) => Err(Error::Unsupported),
            Ok(mut sql) if !sql.text.is_empty() => {
                sql.text.insert_str(0, " WHERE ");
                Ok(sql)
            }
            // An unrenderable predicate must never become an unfiltered write.
            Ok(_) => Err(Error::Unsupported),
            Err(err) => Err(err),
        }
    }

    fn update_filter(&self, table: &str, joined: bool) -> Result<Sql<'py>> {
        if joined {
            let py = self.py;
            let aliases = self.query.getattr(intern!(py, "annotations"))?;
            // SQLUpdateCompiler adds pk__in to the existing query. Unlike
            // DELETE's fresh outer query, it can resolve to an annotation.
            if aliases.contains(intern!(py, "pk"))? || aliases.contains(intern!(py, "pk__in"))? {
                let condition = self
                    .kinds
                    .get_item(intern!(py, "joined_update"))?
                    .ok_or(Error::Unsupported)?
                    .call1((&self.query, self.transaction.is_some()))?;
                if condition.is_none() {
                    return Err(Error::Unsupported);
                }
                return self.write_condition(&condition, false);
            }
        }
        self.write_filter(table, joined)
    }

    fn returning(&self, table: &str) -> Result<String> {
        let mut sql = String::new();
        let fields = self
            .compiler
            .getattr(intern!(self.py, "returning_fields"))?;
        if !fields.is_none() {
            let model = self.query.getattr(intern!(self.py, "model"))?;
            let concrete = model
                .getattr(intern!(self.py, "_meta"))?
                .getattr(intern!(self.py, "concrete_model"))?;
            for field in fields.try_iter()? {
                let field = field?;
                if !field.getattr(intern!(self.py, "model"))?.is(&concrete) {
                    return Err(Error::Unsupported);
                }
                sql.push_str(if sql.is_empty() { " RETURNING " } else { ", " });
                write!(sql, "{table}.{}", self.write_column(&field)?).unwrap();
            }
        }
        Ok(sql)
    }

    fn write_placeholder(&self, field: &Bound<'py, PyAny>) -> Result<Placeholder> {
        let method = if self.version >= (6, 1) {
            intern!(self.py, "get_placeholder_sql")
        } else {
            intern!(self.py, "get_placeholder")
        };
        if !field.hasattr(method)? {
            return Ok(Placeholder::Plain);
        }
        // The stock binary placeholder is %s, but its presence also
        // disables UNNEST. Arrays and ranges require an explicit cast.
        Ok(match self.placeholder_cast(field)? {
            Some(ty) => Placeholder::Cast(ty),
            None => Placeholder::Binary,
        })
    }

    fn append_returning(&self, result: &mut Sql<'py>, clause: &str) -> PyResult<()> {
        if !clause.is_empty() {
            self.compiler.setattr(
                intern!(self.py, "returning_params"),
                PyTuple::empty(self.py),
            )?;
            result.text.push_str(clause);
        }
        Ok(())
    }

    pub(super) fn delete(&self) -> Result<Sql<'py>> {
        let (table, joined) = self.write_table()?;
        let mut result = Sql::new(format!("DELETE FROM {table}"));
        result.append(self.write_filter(&table, joined)?);
        Ok(result)
    }

    fn assignment_error(
        &self,
        field: &Bound<'py, PyAny>,
        value: &Bound<'py, PyAny>,
        kind: &str,
    ) -> Result<Option<PyErr>> {
        let py = self.py;
        let category = if value
            .getattr(intern!(py, "contains_aggregate"))?
            .is_truthy()?
        {
            "Aggregate functions"
        } else if value
            .getattr(intern!(py, "contains_over_clause"))?
            .is_truthy()?
        {
            "Window expressions"
        } else if kind == "ColPairs" {
            "Composite primary keys expressions"
        } else {
            return Ok(None);
        };
        let class = self
            .kinds
            .get_item(intern!(py, "FieldError"))?
            .ok_or(Error::Unsupported)?;
        let name = field.getattr(intern!(py, "name"))?.extract::<String>()?;
        let description = if kind == "ColPairs" {
            "F('pk')".to_owned()
        } else {
            value.repr()?.to_str()?.to_owned()
        };
        let message = format!("{category} are not allowed in this query ({name}={description}).");
        Ok(Some(PyErr::from_value(class.call1((message,))?)))
    }

    fn update_expression(
        &self,
        field: &Bound<'py, PyAny>,
        value: &mut Bound<'py, PyAny>,
        resolve_here: bool,
    ) -> Result<PreparedValue<'py>> {
        // Django sends ancestor assignments straight to a second UpdateQuery,
        // bypassing add_update_fields(). Resolve their Q and F nodes on a
        // private query so an eventual decline cannot add joins.
        if resolve_here {
            let query = self.assignment_target()?;
            *value = self.resolve_assignment(value, &query)?;
        }
        let kind = self.kind(value)?;
        if kind == "F" {
            return Err(Error::Unsupported);
        }
        if let Some(error) = self.assignment_error(field, value, &kind)? {
            return Ok(PreparedValue::Invalid(error));
        }
        // Other assignments were resolved earlier and need Django's
        // second-pass grouping of conditions.
        let rendered = if resolve_here {
            self.expr(value)
        } else {
            self.resolved_lhs(value, &kind)
        };
        PreparedValue::expression(rendered, &self.kinds)
    }

    pub(super) fn update(&self) -> Result<Sql<'py>> {
        let (table, joined) = self.write_table()?;
        if !self.extensions
            && self
                .query
                .getattr(intern!(self.py, "related_updates"))?
                .is_truthy()?
        {
            return Err(Error::Unsupported);
        }
        let values = self
            .query
            .getattr(intern!(self.py, "values"))?
            .cast_into_exact::<PyList>()?;
        if values.is_empty() && !self.extensions {
            return Ok(Sql::default());
        }
        let returning = if self.version >= (6, 0) {
            self.returning(&table)?
        } else {
            String::new()
        };
        if self.extensions {
            return self.worker_update(&table, joined, &values);
        }
        let mut assignments = Vec::with_capacity(values.len());
        for item in values.iter() {
            let item = item.cast_exact::<PyTuple>()?;
            let field = item.get_item(0)?;
            let mut value = item.get_item(2)?;
            let placeholder = self.write_placeholder(&field)?;
            if value.hasattr(intern!(self.py, "prepare_database_save"))? {
                value = self
                    .kinds
                    .get_item(intern!(self.py, "loaded_assignment"))?
                    .ok_or(Error::Unsupported)?
                    .call1((&field, &value))?;
                if value.is_none() {
                    return Err(Error::Unsupported);
                }
            }
            let expression = if value.hasattr(intern!(self.py, "resolve_expression"))? {
                let resolve_here = item.get_item(1)?.is_none();
                Some(PreparedValue::checked(self.update_expression(
                    &field,
                    &mut value,
                    resolve_here,
                ))?)
            } else {
                None
            };
            assignments.push((
                self.write_column(&field)?,
                field,
                value,
                expression,
                placeholder,
            ));
        }
        let condition = self.update_filter(&table, joined);
        if matches!(condition, Err(Error::Unsupported)) {
            return Err(Error::Unsupported);
        }
        let mut result = Sql::new(format!("UPDATE {table} SET "));
        for (i, (name, field, value, expression, placeholder)) in
            assignments.into_iter().enumerate()
        {
            if i != 0 {
                result.text.push_str(", ");
            }
            write!(result.text, "{name} = ").unwrap();
            if let Some(PreparedValue::Invalid(error)) = expression {
                return Err(error.into());
            }
            let prepared = field.call_method1(
                intern!(self.py, "get_db_prep_save"),
                (&value, &self.connection),
            )?;
            if let Some(PreparedValue::Expression(expr)) = expression
                && prepared.is(&value)
            {
                result.append(expr?);
            } else if prepared.is_none() && self.version < (6, 1) {
                result.text.push_str("NULL");
                continue;
            } else {
                result.bind(prepared);
            }
            placeholder.suffix(&mut result.text);
        }
        result.append(condition?);
        self.append_returning(&mut result, &returning)?;
        Ok(result)
    }

    fn conflict_sql(&self) -> Result<String> {
        let conflict = self.query.getattr(intern!(self.py, "on_conflict"))?;
        if conflict.is_none() {
            return Ok(String::new());
        }
        match conflict
            .getattr(intern!(self.py, "name"))?
            .extract::<String>()?
            .as_str()
        {
            "IGNORE" => Ok(" ON CONFLICT DO NOTHING".to_owned()),
            "UPDATE" => {
                let mut sql = String::from(" ON CONFLICT(");
                for attr in ["unique_fields", "update_fields"] {
                    let fields = self.query.getattr(attr)?;
                    if fields.is_empty()? {
                        return Err(Error::Unsupported);
                    }
                    if attr == "update_fields" {
                        sql.push_str(") DO UPDATE SET ");
                    }
                    for (i, field) in fields.try_iter()?.enumerate() {
                        if i != 0 {
                            sql.push_str(", ");
                        }
                        let name = self.write_column(&field?)?;
                        sql.push_str(&name);
                        if attr == "update_fields" {
                            write!(sql, " = EXCLUDED.{name}").unwrap();
                        }
                    }
                }
                Ok(sql)
            }
            _ => Err(Error::Unsupported),
        }
    }

    fn unnest_type(&self, field: &Bound<'py, PyAny>) -> Result<String> {
        let ty = field.call_method1(intern!(self.py, "db_type"), (&self.connection,))?;
        // Strip varchar/numeric modifiers so PostgreSQL validates the value
        // on assignment instead of silently truncating it in the array cast.
        let name = ty
            .cast_exact::<PyString>()?
            .to_str()?
            .split('(')
            .next()
            .unwrap();
        match name {
            "smallint"
            | "integer"
            | "bigint"
            | "boolean"
            | "double precision"
            | "numeric"
            | "text"
            | "varchar"
            | "date"
            | "timestamp with time zone"
            | "time"
            | "interval"
            | "uuid"
            | "jsonb"
            | "inet" => Ok(name.to_owned()),
            _ => Err(Error::Unsupported),
        }
    }

    fn changes_on_save(&self, field: &Bound<'py, PyAny>) -> Result<bool> {
        let dates = self
            .kinds
            .get_item(intern!(self.py, "automatic_dates"))?
            .ok_or(Error::Unsupported)?;
        if !dates.contains(field.get_type())? {
            return Ok(false);
        }
        for attr in ["auto_now", "auto_now_add"] {
            if field
                .getattr(attr)?
                .cast_exact::<pyo3::types::PyBool>()?
                .is_truthy()?
            {
                return Ok(true);
            }
        }
        Ok(false)
    }

    // Report whether resolution may relabel a subquery. Keep this check
    // in the existing eligibility walk so plain values need no snapshot.
    fn check_assignment_expression(&self, value: &Bound<'py, PyAny>) -> Result<bool> {
        let py = self.py;
        let mut snapshot = false;
        // An assignment can reuse the same expression in several branches.
        // Reject back edges only, not siblings or a long acyclic expression.
        let mut active = AHashSet::new();
        let mut stack = vec![(value.clone(), false)];
        while let Some((value, leaving)) = stack.pop() {
            if leaving {
                active.remove(&value.as_ptr());
                continue;
            }
            let kind = self.kind(&value)?;
            match kind.as_str() {
                "Value" | "JSONNull" | "RawSQL" | "F" | "Col" | "ColPairs" | "Star" => continue,
                "QuerySet" | "Query" | "Subquery" | "Exists" | "Window" | "WhereNode"
                | "DatabaseDefault" => {
                    snapshot = true;
                    continue;
                }
                "Q" => {
                    // Regular query guards check object types. A Q also contains
                    // lookup names which Django hasn't resolved yet.
                    let check = self
                        .kinds
                        .get_item(intern!(py, "safe_filters"))?
                        .ok_or(Error::Unsupported)?;
                    let model = self.query.getattr(intern!(py, "model"))?;
                    if !check
                        .call1((model, (&value,), PyDict::new(py)))?
                        .is_truthy()?
                    {
                        return Err(Error::Unsupported);
                    }
                    snapshot = true;
                    continue;
                }
                _ => {}
            }
            if !active.insert(value.as_ptr()) {
                return Err(Error::Unsupported);
            }
            stack.push((value.clone(), true));
            // Reverse the push order to visit operands left to right.
            if matches!(
                kind.as_str(),
                "CombinedExpression" | "DurationExpression" | "TemporalSubtraction"
            ) {
                let lhs = value.getattr(intern!(py, "lhs"))?;
                stack.push((value.getattr(intern!(py, "rhs"))?, false));
                stack.push((lhs, false));
                continue;
            }
            // Guarded accessors expose optional operands stored outside
            // Func.source_expressions, including those of contrib expressions.
            let accessor = matches!(
                kind.as_str(),
                "Case" | "When" | "lookup" | "ExpressionWrapper" | "NegatedExpression"
            ) || kind.starts_with("Postgres");
            let args = if accessor {
                value.call_method0(intern!(py, "get_source_expressions"))?
            } else {
                value
                    .getattr_opt(intern!(py, "source_expressions"))?
                    .ok_or(Error::Unsupported)?
            };
            for arg in args.cast_exact::<PyList>()?.iter().rev() {
                if !accessor || !arg.is_none() {
                    stack.push((arg, false));
                }
            }
        }
        Ok(snapshot)
    }

    fn resolve_assignment(
        &self,
        value: &Bound<'py, PyAny>,
        query: &Bound<'py, PyAny>,
    ) -> Result<Bound<'py, PyAny>> {
        let py = self.py;
        let operand = if self.check_assignment_expression(value)? {
            let snapshot = self
                .kinds
                .get_item(intern!(py, "assignment_snapshot"))?
                .ok_or(Error::Unsupported)?
                .call1((value,))?;
            if snapshot.is_none() {
                return Err(Error::Unsupported);
            }
            snapshot
        } else {
            value.clone()
        };
        let kwargs = PyDict::new(py);
        kwargs.set_item(intern!(py, "allow_joins"), false)?;
        kwargs.set_item(intern!(py, "for_save"), true)?;
        Ok(operand.call_method(intern!(py, "resolve_expression"), (query,), Some(&kwargs))?)
    }

    fn insert_expression(
        &self,
        field: &Bound<'py, PyAny>,
        value: &Bound<'py, PyAny>,
        query: &Bound<'py, PyAny>,
    ) -> Result<PreparedValue<'py>> {
        let py = self.py;
        let resolved = self.resolve_assignment(value, query)?;
        // A scalar subquery can read columns from its own FROM clause.
        // A direct reference cannot read the row being inserted.
        if resolved
            .getattr(intern!(py, "contains_column_references"))?
            .is_truthy()?
        {
            let message = format!(
                "Failed to insert expression \"{}\" on {}. F() expressions can only be used to update, not to insert.",
                resolved.str()?.to_str()?,
                field.str()?.to_str()?,
            );
            return Ok(PreparedValue::Invalid(
                pyo3::exceptions::PyValueError::new_err(message),
            ));
        }
        if let Some(error) = self.assignment_error(field, &resolved, &self.kind(&resolved)?)? {
            // Django validates each expression after preceding fields have
            // run pre_save(). Preserve that order even for invalid writes.
            return Ok(PreparedValue::Invalid(error));
        }
        let prepared = field.call_method1(
            intern!(py, "get_db_prep_save"),
            (&resolved, &self.connection),
        )?;
        if !prepared.is(&resolved) {
            // JSONField turns a typed NULL into a bound JSON literal.
            // It can still be transposed into an UNNEST parameter.
            if prepared.hasattr(intern!(py, "as_sql"))? {
                return Err(Error::Unsupported);
            }
            return Ok(PreparedValue::Literal(prepared));
        }
        PreparedValue::expression(self.expr(&resolved), &self.kinds)
    }

    fn insert_columns(
        &self,
        result: &mut Sql<'py>,
        fields: &Bound<'py, PyAny>,
        objects: &[Bound<'py, PyAny>],
        raw: bool,
    ) -> Result<(Vec<InsertColumn<'py>>, bool)> {
        let py = self.py;
        let mut columns = Vec::with_capacity(fields.len()?);
        let mut remaining = fields.len()?;
        let mut unnest = objects.len() > 1;
        let mut target = None;
        for field in fields.try_iter()? {
            let field = field?;
            let placeholder = self.write_placeholder(&field)?;
            let attr = field
                .getattr(intern!(py, "attname"))?
                .cast_into_exact::<PyString>()?;
            // SQL inspection can pass an empty list of objects. Django
            // 6.0+ still removes redundant default columns in this case.
            let mut declared_default = if objects.is_empty() && self.version >= (6, 0) {
                Some(
                    field
                        .call_method0(intern!(py, "has_db_default"))?
                        .is_truthy()?,
                )
            } else {
                None
            };
            let mut defaults = Vec::with_capacity(objects.len());
            let mut expressions = HashMap::new();
            for (row, obj) in objects.iter().enumerate() {
                let data = obj.getattr(intern!(py, "__dict__"))?;
                let value = data
                    .cast_exact::<PyDict>()?
                    .get_item(&attr)?
                    .ok_or(Error::Unsupported)?;
                if value.hasattr(intern!(py, "resolve_expression"))? {
                    if !raw && self.changes_on_save(&field)? {
                        // Stock pre_save() overwrites the caller's expression.
                        // Prepare the replacement in normal field order.
                        defaults.push(false);
                        continue;
                    }
                    let kind = self.kind(&value)?;
                    if kind == "DatabaseDefault" {
                        if declared_default.is_none() {
                            declared_default = Some(
                                field
                                    .call_method0(intern!(py, "has_db_default"))?
                                    .is_truthy()?,
                            );
                        }
                        // Older releases resolve explicit defaults on columns
                        // without a db_default like other INSERT expressions.
                        if declared_default == Some(true) || self.version >= (6, 1) {
                            defaults.push(true);
                            continue;
                        }
                    }
                    let query = match kind.as_str() {
                        "Value" | "JSONNull" | "RawSQL" => &self.query,
                        // Resolving F() and subqueries can modify the outer
                        // alias map. Allocate one private target per batch.
                        _ => match &target {
                            Some(query) => query,
                            None => target.insert(self.assignment_target()?),
                        },
                    };
                    let item =
                        PreparedValue::checked(self.insert_expression(&field, &value, query))?;
                    if !matches!(item, PreparedValue::Literal(_)) {
                        unnest = false;
                    }
                    expressions.insert(row, item);
                }
                defaults.push(false);
            }
            if let Some(declared) = declared_default {
                // Only a declared default permits omitting the column.
                if declared && self.version >= (6, 0) && remaining > 1 && !defaults.contains(&false)
                {
                    remaining -= 1;
                    continue;
                }
                unnest = false;
            }
            if unnest {
                // The PostgreSQL backend excludes contrib types such as
                // hstore in addition to fields with custom placeholders.
                let target = if field.getattr(intern!(py, "is_relation"))?.is_truthy()? {
                    field.getattr(intern!(py, "target_field"))?
                } else {
                    field.clone()
                };
                unnest = matches!(placeholder, Placeholder::Plain)
                    && self
                        .connection
                        .getattr(intern!(py, "data_types"))?
                        .contains(target.call_method0(intern!(py, "get_internal_type"))?)?;
            }
            let name = self.write_column(&field)?;
            if !columns.is_empty() {
                result.text.push_str(", ");
            }
            result.text.push_str(&name);
            columns.push(InsertColumn {
                placeholder,
                field,
                attr,
                defaults,
                expressions,
                values: Vec::with_capacity(objects.len()),
            });
        }
        Ok((columns, unnest))
    }

    fn prepare_insert(
        &self,
        columns: &mut [InsertColumn<'py>],
        objects: &[Bound<'py, PyAny>],
        raw: bool,
    ) -> PyResult<()> {
        let py = self.py;
        // No unsupported branches beyond this point. Preserve Django's
        // release-specific pre_save order, including auto_now fields.
        let prepare = |col: &mut InsertColumn<'py>, row: usize| -> PyResult<()> {
            let obj = &objects[row];
            let value = if col.defaults[row] {
                py.None().into_bound(py)
            } else if let Some(prepared) = col.expressions.get(&row) {
                match prepared {
                    PreparedValue::Literal(value) => value.clone(),
                    PreparedValue::Invalid(error) => return Err(error.clone_ref(py)),
                    PreparedValue::Expression(_) => py.None().into_bound(py),
                }
            } else {
                let value = if raw {
                    obj.getattr(&col.attr)?
                } else {
                    col.field
                        .call_method1(intern!(py, "pre_save"), (obj, true))?
                };
                col.field
                    .call_method1(intern!(py, "get_db_prep_save"), (value, &self.connection))?
            };
            col.values.push(value);
            Ok(())
        };
        if self.version >= (6, 0) {
            for column in columns.iter_mut() {
                for i in 0..objects.len() {
                    prepare(column, i)?;
                }
            }
        } else {
            for i in 0..objects.len() {
                for column in columns.iter_mut() {
                    prepare(column, i)?;
                }
            }
        }
        Ok(())
    }

    pub(super) fn insert(&self) -> Result<Vec<Sql<'py>>> {
        let py = self.py;
        let (table, joined) = self.write_table()?;
        if joined {
            return Err(Error::Unsupported);
        }
        let conflict = self.conflict_sql()?;
        let returning = self.returning(&table)?;
        let raw = self.query.getattr(intern!(py, "raw"))?.is_truthy()?;
        let fields = self.query.getattr(intern!(py, "fields"))?;
        let objects = self
            .query
            .getattr(intern!(py, "objs"))?
            .try_iter()?
            .collect::<PyResult<Vec<_>>>()?;
        // An empty InsertQuery can be rendered for inspection. Public
        // bulk_create([]) returns before constructing a query or a cursor.
        if self.extensions && !objects.is_empty() && !fields.is_empty()? {
            return self.worker_insert(&table, &fields, objects.len());
        }
        let mut result = Sql::new(format!("INSERT INTO {table} ("));
        let (mut columns, unnest) = self.insert_columns(&mut result, &fields, &objects, raw)?;
        if columns.is_empty() {
            let model = self.query.getattr(intern!(py, "model"))?;
            let pk = model
                .getattr(intern!(py, "_meta"))?
                .getattr(intern!(py, "pk"))?;
            result.text.push_str(&self.write_column(&pk)?);
            result.text.push_str(") VALUES ");
            for i in 0..objects.len() {
                result
                    .text
                    .push_str(if i == 0 { "(DEFAULT)" } else { ", (DEFAULT)" });
            }
        } else {
            if unnest {
                result.text.push_str(") SELECT * FROM UNNEST(");
                for (i, col) in columns.iter().enumerate() {
                    if i != 0 {
                        result.text.push_str(", ");
                    }
                    write!(result.text, "(%s)::{}[]", self.unnest_type(&col.field)?).unwrap();
                }
                result.text.push(')');
            }
            self.prepare_insert(&mut columns, &objects, raw)?;
            if unnest {
                for column in columns {
                    result
                        .params
                        .push(PyList::new(py, column.values)?.into_any());
                }
            } else {
                result.text.push_str(") VALUES ");
                for row in 0..objects.len() {
                    result.text.push_str(if row == 0 { "(" } else { ", (" });
                    for (i, col) in columns.iter_mut().enumerate() {
                        if i != 0 {
                            result.text.push_str(", ");
                        }
                        if col.defaults[row] {
                            result.text.push_str("DEFAULT");
                        } else if let Some(PreparedValue::Expression(sql)) =
                            col.expressions.remove(&row)
                        {
                            // INSERT compiles expressions row by row only
                            // after every field has finished preparation.
                            result.append(sql?);
                        } else {
                            result.bind(col.values[row].clone());
                            col.placeholder.suffix(&mut result.text);
                            continue;
                        }
                        // Before 6.1 INSERT expressions (including DEFAULT)
                        // take priority over a field's placeholder hook.
                        if self.version >= (6, 1) {
                            col.placeholder.suffix(&mut result.text);
                        }
                    }
                    result.text.push(')');
                }
            }
        }
        result.text.push_str(&conflict);
        self.append_returning(&mut result, &returning)?;
        Ok(vec![result])
    }
}

#[cfg(test)]
mod tests {
    use super::write_identifier;

    #[test]
    fn validated_postgresql_identifiers_keep_existing_quotes() {
        for column in [
            "title",
            "name with spaces",
            "\"id\"",
            "\"a\"\"b\"",
            "\"dotted.name\"",
            "\"φ\"",
        ] {
            assert!(write_identifier(column, false), "{column:?}");
            assert!(write_identifier(column, true), "{column:?}");
        }
        for table in ["\"schema\".\"table\"", "\"A\"\"B\".\"table name\""] {
            assert!(write_identifier(table, true), "{table:?}");
            assert!(!write_identifier(table, false), "{table:?}");
        }
    }

    #[test]
    fn unsafe_fragments_never_pass_as_identifiers() {
        for fragment in [
            "",
            "*",
            "\"\"",
            "left\"",
            "\"right",
            "nul\0",
            "a\"b",
            "\"%s\"",
            "\"one\", \"two\"",
            "\"a\".\"b\".\"c\"",
            "\"a\".\"\"",
            "\"a\".b",
            "\"a\" || \"b\"",
            "\"a\".\"b\" -- \"c\"",
        ] {
            assert!(!write_identifier(fragment, true), "{fragment:?}");
            assert!(!write_identifier(fragment, false), "{fragment:?}");
        }
    }
}
