//! Resolve Django scalar expressions to trusted columns, operators and values.
//! Keep aliases expanded so the same expression can be used outside SELECT.

use super::plan::{Kind, Schema};
use super::value::{Scalar, string};
use pyo3::prelude::*;
use pyo3::types::{PyBool, PyFloat, PyInt, PyString, PyTuple};
use std::sync::Arc;

#[derive(PartialEq, Eq)]
pub(super) struct Expression {
    pub sql: String,
    params: Vec<Arc<Scalar>>,
    pub kind: Option<Kind>,
    pub field: Option<usize>,
    pub paths: u64,
    // Cap both depth and expansion. F("x") + F("x") can double at each step.
    nodes: usize,
}

fn numeric(kind: Kind) -> Option<Kind> {
    match kind {
        Kind::Float | Kind::Decimal => Some(kind),
        integer if integer.is_integer() => Some(Kind::Int4),
        _ => None,
    }
}

fn combined(lhs: Option<Kind>, op: &str, rhs: Option<Kind>) -> Option<Kind> {
    // Django keeps PositiveIntegerField bounds for these pairs except on subtraction.
    if op != "-" && lhs == Some(Kind::Positive4) && rhs == lhs {
        return lhs;
    }
    let left = numeric(lhs.or(rhs)?)?;
    let right = numeric(rhs.or(lhs)?)?;
    if left == right {
        return Some(left);
    }
    if op == "^" {
        return None;
    }
    match (left, right) {
        (Kind::Int4, other) | (other, Kind::Int4) => Some(other),
        _ => None,
    }
}

impl Expression {
    pub fn column(schema: &Schema, field: usize) -> Option<Arc<Self>> {
        let kind = schema.fields.get(field)?.kind;
        (kind != Kind::Other).then(|| {
            Arc::new(Self {
                sql: schema.columns[field].clone(),
                params: vec![],
                kind: Some(kind),
                field: Some(field),
                paths: schema.joins.as_ref().map_or(0, |j| j.path(field)),
                nodes: 1,
            })
        })
    }

    fn literal(value: &Bound<'_, PyAny>) -> Option<Arc<Self>> {
        let (kind, sql, params) = if value.is_none() {
            (None, "NULL", vec![])
        } else {
            let kind = if value.is_exact_instance_of::<PyInt>() {
                Kind::Int4
            } else if value.is_exact_instance_of::<PyFloat>() {
                Kind::Float
            } else if value.is_exact_instance_of::<PyBool>() {
                Kind::Bool
            } else if value.is_exact_instance_of::<PyString>() {
                Kind::Text
            } else {
                return None;
            };
            (Some(kind), "%s", vec![Arc::new(Scalar::read(kind, value)?)])
        };
        Some(Arc::new(Self {
            sql: sql.to_owned(),
            params,
            kind,
            field: None,
            paths: 0,
            nodes: 1,
        }))
    }

    pub fn comparison(lhs: &Self, operator: &'static str, rhs: &Self) -> Option<Arc<Self>> {
        // A lookup with an unresolved F() wraps numeric literals in Value().
        // Preserve those parameters even outside the other column's range.
        for input in [lhs, rhs] {
            if input.nodes != 1
                || !(input.kind?.is_integer()
                    || (input.field.is_none() && input.kind == Some(Kind::Float)))
            {
                return None;
            }
        }
        let sql = if rhs.field.is_some() {
            format!("{}{operator}({})", lhs.sql, rhs.sql)
        } else {
            format!("{}{operator}{}", lhs.sql, rhs.sql)
        };
        Some(Arc::new(Self {
            sql,
            params: lhs.params.iter().chain(&rhs.params).cloned().collect(),
            kind: Some(Kind::Bool),
            field: None,
            paths: lhs.paths | rhs.paths,
            nodes: 3,
        }))
    }

    pub fn literal_only(&self) -> bool {
        self.nodes == 1 && self.field.is_none()
    }

    pub fn parse(
        item: &Bound<'_, PyTuple>,
        resolve: &dyn Fn(&str) -> Option<Arc<Self>>,
    ) -> Option<Arc<Self>> {
        Self::node(item, resolve, 0)
    }

    fn node(
        item: &Bound<'_, PyTuple>,
        resolve: &dyn Fn(&str) -> Option<Arc<Self>>,
        depth: usize,
    ) -> Option<Arc<Self>> {
        if depth > 12 || !item.is_exact_instance_of::<PyTuple>() {
            return None;
        }
        let tag = item.get_item(0).ok()?;
        match (string(&tag)?, item.len()) {
            ("F", 2) => resolve(string(&item.get_item(1).ok()?)?),
            ("V", 2) => Self::literal(&item.get_item(1).ok()?),
            (op @ ("+" | "-" | "*" | "/" | "%%" | "^"), 3) => {
                let child = |i| {
                    Self::node(
                        item.get_item(i).ok()?.cast_exact::<PyTuple>().ok()?,
                        resolve,
                        depth + 1,
                    )
                };
                let lhs = child(1)?;
                let rhs = child(2)?;
                let nodes = lhs.nodes + rhs.nodes + 1;
                if nodes > 256 {
                    return None;
                }
                let kind = combined(lhs.kind, op, rhs.kind)?;
                Some(Arc::new(Self {
                    sql: format!("({} {op} {})", lhs.sql, rhs.sql),
                    params: lhs.params.iter().chain(&rhs.params).cloned().collect(),
                    kind: Some(kind),
                    field: None,
                    paths: lhs.paths | rhs.paths,
                    nodes,
                }))
            }
            _ => None,
        }
    }

    pub fn bind<'py>(
        &self,
        integers: &Bound<'py, PyTuple>,
        binds: &mut Vec<Bound<'py, PyAny>>,
    ) -> PyResult<()> {
        for value in &self.params {
            // Integer literals are Django Value(..., output_field=IntegerField()).
            binds.push(value.bind(Kind::Int4, integers)?);
        }
        Ok(())
    }
}

pub(super) type SqlParams<'py> = (String, Vec<Bound<'py, PyAny>>);

/// Scalar in an UPDATE. No aliases or expressions referring to other tables.
pub(super) fn scalar<'py>(
    schema: &Schema,
    expression: &Bound<'py, PyTuple>,
    integers: &Bound<'py, PyTuple>,
) -> PyResult<Option<SqlParams<'py>>> {
    let Some(expr) = Expression::parse(expression, &|name| {
        Expression::column(schema, schema.find(name)?)
    }) else {
        return Ok(None);
    };
    let mut params = vec![];
    expr.bind(integers, &mut params)?;
    Ok(Some((expr.sql.clone(), params)))
}

#[cfg(test)]
mod tests {
    use super::super::plan::Field;
    use super::*;

    fn schema() -> Schema {
        Schema::new(
            "invoice".into(),
            vec![Field {
                name: "id".into(),
                attname: "id".into(),
                column: "key with spaces".into(),
                kind: Kind::Auto,
                nullable: false,
            }],
            0,
            vec![],
            (6, 1),
        )
        .unwrap()
    }

    #[test]
    fn expression_operators_and_column_names_are_resolved() -> PyResult<()> {
        Python::initialize();
        Python::attach(|py| {
            let schema = schema();
            let adapters = py
                .eval(c"(int,int,int)", None, None)?
                .cast_into::<PyTuple>()?;
            let input = py
                .eval(c"('-', ('V', 7), ('+', ('F', 'pk'), ('V', 1)))", None, None)?
                .cast_into::<PyTuple>()?;
            let (sql, params) = scalar(&schema, &input, &adapters)?.unwrap();
            assert_eq!(sql, r#"(%s - ("invoice"."key with spaces" + %s))"#);
            assert_eq!(params[0].extract::<i32>()?, 7);
            assert_eq!(params[1].extract::<i32>()?, 1);

            for input in [
                c"('+; SELECT 1', ('F','id'), ('V', 1))",
                c"('F', 'id + 1')",
                c"('+', ('F','id'), ('V', 2**64))",
                c"('+', ('F','id'), ('V', '1'))",
            ] {
                let input = py.eval(input, None, None)?.cast_into::<PyTuple>()?;
                assert!(scalar(&schema, &input, &adapters)?.is_none());
            }
            Ok(())
        })
    }
}
