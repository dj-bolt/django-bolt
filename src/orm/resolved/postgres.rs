//! PostgreSQL range and hstore types and their operator expressions.

use super::*;

impl<'py> Compiler<'py> {
    pub(super) fn range_type(&self, field: &Bound<'py, PyAny>) -> Result<&'static str> {
        match self.kind(field)?.as_str() {
            "PostgresIntegerRangeField" => Ok("int4range"),
            "PostgresBigIntegerRangeField" => Ok("int8range"),
            "PostgresDecimalRangeField" => Ok("numrange"),
            "PostgresDateRangeField" => Ok("daterange"),
            "PostgresDateTimeRangeField" => Ok("tstzrange"),
            _ => Err(Error::Unsupported),
        }
    }

    pub(super) fn placeholder_cast(&self, field: &Bound<'py, PyAny>) -> Result<Option<String>> {
        match self.kind(field)?.as_str() {
            "BinaryField" => {
                let guard = self
                    .kinds
                    .get_item(intern!(self.py, "binary_placeholder"))?
                    .ok_or(Error::Unsupported)?;
                if !guard.call1((&self.connection,))?.is_truthy()? {
                    return Err(Error::Unsupported);
                }
                Ok(None)
            }
            "PostgresArrayField" => Ok(Some(self.array_type(field)?)),
            _ => Ok(Some(self.range_type(field)?.to_owned())),
        }
    }

    pub(super) fn postgres_expr(&self, node: &Bound<'py, PyAny>, kind: &str) -> Result<Sql<'py>> {
        let py = self.py;
        if kind == "PostgresRangeBoundary" {
            let lower = node.getattr(intern!(py, "lower"))?.extract::<String>()?;
            let upper = node.getattr(intern!(py, "upper"))?.extract::<String>()?;
            return Ok(Sql::new(match (lower.as_str(), upper.as_str()) {
                ("[", ")") => "'[)'",
                ("[", "]") => "'[]'",
                ("(", ")") => "'()'",
                ("(", "]") => "'(]'",
                _ => return Err(Error::Unsupported),
            }));
        }
        let lhs = node.getattr(intern!(py, "lhs"))?;
        if kind == "PostgresKeyTransform" {
            let mut sql = self.expr(&lhs)?;
            sql.text.push_str(" -> ");
            sql.bind(node.getattr(intern!(py, "key_name"))?);
            return Ok(sql.wrap());
        }
        let op = match kind {
            "PostgresOperatorLookup" => {
                // ExclusionConstraint.validate() sets an operator per lookup.
                // Only render Django's known range operators as SQL tokens.
                self.guard_lookup(node, Some("postgres_operator"))?;
                let operator = node.getattr(intern!(py, "postgres_operator"))?;
                let operator = operator.cast_exact::<PyString>()?.to_str()?;
                ["=", "<>", "@>", "<@", "&&", "<<", ">>", "&>", "&<", "-|-"]
                    .into_iter()
                    .find(|&op| op == operator)
                    .ok_or(Error::Unsupported)?
            }
            "PostgresDataContains" | "PostgresRangeContains" | "PostgresDateTimeRangeContains" => {
                "@>"
            }
            "PostgresContainedBy" | "PostgresRangeContainedBy" => "<@",
            "PostgresOverlap" => "&&",
            "PostgresHasKey" => "?",
            "PostgresHasKeys" => "?&",
            "PostgresHasAnyKeys" => "?|",
            "PostgresFullyLessThan" => "<<",
            "PostgresFullGreaterThan" => ">>",
            "PostgresNotLessThan" => "&>",
            "PostgresNotGreaterThan" => "&<",
            "PostgresAdjacentToLookup" => "-|-",
            _ => return Err(Error::Unsupported),
        };
        if !node.getattr(intern!(py, "postgres_operator"))?.eq(op)?
            || node
                .getattr(intern!(py, "bilateral_transforms"))?
                .is_truthy()?
        {
            return Err(Error::Unsupported);
        }
        let mut sql = self.lookup_lhs(&lhs, &self.kind(&lhs)?)?;
        let rhs = node.getattr(intern!(py, "rhs"))?;
        let direct = !rhs.hasattr(intern!(py, "as_sql"))?;
        let mut cast = None;
        let mut raw_date = false;
        if kind == "PostgresDateTimeRangeContains" {
            let field = lhs.getattr(intern!(py, "output_field"))?;
            let check = self
                .kinds
                .get_item(intern!(py, "range_date"))?
                .ok_or(Error::Unsupported)?;
            let (date, needs_cast) = check.call1((&rhs, &field))?.extract::<(bool, bool)>()?;
            raw_date = date;
            if needs_cast {
                let (key, ty) = match self.range_type(&field)? {
                    "daterange" => ("DateField", "date"),
                    "tstzrange" => ("DateTimeField", "timestamp with time zone"),
                    _ => return Err(Error::Unsupported),
                };
                if !self
                    .connection
                    .getattr(intern!(py, "data_types"))?
                    .get_item(key)?
                    .eq(ty)?
                {
                    return Err(Error::Unsupported);
                }
                cast = Some(ty);
            }
        } else if kind == "PostgresRangeContainedBy" {
            let field = lhs.getattr(intern!(py, "output_field"))?;
            let ty = field
                .call_method1(intern!(py, "cast_db_type"), (&self.connection,))?
                .extract::<String>()?;
            let name = ty.split('(').next().ok_or(Error::Unsupported)?;
            let (suffix, range) = match name {
                "smallint" => ("::integer", "int4range"),
                "integer" => ("", "int4range"),
                "bigint" => ("", "int8range"),
                "double precision" => ("::numeric", "numrange"),
                "numeric" => ("", "numrange"),
                "date" => ("", "daterange"),
                "timestamp with time zone" => ("", "tstzrange"),
                _ => return Err(Error::Unsupported),
            };
            let mapping = node.getattr(intern!(py, "type_mapping"))?;
            if !mapping
                .cast_exact::<PyDict>()?
                .get_item(name)?
                .ok_or(Error::Unsupported)?
                .eq(range)?
            {
                return Err(Error::Unsupported);
            }
            sql.text.push_str(suffix);
            cast = Some(range);
        }
        write!(sql.text, " {op} ").unwrap();
        sql.append(if raw_date {
            // DateTimeRangeContains promotes date literals to Value. Keep
            // the same field adapters without mutating the shared lookup.
            self.constant(&rhs)?
        } else {
            self.lookup_rhs(node, &rhs, direct)?
        });
        if let Some(ty) = cast {
            write!(sql.text, "::{ty}").unwrap();
        }
        Ok(sql)
    }
}
