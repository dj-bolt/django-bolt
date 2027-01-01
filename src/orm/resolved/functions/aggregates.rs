//! Aggregate arguments, ordering, and filtering have distinct compilation
//! and parameter order. Resolve conditions first, then append parameters in
//! their final SQL order.

use super::*;

impl<'py> Compiler<'py> {
    pub(super) fn aggregate_call(
        &self,
        kind: &str,
        call: AggregateCall<'_, 'py>,
        node: &Bound<'py, PyAny>,
        sources: &Bound<'py, PyAny>,
    ) -> Result<Sql<'py>> {
        let py = self.py;
        let distinct = node.getattr(intern!(py, "distinct"))?.is_truthy()?;
        if distinct
            && self.version >= (6, 0)
            && sources.len()? > 1
            && !self
                .connection
                .getattr(intern!(py, "features"))?
                .getattr(intern!(py, "supports_aggregate_distinct_multiple_argument"))?
                .is_truthy()?
        {
            let name = node.getattr(intern!(py, "name"))?.str()?;
            return self.not_supported(&format!(
                "{name} does not support distinct with multiple expressions on this database backend."
            ));
        }
        let distinct_sql = if distinct { "DISTINCT " } else { "" };
        // Until Django 6, OrderableAggMixin used an OrderByList and a
        // template containing a literal space, including for empty lists.
        let legacy = self.version < (6, 0)
            && matches!(
                kind,
                "PostgresArrayAgg" | "PostgresJSONBAgg" | "PostgresStringAgg"
            );
        let mut ordering = None;
        if self.version >= (6, 0) || legacy {
            let order = node.getattr(intern!(py, "order_by"))?;
            if !order.is_none() {
                ordering = Some(self.expr(&order)?);
            }
        }
        let filter = node.getattr(intern!(py, "filter"))?;
        let mut suffix = None;
        let mut condition = None;
        if !filter.is_none() {
            let features = self.connection.getattr(intern!(py, "features"))?;
            if !features
                .getattr(intern!(py, "supports_aggregate_filter_clause"))?
                .is_truthy()?
            {
                let predicate = if self.version >= (6, 0) {
                    filter.getattr(intern!(py, "condition"))?
                } else {
                    filter
                };
                let mut compiled = self.expr(&predicate);
                if legacy {
                    // OrderableAggMixin collects source, ordering and filter
                    // bindings separately, even when the SQL uses CASE.
                    match &mut compiled {
                        Ok(value) => {
                            suffix = Some(Sql {
                                text: String::new(),
                                params: std::mem::take(&mut value.params),
                            });
                        }
                        Err(Error::Empty) => return Err(Error::Empty),
                        _ => {}
                    }
                }
                condition = Some(compiled);
            } else if self.version >= (6, 0) {
                suffix = Some(self.expr(&filter)?);
            } else {
                match self.expr(&filter) {
                    Err(Error::Full) => {}
                    result => suffix = Some(result?),
                }
            }
        }
        let separator = match &call {
            AggregateCall::Named(_) => ", ",
            AggregateCall::Literal(t) => t.separator.to_str()?,
        };
        let rewritten = condition.is_some();
        let args = self.aggregate_args(sources, separator, condition, legacy)?;
        let function = match call {
            AggregateCall::Named(function) => function,
            AggregateCall::Literal(mut t) => {
                t.context.set_item(intern!(py, "distinct"), distinct_sql)?;
                if self.version >= (6, 0) || legacy {
                    t.context.set_item(
                        intern!(py, "order_by"),
                        ordering.as_ref().map_or("", |v| v.text.as_str()),
                    )?;
                }
                if self.version >= (6, 0) {
                    t.context.set_item(
                        intern!(py, "filter"),
                        suffix.as_ref().map_or("", |v| v.text.as_str()),
                    )?;
                } else if !rewritten && let Some(filter) = &suffix {
                    t.template = t.filtered.take().ok_or(Error::Unsupported)?;
                    t.context.set_item(intern!(py, "filter"), &filter.text)?;
                }
                let mut sql = t.render(args)?;
                // Django collects parameters in source, ordering, filter order
                // even when an explicit template omits or repeats a slot.
                for fragment in [ordering, suffix].into_iter().flatten() {
                    sql.params.extend(fragment.params);
                }
                return Ok(sql);
            }
        };
        let mut sql = Sql::new(format!("{function}({distinct_sql}"));
        sql.append(args);
        if legacy {
            sql.text.push(' ');
        }
        if let Some(order) = ordering {
            sql.append(order);
        }
        sql.text.push(')');
        if let Some(filter) = suffix {
            if self.version < (6, 0) && !rewritten {
                sql.text.push_str(" FILTER (WHERE ");
                sql.append(filter);
                sql.text.push(')');
            } else {
                sql.append(filter);
            }
        }
        Ok(sql)
    }

    fn aggregate_args(
        &self,
        sources: &Bound<'py, PyAny>,
        separator: &str,
        mut condition: Option<Result<Sql<'py>>>,
        legacy: bool,
    ) -> Result<Sql<'py>> {
        let mut sql = Sql::default();
        for (index, item) in sources.try_iter()?.enumerate() {
            let arg = item?;
            if index != 0 {
                sql.text.push_str(separator);
            }
            // Without FILTER only the first source becomes a CASE expression.
            // Django 5.2's OrderableAggMixin compiles sources directly for
            // bindings. Empty/full results escape the entire aggregate there,
            // before Func can substitute NULL/TRUE for a single argument.
            let part = match condition.take() {
                Some(predicate) => self.aggregate_case(&arg, predicate, legacy)?,
                None if legacy => self.expr(&arg)?,
                None => self.function_arg(&arg)?,
            };
            sql.append(part);
        }
        if condition.is_some() {
            return Err(Error::Unsupported);
        }
        Ok(sql)
    }

    fn aggregate_case(
        &self,
        arg: &Bound<'py, PyAny>,
        condition: Result<Sql<'py>>,
        legacy: bool,
    ) -> Result<Sql<'py>> {
        let predicate = match condition {
            Err(Error::Empty) => return Ok(Sql::new("NULL")),
            Err(Error::Full) => None,
            result => Some(result?),
        };
        // An unconditional WHEN makes its result the CASE default. Since
        // Django 6 a typed Value in that position retains an explicit cast.
        if predicate.is_none() && self.version >= (6, 0) && self.kind(arg)? == "Value" {
            let field = arg.getattr(intern!(self.py, "_output_field_or_none"))?;
            if !field.is_none() {
                return self.cast(arg, &field);
            }
        }
        let source = match self.expr(arg) {
            // An empty WHEN is discarded along with the condition's bindings.
            // An empty default, in contrast, propagates out of the CASE.
            Err(Error::Empty) if !legacy && predicate.is_some() => return Ok(Sql::new("NULL")),
            Err(Error::Full) if !legacy => {
                return self.constant(PyBool::new(self.py, true).as_any());
            }
            result => result?,
        };
        let Some(predicate) = predicate else {
            return Ok(source);
        };
        let mut case = Sql::new("CASE WHEN ");
        case.append(predicate);
        case.text.push_str(" THEN ");
        case.append(source);
        case.text.push_str(" ELSE NULL END");
        self.unify_case(arg, case)
    }
}
