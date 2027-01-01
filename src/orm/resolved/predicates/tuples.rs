//! PostgreSQL row comparisons for composite primary keys and related
//! columns. Each element is prepared against its own field.

use super::*;

mod scalar;

impl<'py> Compiler<'py> {
    pub(super) fn tuple_lookup(
        &self,
        node: &Bound<'py, PyAny>,
        rhs: &Bound<'py, PyAny>,
        name: &str,
    ) -> Result<Sql<'py>> {
        let py = self.py;
        let features = self.connection.getattr(intern!(py, "features"))?;
        let metadata = self
            .kinds
            .get_item(intern!(py, "tuple_columns"))?
            .ok_or(Error::Unsupported)?
            .call1((node, &features))?;
        let metadata = metadata.cast_exact::<PyTuple>()?;
        let columns = metadata.get_item(0)?.extract::<Vec<Bound<'py, PyAny>>>()?;
        if columns.is_empty() {
            return Err(Error::Unsupported);
        }
        let related = metadata.get_item(1)?.is_truthy()?;
        let keys = metadata.get_item(2)?;
        let rhs = if keys.is_none() { rhs } else { &keys };
        let expression = rhs.hasattr(intern!(py, "as_sql"))?;
        // RelatedLookupMixin delegates only IN subqueries to TupleIn.
        if related && expression && name != "in" {
            return Err(PyValueError::new_err(format!(
                "'{name}' doesn't support multi-column subqueries."
            ))
            .into());
        }
        if name == "isnull" {
            // A previous Django compilation can have normalized the
            // RelatedIsNull RHS on a shared lookup to a one-element tuple.
            let null = if related && let Ok(values) = rhs.cast_exact::<PyTuple>() {
                if values.len() != 1 {
                    return Err(Error::Unsupported);
                }
                is_null_rhs(&values.get_item(0)?)?
            } else {
                is_null_rhs(rhs)?
            };
            let mut sql = Sql::default();
            for (i, column) in columns.iter().enumerate() {
                if i > 0 {
                    sql.text.push_str(if null { " OR " } else { " AND " });
                }
                sql.append(self.resolved_lhs(column, &self.kind(column)?)?);
                sql.text
                    .push_str(if null { " IS NULL" } else { " IS NOT NULL" });
            }
            return Ok(if columns.len() > 1 { sql.wrap() } else { sql });
        }
        let rhs_kind = expression.then(|| self.kind(rhs)).transpose()?;
        let subquery = rhs_kind.as_deref() == Some("Query");
        if name != "in"
            && let Some(kind) = rhs_kind.as_deref()
            && !matches!(kind, "ColPairs" | "Query")
        {
            // TupleLookupMixin.process_rhs compiles the operand first. An
            // unresolved outer reference must raise its own error before
            // rejecting a scalar in place of a composite expression. This
            // validation also precedes the scalar row-comparison fallback.
            self.expr(rhs)?;
            return Err(PyValueError::new_err(
                "Composite field lookups only work with composite expressions.",
            )
            .into());
        }
        if subquery
            && self.version >= (6, 0)
            && matches!(name, "lt" | "lte" | "gt" | "gte")
            && rhs.getattr(intern!(py, "subquery"))?.is_truthy()?
            && !features
                .getattr(intern!(py, "supports_tuple_comparison_against_subquery"))?
                .is_truthy()?
        {
            let error = self
                .kinds
                .get_item(intern!(py, "NotSupportedError"))?
                .ok_or(Error::Unsupported)?;
            let message = format!(
                "\"{name}\" cannot be used to target composite fields through subqueries on this backend"
            );
            return Err(PyErr::from_value(error.call1((message,))?).into());
        }
        let scalar = !features
            .getattr(intern!(py, "supports_tuple_lookups"))?
            .is_truthy()?;
        // TupleExact keeps a Query as a row comparison. TupleIn rewrites
        // only a Query to EXISTS, leaving explicit Subquery expressions
        // with their original projection and IN semantics.
        let keep_row = matches!(
            (name, rhs_kind.as_deref()),
            ("exact", Some("Query")) | ("in", Some("Subquery"))
        );
        if scalar && !keep_row {
            let sql = self.scalar_comparison(&columns, rhs, name, expression)?;
            if !keys.is_none() && name != "in" {
                node.setattr(intern!(py, "rhs"), rhs)?;
            }
            return Ok(sql);
        }
        let mut sql = Sql::new("(");
        for (i, column) in columns.iter().enumerate() {
            if i > 0 {
                sql.text.push_str(", ");
            }
            sql.append(self.resolved_lhs(column, &self.kind(column)?)?);
        }
        sql.text.push(')');
        sql.text.push_str(comparison(name)?);
        if expression {
            if name == "in" {
                self.in_database(rhs)?;
            }
            let value = match rhs_kind.as_deref() {
                Some("ColPairs") if name != "in" => self.expr(rhs)?.wrap(),
                Some("Query" | "Subquery") => self.expr(rhs)?,
                _ => return Err(Error::Unsupported),
            };
            sql.append(value);
            return Ok(sql);
        }
        if related && keys.is_none() {
            // Related lookups defer tuple validation until SQL generation.
            // Django normalizes each scalar to a one-element tuple.
            let width = |value: &Bound<'py, PyAny>| {
                value.cast_exact::<PyTuple>().map_or(1, |row| row.len())
            };
            let expected = columns.len();
            let invalid = if name == "in" {
                if !(rhs.is_exact_instance_of::<PyTuple>() || rhs.is_exact_instance_of::<PyList>())
                {
                    return Err(Error::Unsupported);
                }
                let mut invalid = false;
                for value in rhs.try_iter()? {
                    if width(&value?) != expected {
                        invalid = true;
                        break;
                    }
                }
                invalid
            } else {
                width(rhs) != expected
            };
            if invalid {
                let field = node
                    .getattr(intern!(py, "lhs"))?
                    .getattr(intern!(py, "field"))?
                    .getattr(intern!(py, "name"))?
                    .repr()?;
                let each = if name == "in" { " each" } else { "" };
                return Err(PyValueError::new_err(format!(
                    "'{name}' lookup of {field} must have {expected} elements{each}"
                ))
                .into());
            }
        }
        if !(rhs.is_exact_instance_of::<PyTuple>() || rhs.is_exact_instance_of::<PyList>()) {
            return Err(Error::Unsupported);
        }
        if name == "in" {
            let mut empty = true;
            sql.text.push('(');
            for row in rhs.try_iter()? {
                let row = row?;
                let Some(values) = self.tuple_values(&columns, &row, related, true)? else {
                    continue;
                };
                if !empty {
                    sql.text.push_str(", ");
                }
                empty = false;
                sql.append(values);
            }
            if empty {
                return Err(Error::Empty);
            }
            sql.text.push(')');
        } else {
            sql.append(
                self.tuple_values(&columns, rhs, related, false)?
                    .ok_or(Error::Unsupported)?,
            );
            if !keys.is_none() {
                // RelatedLookupMixin stores its normalized scalar tuple on
                // the lookup. RelatedIn reads each instance on every compile.
                node.setattr(intern!(py, "rhs"), rhs)?;
            }
        }
        Ok(sql)
    }

    fn tuple_values(
        &self,
        columns: &[Bound<'py, PyAny>],
        row: &Bound<'py, PyAny>,
        related: bool,
        membership: bool,
    ) -> Result<Option<Sql<'py>>> {
        if !(row.is_exact_instance_of::<PyTuple>()
            || (!related && row.is_exact_instance_of::<PyList>()))
        {
            return Err(Error::Unsupported);
        }
        let values = row.extract::<Vec<Bound<'py, PyAny>>>()?;
        if values.len() != columns.len() {
            return Err(Error::Unsupported);
        }
        // TupleIn preserves duplicates and drops the whole row if any
        // of its elements is NULL.
        if membership && values.iter().any(|value| value.is_none()) {
            return Ok(None);
        }
        let mut sql = Sql::new("(");
        for (i, (column, value)) in columns.iter().zip(values).enumerate() {
            if i > 0 {
                sql.text.push_str(", ");
            }
            if value.hasattr(intern!(self.py, "as_sql"))? {
                sql.append(self.expr(&value)?);
            } else {
                let field = column.getattr(intern!(self.py, "output_field"))?;
                sql.append(self.field_value(value, &field, false)?);
            }
        }
        sql.text.push(')');
        Ok(Some(sql))
    }
}
