//! PostgreSQL ArrayField placeholders, transforms and comparisons.

use super::*;

impl<'py> Compiler<'py> {
    pub(super) fn array_type(&self, field: &Bound<'py, PyAny>) -> Result<String> {
        self.array_db_type(field, false)
    }

    fn array_db_type(&self, field: &Bound<'py, PyAny>, cast: bool) -> Result<String> {
        if self.kind(field)? != "PostgresArrayField" {
            return Err(Error::Unsupported);
        }
        let py = self.py;
        let method = if cast {
            intern!(py, "cast_db_type")
        } else {
            intern!(py, "db_type")
        };
        let ty = field
            .call_method1(method, (&self.connection,))?
            .extract::<String>()?;
        // SQL types are identifiers, unlike bound array values. Only allow
        // Django's single identifiers, common compound types, numeric
        // modifiers and one or more optional-size array dimensions.
        let Some((base, dimensions)) = ty.split_once('[') else {
            return Err(Error::Unsupported);
        };
        let base = if let Some((base, modifier)) = base.split_once('(') {
            let value = modifier.strip_suffix(')').ok_or(Error::Unsupported)?;
            if !value
                .bytes()
                .all(|c| c.is_ascii_digit() || c == b',' || c == b' ')
            {
                return Err(Error::Unsupported);
            }
            base
        } else {
            base
        };
        let mut chars = base.bytes();
        let identifier = chars.next().is_some_and(|c| c.is_ascii_lowercase())
            && chars.all(|c| c.is_ascii_lowercase() || c.is_ascii_digit() || c == b'_');
        if !(identifier || matches!(base, "double precision" | "timestamp with time zone"))
            || !dimensions.split('[').all(|dim| {
                dim.strip_suffix(']')
                    .is_some_and(|n| n.bytes().all(|c| c.is_ascii_digit()))
            })
        {
            return Err(Error::Unsupported);
        }
        Ok(ty)
    }

    pub(super) fn array_expr(&self, node: &Bound<'py, PyAny>, kind: &str) -> Result<Sql<'py>> {
        let py = self.py;
        let lhs = node.getattr(intern!(py, "lhs"))?;
        match kind {
            "PostgresArrayLenTransform" => {
                // Empty arrays have a zero length. SQL NULL must remain NULL.
                let value = self.expr(&lhs)?;
                let mut sql = Sql::new("CASE WHEN ");
                sql.append_ref(&value);
                sql.text
                    .push_str(" IS NULL THEN NULL ELSE coalesce(array_length(");
                sql.append(value);
                sql.text.push_str(", 1), 0) END");
                Ok(sql)
            }
            "PostgresIndexTransform" => {
                let mut sql = self.expr(&lhs)?;
                if !sql.text.ends_with(']') {
                    sql = sql.wrap();
                }
                sql.text.push('[');
                sql.bind(node.getattr(intern!(py, "index"))?);
                sql.text.push(']');
                Ok(sql)
            }
            "PostgresSliceTransform" => {
                let mut sql = self.expr(&lhs)?.wrap();
                let end = node.getattr(intern!(py, "end"))?;
                sql.text.push('[');
                sql.bind(node.getattr(intern!(py, "start"))?);
                sql.text.push(':');
                if !end.is_none() {
                    sql.bind(end);
                }
                sql.text.push(']');
                Ok(sql)
            }
            _ => self.array_comparison(node, &lhs, kind),
        }
    }

    fn array_comparison(
        &self,
        node: &Bound<'py, PyAny>,
        lhs: &Bound<'py, PyAny>,
        kind: &str,
    ) -> Result<Sql<'py>> {
        let py = self.py;
        let (name, op) = match kind {
            "PostgresArrayExact" => ("exact", "="),
            "PostgresArrayContains" => ("contains", "@>"),
            "PostgresArrayContainedBy" => ("contained_by", "<@"),
            "PostgresArrayOverlap" => ("overlap", "&&"),
            "PostgresArrayInLookup" => ("in", "IN"),
            _ => return Err(Error::Unsupported),
        };
        if !node.getattr(intern!(py, "lookup_name"))?.eq(name)?
            || node
                .getattr(intern!(py, "bilateral_transforms"))?
                .is_truthy()?
            || (!matches!(name, "exact" | "in")
                && !node.getattr(intern!(py, "postgres_operator"))?.eq(op)?)
        {
            return Err(Error::Unsupported);
        }
        let mut sql = self.lookup_lhs(lhs, &self.kind(lhs)?)?;
        let rhs = node.getattr(intern!(py, "rhs"))?;
        let direct = !rhs.hasattr(intern!(py, "as_sql"))?;
        if name == "in" {
            if direct {
                return self.batch_lookup(node, &rhs, name, sql);
            }
            if self.kind(&rhs)? == "ExpressionList" {
                let values = rhs.getattr(intern!(py, "source_expressions"))?;
                return self.batch_lookup(node, &values, name, sql);
            }
            self.in_database(&rhs)?;
        }
        write!(sql.text, " {op} ").unwrap();
        sql.append(self.lookup_rhs(node, &rhs, direct)?);
        if name != "in" {
            let field = lhs.getattr(intern!(py, "output_field"))?;
            let ty = self.array_db_type(&field, true)?;
            write!(sql.text, "::{ty}").unwrap();
        }
        Ok(sql)
    }
}
