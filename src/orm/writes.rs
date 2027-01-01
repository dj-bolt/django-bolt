//! Compile single-table PostgreSQL writes from validated model metadata.
//!
//! Let Django prepare field values and the delete collector authorize each delete.
//! Filters use the same predicate and bind code as a SELECT.

use std::fmt::Write;

use pyo3::prelude::*;
use pyo3::types::PyTuple;

use super::expressions;
use super::plan::{Kind, Schema};
use super::predicate::Filter;
use super::sql::{Statement, where_clause};

pub(super) type Compiled<'py> = (String, Bound<'py, PyTuple>);
pub(super) type Assignment<'py> = (String, Option<Bound<'py, PyTuple>>, Bound<'py, PyAny>);
pub(super) type Batch<'py> = (
    String,
    String,
    Vec<Bound<'py, PyAny>>,
    Option<Vec<Option<Bound<'py, PyTuple>>>>,
);

/// Whitelist PostgreSQL's built-in cast types. Only decimal and varchar
/// admit type modifiers. Never interpolate an arbitrary field's SQL.
fn column_type(kind: Kind, value: &str) -> Option<&str> {
    let (base, modifier) = match value.split_once('(') {
        None => (value, None),
        Some((base, args)) => (base, Some(args.strip_suffix(')')?)),
    };
    let digits = |value: &str| !value.is_empty() && value.bytes().all(|c| c.is_ascii_digit());
    match (base, modifier) {
        (_, None) => {}
        ("varchar", Some(n)) if digits(n) => {}
        ("numeric", Some(args))
            if args
                .split_once(", ")
                .is_some_and(|(p, s)| digits(p) && digits(s)) => {}
        _ => return None,
    }
    use Kind::*;
    match (kind, base) {
        (SmallAuto | Int2 | Positive2, "smallint")
        | (Auto | Int4 | Positive4, "integer")
        | (BigAuto | Int8 | Positive8, "bigint")
        | (Text | LongText | Slug | Email | Url | File, "text" | "varchar")
        | (Bool, "boolean")
        | (Decimal, "numeric")
        | (Float, "double precision")
        | (Uuid, "uuid")
        | (Date, "date")
        | (DateTime | NaiveDateTime, "timestamp with time zone")
        | (Time, "time")
        | (Duration, "interval") => Some(base),
        _ => None,
    }
}

fn column_names(schema: &Schema, sql: &mut String, names: &[String], update: bool) -> Option<()> {
    if names.is_empty() {
        return None;
    }
    for (i, name) in names.iter().enumerate() {
        if i != 0 {
            sql.push_str(", ");
        }
        let column = &schema.fields[schema.find(name)?].column;
        write!(sql, r#""{column}""#).unwrap();
        if update {
            write!(sql, r#" = EXCLUDED."{column}""#).unwrap();
        }
    }
    Some(())
}

pub(super) fn insert(
    schema: &Schema,
    fields: &[String],
    types: &[String],
    conflict: &str,
    unique: &[String],
    updates: &[String],
) -> Option<String> {
    let mut sql = format!("INSERT INTO {} (", schema.table);
    column_names(schema, &mut sql, fields, false)?;
    if types.is_empty() {
        sql.push_str(") VALUES (%s");
        for _ in 1..fields.len() {
            sql.push_str(", %s");
        }
    } else {
        if types.len() != fields.len() {
            return None;
        }
        // Multi-row inserts use arrays. Strip modifiers so PostgreSQL checks
        // maximum lengths when assigning values to the target columns.
        sql.push_str(") SELECT * FROM UNNEST(");
        for (i, (name, ty)) in fields.iter().zip(types).enumerate() {
            let base = column_type(schema.fields[schema.find(name)?].kind, ty)?;
            if i != 0 {
                sql.push_str(", ");
            }
            write!(sql, "(%s)::{base}[]").unwrap();
        }
    }
    sql.push(')');
    match conflict {
        "ignore" => {
            sql.push_str(" ON CONFLICT DO NOTHING");
            return Some(sql);
        }
        "update" => {
            sql.push_str(" ON CONFLICT(");
            column_names(schema, &mut sql, unique, false)?;
            sql.push_str(") DO UPDATE SET ");
            column_names(schema, &mut sql, updates, true)?;
        }
        "insert" => {}
        _ => return None,
    }
    write!(sql, " RETURNING {}", schema.columns[schema.pk_order.field]).unwrap();
    Some(sql)
}

fn finish<'py>(
    schema: &Schema,
    filters: &[&Filter],
    integers: &Bound<'py, PyTuple>,
    sql: String,
    mut params: Vec<Bound<'py, PyAny>>,
) -> PyResult<Option<Compiled<'py>>> {
    let mut statement = Statement {
        sql,
        binds: Vec::new(),
    };
    let predicates: Vec<_> = filters.iter().map(|filter| &filter.predicate).collect();
    match where_clause(schema, &predicates, &mut statement) {
        None => return Ok(None),
        Some(false) => return Ok(Some((String::new(), PyTuple::empty(integers.py())))),
        Some(true) => {}
    }
    params.reserve(statement.binds.len());
    for (filter, index) in statement.binds {
        params.push(filters[filter].bind(index, integers)?);
    }
    Ok(Some((statement.sql, PyTuple::new(integers.py(), params)?)))
}

pub(super) fn delete<'py>(
    schema: &Schema,
    filters: &[&Filter],
    integers: &Bound<'py, PyTuple>,
) -> PyResult<Option<Compiled<'py>>> {
    finish(
        schema,
        filters,
        integers,
        format!("DELETE FROM {}", schema.table),
        Vec::new(),
    )
}

pub(super) fn update<'py>(
    schema: &Schema,
    filters: &[&Filter],
    integers: &Bound<'py, PyTuple>,
    assignments: Vec<Assignment<'py>>,
) -> PyResult<Option<Compiled<'py>>> {
    if assignments.is_empty() {
        return Ok(Some((String::new(), PyTuple::empty(integers.py()))));
    }
    let mut sql = format!("UPDATE {} SET ", schema.table);
    let mut params = Vec::with_capacity(assignments.len());
    for (i, (name, expression, value)) in assignments.into_iter().enumerate() {
        let Some(field) = schema.find(&name) else {
            return Ok(None);
        };
        if i != 0 {
            sql.push_str(", ");
        }
        write!(sql, r#""{}" = "#, schema.fields[field].column).unwrap();
        if let Some(expr) = expression {
            let Some((rhs, values)) = expressions::scalar(schema, &expr, integers)? else {
                return Ok(None);
            };
            sql.push_str(&rhs);
            params.extend(values);
        } else if value.is_none() && !schema.features.bind_null_update {
            sql.push_str("NULL");
        } else {
            sql.push_str("%s");
            params.push(value);
        }
    }
    finish(schema, filters, integers, sql, params)
}

pub(super) fn bulk_update<'py>(
    schema: &Schema,
    filters: &[&Filter],
    integers: &Bound<'py, PyTuple>,
    keys: Vec<Bound<'py, PyAny>>,
    batches: Vec<Batch<'py>>,
) -> PyResult<Option<Compiled<'py>>> {
    if keys.is_empty() || batches.is_empty() || filters.is_empty() {
        return Ok(None);
    }
    let mut sql = format!("UPDATE {} SET ", schema.table);
    let mut params = Vec::with_capacity(batches.len() * keys.len() * 2 + keys.len());
    let key_column = &schema.fields[schema.pk_order.field].column;
    for (i, (name, ty, values, expressions)) in batches.into_iter().enumerate() {
        if values.len() != keys.len()
            || expressions
                .as_ref()
                .is_some_and(|items| items.len() != keys.len())
        {
            return Ok(None);
        }
        let Some(field) = schema.find(&name).map(|index| &schema.fields[index]) else {
            return Ok(None);
        };
        let Some(base) = column_type(field.kind, &ty) else {
            return Ok(None);
        };
        if i != 0 {
            sql.push_str(", ");
        }
        write!(sql, r#""{}" = ("#, field.column).unwrap();
        let cast = matches!(field.kind, Kind::Time | Kind::Uuid);
        if cast {
            sql.push_str("CAST(");
        }
        write!(sql, r#"CASE "{key_column}""#).unwrap();
        // A repeated key keeps its first matching WHEN. Only the IN predicate
        // is deduplicated, exactly as for a regular Django filter.
        for (i, (key, value)) in keys.iter().zip(values).enumerate() {
            params.push(key.clone());
            sql.push_str(" WHEN %s THEN ");
            if let Some(expr) = expressions.as_ref().and_then(|items| items[i].as_ref()) {
                let Some((rhs, values)) = expressions::scalar(schema, expr, integers)? else {
                    return Ok(None);
                };
                sql.push_str(&rhs);
                params.extend(values);
            } else if value.is_none() {
                sql.push_str("NULL");
            } else {
                sql.push_str("%s");
                params.push(value);
            }
        }
        sql.push_str(" ELSE NULL END");
        if cast {
            write!(sql, " AS {base})").unwrap();
        }
        write!(sql, ")::{ty}").unwrap();
    }
    finish(schema, filters, integers, sql, params)
}

#[cfg(test)]
mod tests {
    use super::super::plan::Field;
    use super::*;
    use pyo3::types::PyDict;

    fn schema() -> Schema {
        let fields = [
            ("id", "key", Kind::BigAuto),
            ("value", "entry name", Kind::Text),
        ]
        .into_iter()
        .map(|(name, column, kind)| Field {
            name: name.into(),
            attname: name.into(),
            column: column.into(),
            kind,
            nullable: false,
        })
        .collect();
        Schema::new("sample row".into(), fields, 0, vec![], (6, 1)).unwrap()
    }

    #[test]
    fn rejects_untrusted_types() {
        for bad in [
            "text(8)",
            "numeric(1, x)",
            "varchar(9)[]",
            "varchar(9); SELECT 1",
            "bigint",
            "varchar()",
            "int",
        ] {
            assert_eq!(column_type(Kind::Text, bad), None);
        }
        assert_eq!(column_type(Kind::Text, "varchar(9)"), Some("varchar"));
        assert_eq!(
            column_type(Kind::Decimal, "numeric(12, 4)"),
            Some("numeric")
        );
        assert_eq!(column_type(Kind::Int4, "integer"), Some("integer"));
        assert_eq!(column_type(Kind::Time, "time"), Some("time"));
    }

    #[test]
    fn update_and_delete_reuse_predicates_and_preserve_parameter_order() -> PyResult<()> {
        Python::initialize();
        Python::attach(|py| {
            let schema = schema();
            let types = py
                .eval(c"(int, int, int)", None, None)?
                .cast_into::<PyTuple>()?;
            let kwargs = PyDict::new(py);
            kwargs.set_item("pk__in", [7, 7, 3])?;
            let parse = || {
                Filter::parse(
                    &schema,
                    &py.get_type::<PyAny>(),
                    &PyTuple::empty(py),
                    &kwargs,
                    false,
                )
            };
            let filter = parse()?.unwrap();
            let (sql, args) = delete(&schema, &[&filter], &types)?.unwrap();
            assert_eq!(
                sql,
                r#"DELETE FROM "sample row" WHERE "sample row"."key" IN (%s, %s)"#
            );
            assert!(args.eq((7, 3))?);
            let raw = py.eval(cr#"('value', None, "a'b%s")"#, None, None)?;
            let expression = py.eval(c"('id', ('+', ('F', 'pk'), ('V', 5)), None)", None, None)?;
            let assignments = vec![raw.extract()?, expression.extract()?];
            let (sql, args) = update(&schema, &[&filter], &types, assignments)?.unwrap();
            assert_eq!(
                sql,
                r#"UPDATE "sample row" SET "entry name" = %s, "key" = ("sample row"."key" + %s) WHERE "sample row"."key" IN (%s, %s)"#
            );
            assert!(args.eq(("a'b%s", 5, 7, 3))?);
            kwargs.set_item("pk__in", PyTuple::empty(py))?;
            let empty = parse()?.unwrap();
            let (sql, args) = delete(&schema, &[&empty], &types)?.unwrap();
            assert!(sql.is_empty() && args.is_empty());
            let (sql, args) = update(&schema, &[&empty], &types, vec![raw.extract()?])?.unwrap();
            assert!(sql.is_empty() && args.is_empty());
            Ok(())
        })
    }

    #[test]
    fn batch_requires_a_filter_and_one_value_per_key() -> PyResult<()> {
        Python::initialize();
        Python::attach(|py| {
            let schema = schema();
            let types = py
                .eval(c"(int, int, int)", None, None)?
                .cast_into::<PyTuple>()?;
            let kwargs = PyDict::new(py);
            kwargs.set_item("pk__in", [7, 7, 3])?;
            let filter = Filter::parse(
                &schema,
                &py.get_type::<PyAny>(),
                &PyTuple::empty(py),
                &kwargs,
                false,
            )?
            .unwrap();
            let keys = py.eval(c"(7, 7, 3)", None, None)?;
            let batch = py.eval(
                c"('value', 'varchar(40)', ['a', 'b', None], None)",
                None,
                None,
            )?;
            let short = py.eval(c"('value', 'varchar(40)', ['a'], None)", None, None)?;
            assert!(
                bulk_update(
                    &schema,
                    &[],
                    &types,
                    keys.extract()?,
                    vec![batch.extract()?]
                )?
                .is_none()
            );
            assert!(
                bulk_update(
                    &schema,
                    &[&filter],
                    &types,
                    keys.extract()?,
                    vec![short.extract()?]
                )?
                .is_none()
            );
            let (sql, args) = bulk_update(
                &schema,
                &[&filter],
                &types,
                keys.extract()?,
                vec![batch.extract()?],
            )?
            .unwrap();
            assert_eq!(
                sql,
                r#"UPDATE "sample row" SET "entry name" = (CASE "key" WHEN %s THEN %s WHEN %s THEN %s WHEN %s THEN NULL ELSE NULL END)::varchar(40) WHERE "sample row"."key" IN (%s, %s)"#
            );
            assert!(args.eq((7, "a", 7, "b", 3, 7, 3))?);
            Ok(())
        })
    }

    #[test]
    fn insert_resolves_columns_and_returns_qualified_keys() {
        let schema = schema();
        let columns = ["id".to_string(), "value".to_string()];
        assert_eq!(
            insert(&schema, &columns, &[], "insert", &[], &[]).unwrap(),
            r#"INSERT INTO "sample row" ("key", "entry name") VALUES (%s, %s) RETURNING "sample row"."key""#
        );
        let types = ["bigint".to_string(), "varchar(9)".to_string()];
        assert_eq!(
            insert(
                &schema,
                &columns,
                &types,
                "update",
                &columns[..1],
                &columns[1..]
            )
            .unwrap(),
            r#"INSERT INTO "sample row" ("key", "entry name") SELECT * FROM UNNEST((%s)::bigint[], (%s)::varchar[]) ON CONFLICT("key") DO UPDATE SET "entry name" = EXCLUDED."entry name" RETURNING "sample row"."key""#
        );
        assert_eq!(
            insert(&schema, &columns, &types, "ignore", &[], &[]).unwrap(),
            r#"INSERT INTO "sample row" ("key", "entry name") SELECT * FROM UNNEST((%s)::bigint[], (%s)::varchar[]) ON CONFLICT DO NOTHING"#
        );
        assert!(insert(&schema, &columns, &types[..1], "insert", &[], &[]).is_none());
        assert!(insert(&schema, &columns, &types, "update", &[], &columns).is_none());
        assert!(insert(&schema, &columns, &types, "update", &columns, &[]).is_none());
        assert!(insert(&schema, &["unmapped".into()], &[], "insert", &[], &[]).is_none());
        assert!(insert(&schema, &columns, &types, "unknown", &[], &[]).is_none());
    }
}
