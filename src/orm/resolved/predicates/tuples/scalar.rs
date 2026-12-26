//! Equivalent scalar predicates when the backend disables row comparisons.
//! Use Django's lookup constructors for field preparation. The scalar
//! predicates themselves go through the same renderer as ordinary filters.

use super::*;

impl<'py> Compiler<'py> {
    fn component(
        &self,
        op: &str,
        lhs: &Bound<'py, PyAny>,
        rhs: &Bound<'py, PyAny>,
    ) -> Result<Bound<'py, PyAny>> {
        let lookups = self
            .kinds
            .get_item(intern!(self.py, "scalar_lookups"))?
            .ok_or(Error::Unsupported)?;
        Ok(lookups.get_item(op)?.call1((lhs, rhs))?)
    }

    fn compare_row(
        &self,
        columns: &[Bound<'py, PyAny>],
        values: &[Bound<'py, PyAny>],
        name: &str,
    ) -> Result<Sql<'py>> {
        if columns.is_empty() || columns.len() != values.len() {
            return Err(Error::Unsupported);
        }
        let part =
            |i: usize, op: &str| self.lookup(&self.component(op, &columns[i], &values[i])?, false);
        if name == "exact" {
            let mut sql = part(0, name)?;
            for index in 1..columns.len() {
                sql.text.push_str(" AND ");
                sql.append(part(index, name)?);
            }
            return Ok(if columns.len() == 1 { sql } else { sql.wrap() });
        }
        let strict = match name {
            "lt" | "lte" => "lt",
            "gt" | "gte" => "gt",
            _ => return Err(Error::Unsupported),
        };
        // (a, b) >= (x, y) is a > x OR (a = x AND b >= y).
        // Build in occurrence order so the adapter and parameter order agree.
        let last = columns.len() - 1;
        let mut sql = Sql::default();
        for i in 0..last {
            sql.text.push('(');
            sql.append(part(i, strict)?);
            sql.text.push_str(" OR (");
            sql.append(part(i, "exact")?);
            sql.text.push_str(" AND ");
        }
        if name == strict {
            sql.append(part(last, strict)?);
        } else {
            // Django expands the inclusive final comparison as two
            // lookups. Each lookup owns its individually prepared value.
            sql.text.push('(');
            sql.append(part(last, strict)?);
            sql.text.push_str(" OR ");
            sql.append(part(last, "exact")?);
            sql.text.push(')');
        }
        for _ in 0..last {
            sql.text.push_str("))");
        }
        Ok(sql)
    }

    fn membership_exists(
        &self,
        columns: &[Bound<'py, PyAny>],
        rhs: &Bound<'py, PyAny>,
    ) -> Result<Sql<'py>> {
        let py = self.py;
        self.in_database(rhs)?;
        let child = self.nested(rhs)?;
        let selected = child.membership_columns()?;
        if columns.len() != selected.len() {
            return Err(Error::Unsupported);
        }
        let constraints = columns
            .iter()
            .zip(&selected)
            .map(|(left, right)| self.component("exact", left, right))
            .collect::<Result<Vec<_>>>()?;
        let q = self
            .kinds
            .get_item(intern!(py, "Q"))?
            .ok_or(Error::Unsupported)?;
        let predicate = q.call1(PyTuple::new(py, constraints)?)?;
        child
            .query
            .call_method1(intern!(py, "add_q"), (predicate,))?;
        let exists = self
            .kinds
            .get_item(intern!(py, "Exists"))?
            .ok_or(Error::Unsupported)?;
        self.subselect("Exists", &exists.call1((&child.query,))?)
    }

    pub(super) fn scalar_comparison(
        &self,
        columns: &[Bound<'py, PyAny>],
        rhs: &Bound<'py, PyAny>,
        name: &str,
        expression: bool,
    ) -> Result<Sql<'py>> {
        let py = self.py;
        if expression {
            return match (self.kind(rhs)?.as_str(), name) {
                ("Query", "in") => self.membership_exists(columns, rhs),
                ("ColPairs", _) => {
                    let values = rhs
                        .call_method0(intern!(py, "get_cols"))?
                        .extract::<Vec<_>>()?;
                    self.compare_row(columns, &values, name)
                }
                ("Tuple", _) => {
                    let values = rhs
                        .getattr(intern!(py, "source_expressions"))?
                        .extract::<Vec<_>>()?;
                    self.compare_row(columns, &values, name)
                }
                _ => Err(Error::Unsupported),
            };
        }
        let values = rhs.extract::<Vec<Bound<'py, PyAny>>>()?;
        if name != "in" {
            return self.compare_row(columns, &values, name);
        }
        let mut sql = Sql::default();
        let mut rows = 0;
        for row in values {
            let values = row.extract::<Vec<Bound<'py, PyAny>>>()?;
            if values.iter().any(|v| v.is_none()) {
                continue;
            }
            if rows != 0 {
                sql.text.push_str(" OR ");
            }
            sql.append(self.compare_row(columns, &values, "exact")?);
            rows += 1;
        }
        match rows {
            0 => Err(Error::Empty),
            1 => Ok(sql),
            _ => Ok(sql.wrap()),
        }
    }
}
