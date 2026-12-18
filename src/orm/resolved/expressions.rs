//! SQL for resolved Django expressions. Resolve identifiers from model
//! metadata and bind every data value separately in SQL occurrence order.

use super::*;

impl<'py> Compiler<'py> {
    #[inline]
    pub(super) fn expr(&self, node: &Bound<'py, PyAny>) -> Result<Sql<'py>> {
        self.expr_forwarding(node, None)
    }

    pub(super) fn col_sql(&self, node: &Bound<'py, PyAny>) -> Result<Sql<'py>> {
        let py = self.py;
        let alias = node.getattr(intern!(py, "alias"))?;
        let target = node.getattr(intern!(py, "target"))?;
        let column = target.getattr(intern!(py, "column"))?;
        let column = column.cast::<PyString>()?.to_str()?;
        if !alias.is_truthy()? {
            return Ok(Sql::new(self.alias(column)?));
        }
        let alias = alias.cast::<PyString>()?.to_str()?;
        let mut text = String::with_capacity(alias.len() + column.len() + 5);
        self.alias_into(&mut text, alias)?;
        text.push('.');
        self.alias_into(&mut text, column)?;
        Ok(Sql::new(text))
    }

    // A collapsed CASE can change the parameter container in Django 5.2 and
    // 6.0. Only callers that observe it supply a slot. Carry it through
    // forwarding wrappers, never into functions building their own arguments.
    pub(super) fn expr_forwarding(
        &self,
        node: &Bound<'py, PyAny>,
        forwarded: Option<&mut Option<bool>>,
    ) -> Result<Sql<'py>> {
        let _frame = self.enter()?;
        let py = self.py;
        let kind = self.kind(node)?;
        match kind.as_str() {
            "Col" => self.col_sql(node),
            "ColPairs" => self.list(&node.call_method0(intern!(py, "get_cols"))?),
            "Tuple" => Ok(self.list(&node.getattr(intern!(py, "source_expressions"))?)?.wrap()),
            "Value" => self.value(node),
            "ResolvedOuterRef" => Err(pyo3::exceptions::PyValueError::new_err(
                "This queryset contains a reference to an outer query and may only be used in a subquery.",
            ).into()),
            "DatabaseDefault" => {
                let features = self.connection.getattr(intern!(py, "features"))?;
                if features.getattr(intern!(py, "supports_default_keyword_in_insert"))?.is_truthy()? {
                    Ok(Sql::new("DEFAULT"))
                } else {
                    self.expr(&node.getattr(intern!(py, "expression"))?)
                }
            }

            "UserExpression" if self.extensions => self.user_expression(node),
            "Star" => Ok(Sql::new("*")),
            "Ref" => Ok(Sql::new(self.quote(&node.getattr(intern!(py, "refs"))?.extract::<String>()?))),
            "PositionRef" => Ok(Sql::new(node.getattr(intern!(py, "ordinal"))?.extract::<usize>()?.to_string())),
            "ExpressionWrapper" => self.expr_forwarding(&node.getattr(intern!(py, "expression"))?, forwarded),
            "OrderBy" => self.order_expr(node),
            "NothingNode" => Err(Error::Empty),
            "ExtraWhere" => {
                let items = node.getattr(intern!(py, "sqls"))?.extract::<Vec<String>>()?;
                let mut sql = Sql::new(items.iter().map(|s| format!("({s})")).collect::<Vec<_>>().join(" AND "));
                let params = node.getattr(intern!(py, "params"))?;
                if !params.is_none() {
                    sql.params = params.extract()?;
                }
                Ok(sql)
            }
            "RawSQL" => {
                let mut sql = Sql::new(node.getattr(intern!(py, "sql"))?.extract::<String>()?);
                sql.params = node.getattr(intern!(py, "params"))?.extract()?;
                Ok(sql.wrap())
            }
            "Cast" => {
                if node.getattr(intern!(py, "extra"))?.is_truthy()? {
                    return Err(Error::Unsupported);
                }
                let expressions = node.getattr(intern!(py, "source_expressions"))?;
                if expressions.len()? != 1 {
                    return Err(Error::Unsupported);
                }
                let field = node.getattr(intern!(py, "output_field"))?;
                self.cast(&expressions.get_item(0)?, &field)
            }
            "CombinedExpression" | "DurationExpression" => {
                let connector = node.getattr(intern!(py, "connector"))?.extract::<String>()?;
                if !matches!(connector.as_str(), "+" | "-" | "*" | "/" | "%%" | "^" | "|" | "&" | "#" | "<<" | ">>") {
                    return Err(Error::Unsupported);
                }
                let mut sql = self.expr(&node.getattr(intern!(py, "lhs"))?)?;
                write!(sql.text, " {connector} ").unwrap();
                sql.append(self.expr(&node.getattr(intern!(py, "rhs"))?)?);
                Ok(sql.wrap())
            }
            "NegatedExpression" => match self.expr_forwarding(&node.getattr(intern!(py, "expression"))?, forwarded) {
                Err(Error::Empty) => Ok(Sql::parameter(true.into_pyobject(py)?.to_owned().into_any())),
                other => {
                    let mut sql = Sql::new("NOT ");
                    sql.append(other?);
                    Ok(sql)
                }
            },
            "Case" => self.case_expr(node, forwarded),
            "LiteralCase" => self.literal_case(node),
            "When" => self.when_expr(node),
            "WhereNode" | "lookup" | "json_lookup" => self.predicate(node, kind.as_str()),
            "KeyTransform" | "KeyTextTransform" => self.json_key(node, kind == "KeyTextTransform"),
            "JSONNull" => self.json_null(node),
            "Query" | "Subquery" | "Exists" | "PostgresArraySubquery" => self.subselect(&kind, node),
            "PostgresArrayExact" | "PostgresArrayContains"
            | "PostgresArrayContainedBy" | "PostgresArrayOverlap" | "PostgresArrayInLookup"
            | "PostgresArrayLenTransform" | "PostgresIndexTransform" | "PostgresSliceTransform" => {
                self.array_expr(node, &kind)
            }
            "PostgresOperatorLookup" | "PostgresKeyTransform" | "PostgresDataContains" | "PostgresContainedBy"
            | "PostgresHasKey" | "PostgresHasKeys" | "PostgresHasAnyKeys" | "PostgresOverlap"
            | "PostgresRangeBoundary" | "PostgresRangeContains" | "PostgresDateTimeRangeContains"
            | "PostgresRangeContainedBy" | "PostgresFullyLessThan" | "PostgresFullGreaterThan"
            | "PostgresNotLessThan" | "PostgresNotGreaterThan" | "PostgresAdjacentToLookup" => {
                self.postgres_expr(node, &kind)
            }
            _ => self.function(&kind, node),
        }
    }

    fn value(&self, node: &Bound<'py, PyAny>) -> Result<Sql<'py>> {
        let py = self.py;
        let value = node.getattr(intern!(py, "value"))?;
        let field = node.getattr(intern!(py, "_output_field_or_none"))?;
        let for_save = !field.is_none() && node.getattr(intern!(py, "for_save"))?.is_truthy()?;
        self.field_value(value, &field, for_save)
    }

    pub(super) fn field_value(
        &self,
        mut value: Bound<'py, PyAny>,
        field: &Bound<'py, PyAny>,
        for_save: bool,
    ) -> Result<Sql<'py>> {
        let py = self.py;
        if !field.is_none() {
            let placeholder = field.hasattr(intern!(py, "get_placeholder_sql"))?
                || field.hasattr(intern!(py, "get_placeholder"))?;
            let cast = if placeholder {
                self.placeholder_cast(field)?
            } else {
                None
            };
            let method = if for_save {
                intern!(py, "get_db_prep_save")
            } else {
                intern!(py, "get_db_prep_value")
            };
            if !self.preview_values {
                value = field.call_method1(method, (value, &self.connection))?;
            }
            if placeholder {
                if value.hasattr(intern!(py, "as_sql"))? {
                    return Err(Error::Unsupported);
                }
                let mut sql = Sql::parameter(value);
                if let Some(ty) = cast {
                    write!(sql.text, "::{ty}").unwrap();
                }
                return Ok(sql);
            }
        }
        Ok(if value.is_none() {
            Sql::new("NULL")
        } else {
            Sql::parameter(value)
        })
    }

    pub(super) fn list(&self, items: &Bound<'py, PyAny>) -> Result<Sql<'py>> {
        let mut sql = Sql::default();
        for item in items.try_iter()? {
            if !sql.text.is_empty() {
                sql.text.push_str(", ");
            }
            sql.append(self.expr(&item?)?);
        }
        Ok(sql)
    }

    pub(super) fn cast(
        &self,
        node: &Bound<'py, PyAny>,
        field: &Bound<'py, PyAny>,
    ) -> Result<Sql<'py>> {
        let ty = field
            .call_method1(intern!(self.py, "cast_db_type"), (&self.connection,))?
            .extract::<String>()?;
        let mut sql = self.function_arg(node)?.wrap();
        write!(sql.text, "::{ty}").unwrap();
        Ok(sql)
    }

    fn when_expr(&self, node: &Bound<'py, PyAny>) -> Result<Sql<'py>> {
        let py = self.py;
        let template = node
            .getattr(intern!(py, "template"))?
            .cast_into_exact::<PyString>()?;
        let ordinary = template.to_str()? == "WHEN %(condition)s THEN %(result)s";
        if !ordinary && !self.literal_templates {
            return Err(Error::Unsupported);
        }
        let mut condition = self.expr(&node.getattr(intern!(py, "condition"))?)?;
        let result = self.expr(&node.getattr(intern!(py, "result"))?)?;
        if ordinary {
            condition.text.insert_str(0, "WHEN ");
            condition.text.push_str(" THEN ");
            condition.append(result);
        } else {
            let context = PyDict::new(py);
            context.set_item(intern!(py, "condition"), &condition.text)?;
            context.set_item(intern!(py, "result"), &result.text)?;
            condition.text = template.rem(context)?.extract()?;
            condition.params.extend(result.params);
        }
        Ok(condition)
    }

    // A resolved bulk UPDATE can mix expression assignments with a
    // column of literals. Reuse the adapted integer keys on every WHEN
    // and keep duplicates in input order. Only the IN filter is unique.
    fn literal_case(&self, node: &Bound<'py, PyAny>) -> Result<Sql<'py>> {
        let py = self.py;
        let model = self.query.getattr(intern!(py, "model"))?;
        let pk = model
            .getattr(intern!(py, "_meta"))?
            .getattr(intern!(py, "pk"))?;
        let column = pk.getattr(intern!(py, "column"))?;
        let mut sql = Sql::new(format!(
            "CASE {}",
            self.quote(column.cast_exact::<PyString>()?.to_str()?)
        ));
        let field = node.getattr(intern!(py, "output_field"))?;
        let keys = node
            .getattr(intern!(py, "keys"))?
            .cast_into_exact::<PyList>()?;
        let values = node
            .getattr(intern!(py, "values"))?
            .cast_into_exact::<PyList>()?;
        if keys.is_empty() || keys.len() != values.len() {
            return Err(Error::Unsupported);
        }
        if field.hasattr(intern!(py, "get_placeholder_sql"))?
            || field.hasattr(intern!(py, "get_placeholder"))?
        {
            return Err(Error::Unsupported);
        }
        let prepare = field.getattr(intern!(py, "get_db_prep_save"))?;
        sql.text.reserve(18 * keys.len());
        sql.params.reserve(2 * keys.len());
        for (key, value) in keys.iter().zip(values.iter()) {
            sql.text.push_str(" WHEN %s THEN ");
            sql.params.push(key);
            let adapted = prepare.call1((value, &self.connection))?;
            if adapted.is_none() {
                sql.text.push_str("NULL");
            } else {
                sql.bind(adapted);
            }
        }
        sql.text.push_str(" ELSE NULL END");
        self.unify_case(node, sql)
    }

    fn case_expr(
        &self,
        node: &Bound<'py, PyAny>,
        forwarded: Option<&mut Option<bool>>,
    ) -> Result<Sql<'py>> {
        let py = self.py;
        let context = self.expression_template(node, "CASE %(cases)s ELSE %(default)s END")?;
        let mut default = node.getattr(intern!(py, "default"))?;
        let items = node.getattr(intern!(py, "cases"))?;
        let joiner = node
            .getattr(intern!(py, "case_joiner"))?
            .cast_into_exact::<PyString>()?;
        let joiner = joiner.to_str()?;
        if joiner != " " && !self.literal_templates {
            return Err(Error::Unsupported);
        }
        let mut sql = Sql::new("CASE");
        for case in items.try_iter()? {
            let case = case?;
            match self.expr(&case) {
                Err(Error::Empty) => continue,
                Err(Error::Full) => {
                    default = case.getattr(intern!(py, "result"))?;
                    break;
                }
                item => {
                    sql.text
                        .push_str(if sql.text == "CASE" { " " } else { joiner });
                    sql.append(item?);
                }
            }
        }
        if sql.text == "CASE" {
            if items.is_truthy()? && self.version >= (6, 0) && self.kind(&default)? == "Value" {
                let field = default.getattr(intern!(py, "_output_field_or_none"))?;
                if !field.is_none() {
                    if let Some(tuple) = forwarded {
                        *tuple = Some(true); // Django 6 Cast returns a tuple.
                    }
                    return self.cast(&default, &field);
                }
            }
            let Some(tuple) = forwarded else {
                return self.expr(&default);
            };
            let sql = self.expr_forwarding(&default, Some(tuple))?;
            if tuple.is_none() {
                *tuple = Some(self.tuple_parameters(&default, &sql)?);
            }
            return Ok(sql);
        }
        let fallback = self.expr(&default)?;
        if let Some(context) = context {
            context
                .data
                .set_item(intern!(py, "cases"), &sql.text["CASE ".len()..])?;
            context
                .data
                .set_item(intern!(py, "default"), &fallback.text)?;
            sql.text = context.render()?;
            sql.params.extend(fallback.params);
        } else {
            sql.text.push_str(" ELSE ");
            sql.append(fallback);
            sql.text.push_str(" END");
        }
        self.unify_case(node, sql)
    }

    pub(super) fn unify_case(
        &self,
        node: &Bound<'py, PyAny>,
        mut sql: Sql<'py>,
    ) -> Result<Sql<'py>> {
        let py = self.py;
        let field = node.getattr(intern!(py, "_output_field_or_none"))?;
        if !field.is_none() {
            let internal = field
                .call_method0(intern!(py, "get_internal_type"))?
                .extract::<String>()?;
            if matches!(
                internal.as_str(),
                "GenericIPAddressField" | "IPAddressField" | "TimeField" | "UUIDField"
            ) {
                let ty = field
                    .call_method1(intern!(py, "db_type"), (&self.connection,))?
                    .extract::<String>()?;
                sql.text = format!(
                    "CAST({} AS {})",
                    sql.text,
                    ty.split('(').next().unwrap_or(&ty)
                );
            }
        }
        Ok(sql)
    }

    fn order_expr(&self, node: &Bound<'py, PyAny>) -> Result<Sql<'py>> {
        let py = self.py;
        let expression = node.getattr(intern!(py, "expression"))?;
        let suffix = self.order_suffix(node, false)?;
        let mut sql = Sql::default();
        if self.kind(&expression)? == "ColPairs" {
            for col in expression
                .call_method0(intern!(py, "get_cols"))?
                .try_iter()?
            {
                if !sql.text.is_empty() {
                    sql.text.push_str(", ");
                }
                sql.append(self.expr(&col?)?);
                sql.text.push_str(suffix);
            }
        } else {
            sql = self.expr(&expression)?;
            sql.text.push_str(suffix);
        }
        Ok(sql)
    }

    pub(super) fn order_suffix(
        &self,
        node: &Bound<'py, PyAny>,
        reverse: bool,
    ) -> Result<&'static str> {
        let py = self.py;
        let desc = node.getattr(intern!(py, "descending"))?.is_truthy()? ^ reverse;
        let first = node.getattr(intern!(py, "nulls_first"))?.is_truthy()?;
        let last = node.getattr(intern!(py, "nulls_last"))?.is_truthy()?;
        Ok(
            match (
                desc,
                if reverse { last } else { first },
                if reverse { first } else { last },
            ) {
                (true, true, _) => " DESC NULLS FIRST",
                (true, _, true) => " DESC NULLS LAST",
                (true, _, _) => " DESC",
                (false, true, _) => " ASC NULLS FIRST",
                (false, _, true) => " ASC NULLS LAST",
                _ => " ASC",
            },
        )
    }
}
