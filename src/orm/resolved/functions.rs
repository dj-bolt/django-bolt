//! PostgreSQL rendering for Django's built-in functions and aggregates.
//! A resolved aggregate stores its ordering and filter separately from
//! source_expressions, and their parameters follow its arguments.

use super::*;
use pyo3::types::{PyBool, PyInt};

mod aggregates;
mod search;

fn identifier(name: &str) -> bool {
    // A dot separates components only outside quotes. PostgreSQL escapes
    // quotes inside an identifier by doubling them, never with backslashes.
    let mut bytes = name.bytes().peekable();
    loop {
        match bytes.next() {
            Some(b'"') => {
                let mut nonempty = false;
                loop {
                    match bytes.next() {
                        Some(b'"') if bytes.next_if_eq(&b'"').is_some() => {}
                        Some(b'"') => {
                            if !nonempty {
                                return false;
                            }
                            break;
                        }
                        None | Some(0) => return false,
                        Some(_) => {}
                    }
                    nonempty = true;
                }
            }
            Some(c) if c.is_ascii_alphabetic() || c == b'_' => {
                while bytes
                    .next_if(|c| c.is_ascii_alphanumeric() || *c == b'_')
                    .is_some()
                {}
            }
            _ => return false,
        }
        match bytes.next() {
            None => return true,
            Some(b'.') => {}
            _ => return false,
        }
    }
}

struct Literal<'py> {
    context: Bound<'py, PyDict>,
    template: Bound<'py, PyString>,
    separator: Bound<'py, PyString>,
    // Django 5.2 wraps the class template instead of the constructor
    // override when FILTER is present.
    filtered: Option<Bound<'py, PyString>>,
}

impl<'py> Literal<'py> {
    fn render(self, mut args: Sql<'py>) -> Result<Sql<'py>> {
        let py = self.context.py();
        let parts = PyString::new(py, &args.text);
        self.context.set_item(intern!(py, "expressions"), &parts)?;
        self.context.set_item(intern!(py, "field"), &parts)?;
        args.text = self.template.rem(self.context)?.extract()?;
        Ok(args)
    }
}

enum AggregateCall<'a, 'py> {
    Named(&'a str),
    Literal(Literal<'py>),
}

fn boundary(value: Option<i64>, start: bool) -> String {
    match value {
        None if start => "UNBOUNDED PRECEDING".into(),
        None => "UNBOUNDED FOLLOWING".into(),
        Some(0) => "CURRENT ROW".into(),
        Some(n) if n < 0 => format!("{} PRECEDING", n.unsigned_abs()),
        Some(n) => format!("{n} FOLLOWING"),
    }
}

impl<'py> Compiler<'py> {
    /// Lookup.process_lhs resolves its operands again. A WhereNode inside
    /// a wrapper, function, or aggregate filter then renders as an expression,
    /// even with a single child. This scope ends at the next subquery.
    pub(super) fn resolved_lhs(&self, node: &Bound<'py, PyAny>, kind: &str) -> Result<Sql<'py>> {
        if !self.resolving_lhs && !matches!(kind, "Col" | "Value" | "RawSQL" | "Ref" | "JSONNull") {
            return Self {
                resolving_lhs: true,
                ..self.clone()
            }
            .expr(node);
        }
        self.expr(node)
    }

    pub(super) fn function(&self, kind: &str, node: &Bound<'py, PyAny>) -> Result<Sql<'py>> {
        let py = self.py;
        match kind {
            "TemporalSubtraction" => return self.temporal_subtraction(node),
            k if k == "Now" || k.starts_with("Extract") || k.starts_with("Trunc") => {
                return self.temporal(kind, node);
            }
            k if k.starts_with("PostgresSearch")
                || matches!(
                    k,
                    "PostgresTrigramSimilar"
                        | "PostgresTrigramWordSimilar"
                        | "PostgresTrigramStrictWordSimilar"
                )
                || matches!(
                    k,
                    "PostgresCombinedSearchVector"
                        | "PostgresCombinedSearchQuery"
                        | "PostgresLexeme"
                        | "PostgresCombinedLexeme"
                ) =>
            {
                return self.search_expr(kind, node);
            }
            "Window" => return self.window(node),
            "WindowFrame" => {
                return Err(pyo3::exceptions::PyNotImplementedError::new_err(
                    "Subclasses must implement window_frame_start_end().",
                )
                .into());
            }
            "BaseExpression" | "Expression" => {
                return Err(pyo3::exceptions::PyNotImplementedError::new_err(
                    "Subclasses must implement as_sql()",
                )
                .into());
            }
            "RowRange" | "ValueRange" => return self.window_frame(kind, node),
            _ => {}
        }
        let Some(sources) = node.getattr_opt(intern!(py, "source_expressions"))? else {
            return Err(Error::Unsupported);
        };
        let Some(extra) = node.getattr_opt(intern!(py, "extra"))? else {
            return Err(Error::Unsupported);
        };
        let extra = extra.cast_exact::<PyDict>()?;
        match kind {
            "PostgresTransactionNow" | "PostgresRandomUUID" => {
                if !extra.is_empty() || !sources.is_empty()? {
                    return self.literal_function(kind, node, &sources, extra, None);
                }
                return Ok(Sql::new(if kind == "PostgresTransactionNow" {
                    "CURRENT_TIMESTAMP"
                } else {
                    "GEN_RANDOM_UUID()"
                }));
            }
            "PostgresTrigramDistance"
            | "PostgresTrigramWordDistance"
            | "PostgresTrigramStrictWordDistance" => {
                if !extra.is_empty() {
                    return self.literal_function(kind, node, &sources, extra, None);
                }
                let separator = node.getattr(intern!(py, "arg_joiner"))?;
                return Ok(self
                    .join_args(
                        kind,
                        &sources,
                        separator.cast_exact::<PyString>()?.to_str()?,
                    )?
                    .wrap());
            }
            "AnyValue" if !self.pg_feature("supports_any_value")? => {
                return self.not_supported("ANY_VALUE is not supported on this database backend.");
            }
            "BitAggregate" | "BitAnd" | "BitOr" | "BitXor" | "PostgresBitAnd" | "PostgresBitOr"
            | "PostgresBitXor"
                if self.version >= (6, 1) =>
            {
                let features = self.connection.getattr(intern!(py, "features"))?;
                if !features
                    .getattr(intern!(py, "supports_bit_aggregations"))?
                    .is_truthy()?
                {
                    let name = node.getattr(intern!(py, "name"))?.str()?;
                    return self.not_supported(&format!("{name} is not supported on postgresql."));
                }
                if node.getattr(intern!(py, "_has_default"))?.is_truthy()?
                    && !features
                        .getattr(intern!(py, "supports_default_in_bit_aggregations"))?
                        .is_truthy()?
                {
                    let name = node.getattr(intern!(py, "name"))?.str()?;
                    return self.not_supported(&format!(
                        "{name} does not support the default parameter on postgresql."
                    ));
                }
            }
            _ => {}
        }
        // PostgreSQL-specific methods can override the constructor's
        // function, template or separator before Func interpolates anything.
        let forced_name = match kind {
            "StrIndex" => Some("STRPOS"),
            "UUID4" => {
                let native = self.pg_feature("is_postgresql_18")?;
                self.require_feature(
                    "supports_uuid4_function",
                    "UUID4 is not supported on this database backend.",
                )?;
                (!native).then_some("GEN_RANDOM_UUID")
            }
            "UUID7" => {
                if !self.pg_feature("supports_uuid7_function")? {
                    return self.not_supported("UUID7 requires PostgreSQL version 18 or later.");
                }
                if sources.len()? == 1 {
                    self.require_feature(
                        "supports_uuid7_function_shift",
                        "The shift argument to UUID7 is not supported on this database backend.",
                    )?;
                }
                None
            }
            "ConcatPair" => {
                if !extra.is_empty() {
                    self.check_literal_context(extra)?;
                }
                return self.concat_pair(&sources);
            }
            "SHA1" | "SHA224" | "SHA256" | "SHA384" | "SHA512" => {
                if !extra.is_empty() {
                    self.check_literal_context(extra)?;
                    if let Some(joiner) = extra.get_item(intern!(py, "arg_joiner"))? {
                        joiner.cast_exact::<PyString>()?;
                    }
                }
                let algorithm = node.getattr(intern!(py, "function"))?;
                let algorithm = algorithm.cast_exact::<PyString>()?.to_str()?;
                if !algorithm.eq_ignore_ascii_case(kind) {
                    return Err(Error::Unsupported);
                }
                let mut sql = Sql::new("ENCODE(DIGEST(");
                sql.append(self.function_args(kind, &sources)?);
                write!(sql.text, ", '{}'), 'hex')", kind.to_ascii_lowercase()).unwrap();
                return Ok(sql);
            }
            "JSONArray" => {
                self.require_feature(
                    "supports_json_field",
                    "JSONFields are not supported on this database backend.",
                )?;
                (!self.pg_feature("is_postgresql_16")?).then_some("JSONB_BUILD_ARRAY")
            }
            _ => None,
        };
        let name = if extra.is_empty() {
            None
        } else {
            let name = extra.get_item(intern!(py, "function"))?;
            if let Some(value) = &name
                && !value.is_none()
            {
                let function = value.cast_exact::<PyString>()?.to_str()?;
                if !identifier(function) {
                    return Err(Error::Unsupported);
                }
                // ArrayRHSMixin emits this exact constructor even in a hook
                // preview. Explicit wrappers use ordinary Func interpolation.
                if kind == "Func"
                    && function == "ARRAY"
                    && extra.len() == 2
                    && let Some(t) = extra.get_item(intern!(py, "template"))?
                    && t.cast_exact::<PyString>()?.to_str()? == "%(function)s[%(expressions)s]"
                {
                    let mut sql = Sql::new("ARRAY[");
                    sql.append(self.function_args(kind, &sources)?);
                    sql.text.push(']');
                    return Ok(sql);
                }
            }
            if extra.len() != 1 || name.is_none() {
                return self.literal_function(kind, node, &sources, extra, forced_name);
            }
            name
        };

        match kind {
            "JSONObject" => return self.json_object(&sources),
            "Collate" => {
                let collation = node.getattr(intern!(py, "collation"))?;
                let collation = collation.cast_exact::<PyString>()?.to_str()?;
                if collation.is_empty()
                    || !collation
                        .chars()
                        .all(|c| c.is_alphanumeric() || c == '_' || c == '-')
                {
                    return Err(Error::Unsupported);
                }
                let mut sql = self.function_args(kind, &sources)?;
                write!(sql.text, " COLLATE {}", self.quote(collation)).unwrap();
                return Ok(sql);
            }
            "AggregateFilter" => {
                self.require_feature(
                    "supports_aggregate_filter_clause",
                    "Aggregate filter clauses are not supported on this database backend.",
                )?;
                let mut sql = Sql::new(" FILTER (WHERE ");
                sql.append(self.function_args(kind, &sources)?);
                sql.text.push(')');
                return Ok(sql);
            }
            "ExpressionList" | "OrderByList" | "AggregateOrderBy" | "StringAggDelimiter"
            | "Concat" => {
                if kind == "AggregateOrderBy" {
                    self.require_feature(
                        "supports_aggregate_order_by_clause",
                        "This database backend does not support specifying an order on aggregates.",
                    )?;
                }
                if sources.is_empty()? {
                    return Ok(Sql::default());
                }
                let mut sql = Sql::new(match kind {
                    "OrderByList" => "ORDER BY ",
                    "AggregateOrderBy" => " ORDER BY ",
                    _ => "",
                });
                sql.append(self.function_args(kind, &sources)?);
                return Ok(sql);
            }
            _ => {}
        }

        let function = match name {
            Some(function) => function,
            None => node.getattr(intern!(py, "function"))?,
        };
        let function = if let Some(name) = forced_name {
            name
        } else {
            function.cast_exact::<PyString>()?.to_str()?
        };
        if !identifier(function) {
            return Err(Error::Unsupported);
        }
        let aggregate = matches!(
            kind,
            "Aggregate"
                | "AnyValue"
                | "Avg"
                | "BitAggregate"
                | "BitAnd"
                | "BitOr"
                | "BitXor"
                | "Count"
                | "Max"
                | "Min"
                | "StdDev"
                | "StringAgg"
                | "Sum"
                | "Variance"
                | "PostgresArrayAgg"
                | "PostgresBitAnd"
                | "PostgresBitOr"
                | "PostgresBitXor"
                | "PostgresBoolAnd"
                | "PostgresBoolOr"
                | "PostgresJSONBAgg"
                | "PostgresStringAgg"
                | "PostgresCorr"
                | "PostgresCovarPop"
                | "PostgresRegrAvgX"
                | "PostgresRegrAvgY"
                | "PostgresRegrCount"
                | "PostgresRegrIntercept"
                | "PostgresRegrR2"
                | "PostgresRegrSlope"
                | "PostgresRegrSXX"
                | "PostgresRegrSXY"
                | "PostgresRegrSYY"
        );
        if aggregate {
            return self.aggregate_call(kind, AggregateCall::Named(function), node, &sources);
        }
        let mut sql = Sql::new(format!("{function}("));
        sql.append(self.function_args(kind, &sources)?);
        if kind == "JSONArray" && forced_name.is_none() {
            sql.text.push_str(if sources.is_empty()? {
                "  RETURNING JSONB"
            } else {
                " NULL ON NULL RETURNING JSONB"
            });
        }
        sql.text.push(')');
        Ok(sql)
    }

    // Func.extra contains SQL supplied by the caller, just like RawSQL.
    // Format only exact built-in values. Keep the operands' parameters
    // separate and in source order, even for templates that repeat a key.
    fn literal_function(
        &self,
        kind: &str,
        node: &Bound<'py, PyAny>,
        sources: &Bound<'py, PyAny>,
        extra: &Bound<'py, PyDict>,
        forced_name: Option<&str>,
    ) -> Result<Sql<'py>> {
        let py = self.py;
        self.check_literal_context(extra)?;
        let cls = node.get_type();
        let registry = |key: &str| -> Result<_> {
            Ok(self
                .kinds
                .get_item(key)?
                .ok_or(Error::Unsupported)?
                .cast_exact::<PyDict>()?
                .get_item(&cls)?)
        };
        let (defaults, aggregate) = if let Some(defaults) = registry("literal_functions")? {
            (defaults, false)
        } else if let Some(defaults) = registry("literal_aggregates")? {
            (defaults, true)
        } else if kind.starts_with("Postgres") {
            let resolve = self
                .kinds
                .get_item(intern!(py, "postgres_defaults"))?
                .ok_or(Error::Unsupported)?;
            let defaults = resolve.call1((&cls,))?;
            let aggregate = defaults.cast_exact::<PyTuple>()?.len() == 4;
            (defaults, aggregate)
        } else {
            return Err(Error::Unsupported);
        };
        let defaults = defaults.cast_exact::<PyTuple>()?;
        if defaults.len() != if aggregate { 4 } else { 3 } {
            return Err(Error::Unsupported);
        }
        let context = extra.copy()?;
        let function = intern!(py, "function");
        if let Some(name) = forced_name {
            context.set_item(function, name)?;
        } else if !context.contains(function)? {
            let mut default = defaults.get_item(0)?;
            if default.is_none() && aggregate {
                // Statistical aggregates choose their SQL function at construction.
                default = node.getattr(function)?;
            }
            context.set_item(function, default)?;
        }
        let name = context.get_item(function)?.ok_or(Error::Unsupported)?;
        if !name.is_none() {
            let name = name.cast_exact::<PyString>()?.to_str()?;
            // Trigram distances use an infix operator with no function name.
            if !(identifier(name) || name.is_empty() && kind.starts_with("PostgresTrigram")) {
                return Err(Error::Unsupported);
            }
        }
        let base = defaults.get_item(1)?.cast_into_exact::<PyString>()?;
        let template = if kind == "JSONArray" && forced_name.is_none() {
            let text = if sources.is_empty()? {
                "%(function)s(%(expressions)s  RETURNING JSONB)"
            } else {
                "%(function)s(%(expressions)s NULL ON NULL RETURNING JSONB)"
            };
            PyString::new(py, text)
        } else {
            context
                .get_item(intern!(py, "template"))?
                .map(|t| t.cast_into_exact::<PyString>())
                .transpose()?
                .unwrap_or_else(|| base.clone())
        };
        let separator = context
            .get_item(intern!(py, "arg_joiner"))?
            .unwrap_or(defaults.get_item(2)?)
            .cast_into_exact::<PyString>()?;
        let filtered = if aggregate && self.version < (6, 0) {
            let wrapper = defaults.get_item(3)?.cast_into_exact::<PyString>()?;
            Some(wrapper.rem(&base)?.cast_into_exact::<PyString>()?)
        } else {
            None
        };
        let literal = Literal {
            context,
            template,
            separator,
            filtered,
        };
        if aggregate {
            return self.aggregate_call(kind, AggregateCall::Literal(literal), node, sources);
        }
        let args = self.join_args(kind, sources, literal.separator.to_str()?)?;
        literal.render(args)
    }

    fn pg_feature(&self, name: &str) -> Result<bool> {
        // Reading an uncached pg_version can open a synchronous connection.
        // The async pool supplies it before a PostgreSQL query is compiled.
        // The owning worker may use Django's lazy version lookup.
        if !self
            .connection
            .getattr(intern!(self.py, "__dict__"))?
            .contains(intern!(self.py, "pg_version"))?
            && !self
                .kinds
                .get_item(intern!(self.py, "worker_version"))?
                .ok_or(Error::Unsupported)?
                .call1((&self.connection,))?
                .is_truthy()?
        {
            return Err(Error::Unsupported);
        }
        Ok(self
            .connection
            .getattr(intern!(self.py, "features"))?
            .getattr(name)?
            .is_truthy()?)
    }

    // Resolve constants at the nearest Func, before outer expressions
    // compile. For instance, SUM(CAST(~Q(pk__in=[]))) must retain the cast.
    pub(super) fn function_arg(&self, arg: &Bound<'py, PyAny>) -> Result<Sql<'py>> {
        let py = self.py;
        match self.expr(arg) {
            Err(Error::Full) => self.constant(PyBool::new(py, true).as_any()),
            Err(Error::Empty) => {
                let Some(empty) = arg.getattr_opt(intern!(py, "empty_result_set_value"))? else {
                    return Err(Error::Empty);
                };
                if empty.is(py.NotImplemented()) {
                    return Err(Error::Empty);
                }
                self.constant(&empty)
            }
            other => other,
        }
    }

    pub(super) fn function_args(
        &self,
        kind: &str,
        sources: &Bound<'py, PyAny>,
    ) -> Result<Sql<'py>> {
        self.join_args(kind, sources, ", ")
    }

    fn join_args(
        &self,
        kind: &str,
        sources: &Bound<'py, PyAny>,
        separator: &str,
    ) -> Result<Sql<'py>> {
        let mut sql = Sql::default();
        for (index, item) in sources.try_iter()?.enumerate() {
            let arg = item?;
            if index != 0 {
                sql.text.push_str(separator);
            }
            if kind == "JSONArray" && self.kind(&arg)? != "Cast" {
                sql.append(self.cast(&arg, &arg.getattr(intern!(self.py, "output_field"))?)?);
                continue;
            }
            let mut part = self.function_arg(&arg)?;
            if matches!(kind, "Log" | "Mod" | "Round")
                && self.function_field_type(&arg)? == "FloatField"
            {
                // PostgreSQL has no two-argument float overloads.
                part = part.wrap();
                part.text.push_str("::numeric(1000, 15)");
            }
            sql.append(part);
        }
        Ok(sql)
    }

    fn function_field_type(&self, node: &Bound<'py, PyAny>) -> Result<String> {
        Ok(node
            .getattr(intern!(self.py, "output_field"))?
            .call_method0(intern!(self.py, "get_internal_type"))?
            .extract()?)
    }

    fn temporal_subtraction(&self, node: &Bound<'py, PyAny>) -> Result<Sql<'py>> {
        let lhs = node.getattr(intern!(self.py, "lhs"))?;
        let mut sql = self.expr(&lhs)?;
        sql.text.push_str(" - ");
        sql.append(self.expr(&node.getattr(intern!(self.py, "rhs"))?)?);
        match self.function_field_type(&lhs)?.as_str() {
            "DateField" => {
                // PostgreSQL subtracts dates in whole days. Django returns
                // a duration for all three temporal field types.
                sql.text = format!("(interval '1 day' * ({}))", sql.text);
                return Ok(sql);
            }
            "DateTimeField" => self.require_feature(
                "supports_temporal_subtraction",
                "This backend does not support DateTimeField subtraction.",
            )?,
            "TimeField" => self.require_feature(
                "supports_temporal_subtraction",
                "This backend does not support TimeField subtraction.",
            )?,
            _ => return Err(Error::Unsupported),
        }
        Ok(sql.wrap())
    }

    fn not_supported<T>(&self, message: &str) -> Result<T> {
        let error = self
            .kinds
            .get_item("NotSupportedError")?
            .ok_or(Error::Unsupported)?;
        Err(PyErr::from_value(error.call1((message,))?).into())
    }

    fn require_feature(&self, feature: &str, message: &str) -> Result<()> {
        let features = self.connection.getattr(intern!(self.py, "features"))?;
        if !features.getattr(feature)?.cast_exact::<PyBool>()?.is_true() {
            return self.not_supported(message);
        }
        Ok(())
    }

    fn window(&self, node: &Bound<'py, PyAny>) -> Result<Sql<'py>> {
        let py = self.py;
        self.require_feature(
            "supports_over_clause",
            "This backend does not support window expressions.",
        )?;
        let mut sql = self.expr(&node.getattr(intern!(py, "source_expression"))?)?;
        sql.text.push_str(" OVER (");
        let partition = node.getattr(intern!(py, "partition_by"))?;
        if !partition.is_none() {
            let expressions = self.expr(&partition)?;
            if !expressions.text.is_empty() {
                sql.text.push_str("PARTITION BY ");
                sql.append(expressions);
            }
        }
        for name in [intern!(py, "order_by"), intern!(py, "frame")] {
            let clause = node.getattr(name)?;
            if !clause.is_none() {
                let part = self.expr(&clause)?;
                if !part.text.is_empty() {
                    if !sql.text.ends_with('(') {
                        sql.text.push(' ');
                    }
                    sql.append(part);
                }
            }
        }
        sql.text.push(')');
        Ok(sql)
    }

    fn window_frame(&self, kind: &str, node: &Bound<'py, PyAny>) -> Result<Sql<'py>> {
        let py = self.py;
        let start = node
            .getattr(intern!(py, "start"))?
            .getattr(intern!(py, "value"))?;
        let end = node
            .getattr(intern!(py, "end"))?
            .getattr(intern!(py, "value"))?;
        let (frame, operation) = if kind == "RowRange" {
            ("ROWS", intern!(py, "window_frame_rows_start_end"))
        } else {
            ("RANGE", intern!(py, "window_frame_range_start_end"))
        };
        let ops = self.connection.getattr(intern!(py, "ops"))?;
        let attrs = ops.getattr(intern!(py, "__dict__"))?;
        if attrs.contains(operation)? || attrs.contains(intern!(py, "window_frame_value"))? {
            return Err(Error::Unsupported);
        }
        let number = |value: &Bound<'py, PyAny>| -> Option<Option<i64>> {
            if value.is_none() {
                Some(None)
            } else {
                Some(Some(value.cast_exact::<PyInt>().ok()?.extract().ok()?))
            }
        };
        let (start, end) = match (number(&start), number(&end)) {
            (Some(a), Some(b))
                if (kind == "RowRange" && !matches!((a,b), (Some(x), Some(y)) if x > y))
                    || a.unwrap_or_default() == 0 && b.unwrap_or_default() == 0 =>
            {
                (boundary(a, true), boundary(b, false))
            }
            // Keep the backend's own validation for out-of-range integers,
            // invalid bounds, and PostgreSQL's unbounded RANGE restriction.
            _ => ops
                .call_method1(operation, (start, end))?
                .extract::<(String, String)>()?,
        };
        let mut sql = Sql::new(format!("{frame} BETWEEN {start} AND {end}"));
        let exclusion = node.getattr(intern!(py, "exclusion"))?;
        if !exclusion.is_none() {
            self.require_feature(
                "supports_frame_exclusion",
                "This backend does not support window frame exclusions.",
            )?;
            let value = exclusion.getattr(intern!(py, "value"))?;
            let value = value.cast_exact::<PyString>()?.to_str()?;
            if !matches!(value, "CURRENT ROW" | "GROUP" | "TIES" | "NO OTHERS") {
                return Err(Error::Unsupported);
            }
            write!(sql.text, " EXCLUDE {value}").unwrap();
        }
        Ok(sql)
    }

    fn coalesce_text(&self, source: &Bound<'py, PyAny>) -> Result<Sql<'py>> {
        let py = self.py;
        let fields = self
            .kinds
            .get_item(intern!(py, "text_fields"))?
            .ok_or(Error::Unsupported)?;
        let field = source.getattr(intern!(py, "output_field"))?;
        let mut part = self.function_arg(source)?;
        if !field.is_instance(&fields)? {
            part = part.wrap();
            part.text.push_str("::text");
        }
        let mut sql = Sql::new("COALESCE(");
        sql.append(part);
        sql.text.push_str(", ");
        sql.bind(PyString::new(py, "").into_any());
        sql.text.push(')');
        Ok(sql)
    }

    fn concat_pair(&self, sources: &Bound<'py, PyAny>) -> Result<Sql<'py>> {
        let mut sql = Sql::new("(");
        for (index, arg) in sources.try_iter()?.enumerate() {
            if index != 0 {
                sql.text.push_str(" || ");
            }
            sql.append(self.coalesce_text(&arg?)?);
        }
        sql.text.push(')');
        Ok(sql)
    }

    fn json_object(&self, sources: &Bound<'py, PyAny>) -> Result<Sql<'py>> {
        self.require_feature(
            "has_json_object_function",
            "JSONObject() is not supported on this database backend.",
        )?;
        let native = self.pg_feature("is_postgresql_16")?;
        let mut sql = Sql::new(if native {
            "JSON_OBJECT"
        } else {
            "JSONB_BUILD_OBJECT"
        });
        sql.text.push('(');
        for (index, source) in sources.try_iter()?.enumerate() {
            let source = source?;
            if index != 0 {
                sql.text.push_str(if native && index % 2 == 1 {
                    " VALUE "
                } else {
                    ", "
                });
            }
            let part = if index % 2 == 0 {
                let mut key = self.function_arg(&source)?.wrap();
                key.text.push_str("::text");
                if native { key.wrap() } else { key }
            } else {
                self.function_arg(&source)?
            };
            sql.append(part);
        }
        if native {
            sql.text.push_str(" RETURNING JSONB");
        }
        sql.text.push(')');
        Ok(sql)
    }
}
