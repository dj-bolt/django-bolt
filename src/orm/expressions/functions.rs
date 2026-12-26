//! Render CASE and the standard database functions from trusted names.
//! Infer the output type with Django's rule for mixed sources.

use super::super::plan::{Connector, Kind, Predicate};
use super::super::predicate::Filter;
use super::super::sql::{Clause, condition};
use super::super::value::{Scalar, string};
use super::{Context, Expression, FUNCTION, Parameter, Top};
use pyo3::prelude::*;
use pyo3::types::{PyDict, PyTuple};
use std::fmt::Write;
use std::sync::Arc;

/// Django requires the first source field to be an instance of each other class.
fn instance_of(kind: Kind, class: Kind) -> bool {
    use Kind::*;
    kind == class
        || match class {
            Text => matches!(kind, Slug | Email | Url),
            Int4 => kind.is_integer(),
            Int8 => matches!(kind, BigAuto | Positive8),
            Int2 => matches!(kind, SmallAuto | Positive2),
            Auto => matches!(kind, BigAuto | SmallAuto),
            Date => matches!(kind, DateTime | NaiveDateTime),
            _ => false,
        }
}

/// Django cannot tell one class from another for a file.
fn supported(kind: Kind) -> bool {
    !matches!(kind, Kind::Other | Kind::File)
}

/// Sources without a field do not take part. The output field is the
/// first field that remains.
fn output(sources: &[&Arc<Expression>]) -> Option<(Kind, Option<usize>)> {
    let mut fields = sources
        .iter()
        .filter_map(|s| Some((s.kind?, s.output)))
        .peekable();
    let &(kind, output) = fields.peek()?;
    fields
        .all(|(other, _)| instance_of(kind, other))
        .then_some((kind, output))
}

/// Django renders XOR as an expression that contains another CASE.
fn contains_xor(predicate: &Predicate) -> bool {
    match predicate {
        Predicate::Group {
            connector,
            children,
            ..
        } => *connector == Connector::Xor || children.iter().any(contains_xor),
        _ => false,
    }
}

/// Name the PostgreSQL type of a Cast. Django adds the precision of a decimal.
fn cast_type(kind: Kind) -> Option<&'static str> {
    Some(match kind {
        Kind::Int2 | Kind::Positive2 => "smallint",
        Kind::Int4 | Kind::Positive4 => "integer",
        Kind::Int8 | Kind::Positive8 => "bigint",
        Kind::Float => "double precision",
        Kind::Bool => "boolean",
        Kind::Text => "varchar",
        Kind::LongText => "text",
        Kind::Date => "date",
        Kind::DateTime | Kind::NaiveDateTime => "timestamp with time zone",
        Kind::Time => "time",
        Kind::Duration => "interval",
        _ => return None,
    })
}

pub(super) fn output_kind(item: &Bound<'_, PyAny>) -> Option<Option<Kind>> {
    if item.is_none() {
        return Some(None);
    }
    Kind::parse(string(item)?).map(Some)
}

/// Collect the parts that a parent takes from its sources.
pub(super) struct Parts {
    sql: String,
    resolved: Option<String>,
    pub params: Vec<Parameter>,
    filters: Vec<Arc<Filter>>,
    paths: u64,
    pub nodes: usize,
    pub needs: u8,
    pub top: Top,
}

impl Parts {
    pub fn new(sql: &str) -> Self {
        Self {
            sql: sql.to_owned(),
            resolved: None,
            params: Vec::new(),
            filters: Vec::new(),
            paths: 0,
            nodes: 1,
            needs: FUNCTION,
            top: Top::Plain,
        }
    }

    pub fn text(&mut self, sql: &str) {
        self.sql.push_str(sql);
        if let Some(resolved) = &mut self.resolved {
            resolved.push_str(sql);
        }
    }

    fn resolved(&mut self) -> &mut String {
        self.resolved.get_or_insert_with(|| self.sql.clone())
    }

    pub fn source(&mut self, item: &Expression) {
        if let Some(sql) = &item.resolved {
            self.resolved().push_str(sql);
        } else if let Some(resolved) = &mut self.resolved {
            resolved.push_str(&item.sql);
        }
        self.sql.push_str(&item.sql);
        self.params.extend_from_slice(&item.params);
    }

    /// NULL is an empty string in a concatenation. Django casts the other types to text.
    fn joined(&mut self, item: &Expression) -> Option<()> {
        self.text("COALESCE(");
        if matches!(
            item.kind?,
            Kind::Text | Kind::LongText | Kind::Slug | Kind::Email | Kind::Url
        ) {
            self.source(item);
        } else {
            self.text("(");
            self.source(item);
            self.text(")::text");
        }
        self.text(", %s)");
        let empty = Arc::new(Scalar::Text(String::new()));
        self.params.push(Parameter::Literal(empty, Kind::Text));
        Some(())
    }

    /// Django resolves the names of each source, even if it does not render it.
    pub fn track(&mut self, item: &Expression) -> Option<()> {
        self.filters.extend_from_slice(&item.filters);
        self.paths |= item.paths;
        self.nodes += item.nodes;
        self.needs |= item.needs;
        (self.nodes <= 256).then_some(())
    }

    pub fn finish(self, kind: Kind, output: Option<usize>) -> Option<Arc<Expression>> {
        supported(kind).then(|| {
            Arc::new(Expression {
                sql: self.sql,
                resolved: self.resolved,
                params: self.params,
                groups: None,
                kind: Some(kind),
                field: None,
                output,
                paths: self.paths,
                nodes: self.nodes,
                filters: self.filters,
                needs: self.needs,
                top: self.top,
            })
        })
    }
}

/// Check the number of arguments and the types that one function accepts.
/// An explicit output field replaces the inferred field.
fn result(
    name: &str,
    args: &[Arc<Expression>],
    explicit: Option<Kind>,
) -> Option<(Kind, Option<usize>)> {
    let first = args.first()?;
    let number = |kind: Kind| kind.is_integer() || matches!(kind, Kind::Float | Kind::Decimal);
    let inferred = match (name, args) {
        ("LOWER" | "UPPER" | "TRIM" | "LTRIM" | "RTRIM" | "REVERSE", [_]) => {
            let kind = first.kind.filter(|kind| kind.is_text())?;
            Some((kind, first.output))
        }
        ("LENGTH", [_]) => first
            .kind
            .filter(|kind| kind.is_text())
            .map(|_| (Kind::Int4, None)),
        ("ABS" | "CEILING" | "FLOOR", [_]) => {
            Some((first.kind.filter(|&kind| number(kind))?, first.output))
        }
        ("CHR", [_])
        | ("LEFT" | "RIGHT" | "REPEAT" | "SUBSTRING", [_, _])
        | ("LPAD" | "RPAD" | "SUBSTRING", [_, _, _]) => Some((Kind::Text, None)),
        ("ASCII", [_]) | ("STRPOS", [_, _]) => Some((Kind::Int4, None)),
        // PostgreSQL has no ROUND(double precision, integer). Django adds a cast.
        ("ROUND", [_, precision])
            if precision.literal_only() && precision.kind == Some(Kind::Int4) =>
        {
            let kind = first
                .kind
                .filter(|&kind| number(kind) && kind != Kind::Float)?;
            Some((kind, first.output))
        }
        ("CAST", [_]) => Some((explicit?, None)),
        // Django rejects mixed sources only if it must infer the field.
        ("CONCAT", [_])
        | ("NULLIF" | "CONCATPAIR", [_, _])
        | ("REPLACE", [_, _, _])
        | ("COALESCE" | "GREATEST" | "LEAST", [_, _, ..]) => match explicit {
            Some(kind) => Some((kind, None)),
            None => output(&args.iter().collect::<Vec<_>>()),
        },
        _ => None,
    }?;
    Some(explicit.map_or(inferred, |kind| (kind, None)))
}

impl Expression {
    pub(super) fn call(
        name: &str,
        item: &Bound<'_, PyTuple>,
        context: &Context<'_, '_>,
        depth: usize,
    ) -> Option<Arc<Self>> {
        let args = item
            .get_item(1)
            .ok()?
            .cast_exact::<PyTuple>()
            .ok()?
            .iter()
            .map(|arg| Self::node(arg.cast_exact::<PyTuple>().ok()?, context, depth + 1))
            .collect::<Option<Vec<_>>>()?;
        let explicit = output_kind(&item.get_item(2).ok()?)?;
        let (kind, output) = result(name, &args, explicit)?;
        let cast = if name == "CAST" {
            Some(cast_type(kind)?)
        } else {
            None
        };
        // Django joins the text with an operator that it puts in parentheses.
        let pair = name == "CONCATPAIR";
        let mut parts = Parts::new(if cast.is_some() || pair { "" } else { name });
        if name == "CONCAT" {
            // This function only contains the first pair.
            parts = Parts::new("");
            parts.source(&args[0]);
            parts.track(&args[0])?;
            return parts.finish(kind, output);
        }
        parts.text("(");
        for (i, arg) in args.iter().enumerate() {
            if i != 0 {
                parts.text(if pair { " || " } else { ", " });
            }
            if pair {
                parts.joined(arg)?;
            } else {
                parts.source(arg);
            }
            parts.track(arg)?;
        }
        parts.text(")");
        if let Some(name) = cast {
            parts.text("::");
            parts.text(name);
        }
        parts.finish(kind, output)
    }

    pub(super) fn case(
        item: &Bound<'_, PyTuple>,
        context: &Context<'_, '_>,
        depth: usize,
    ) -> Option<Arc<Self>> {
        let tree = |value: Bound<'_, PyAny>| {
            Self::node(value.cast_exact::<PyTuple>().ok()?, context, depth + 1)
        };
        let mut parts = Parts::new("CASE");
        let mut results = Vec::new();
        // The result of a condition that is always true replaces the default.
        let mut fallback = None;
        let mut rendered = false;
        for case in item.get_item(1).ok()?.cast_exact::<PyTuple>().ok()? {
            let case = case.cast_exact::<PyTuple>().ok()?;
            let result = tree(case.get_item(1).ok()?)?;
            let filter = Arc::new(context.condition(&case.get_item(0).ok()?)?);
            if contains_xor(&filter.predicate) {
                return None;
            }
            let (statement, clause, single) = condition(context.schema, &filter.predicate)?;
            if let Some(joins) = &context.schema.joins {
                parts.paths |= joins.condition_paths(&filter.predicate)?;
            }
            parts.filters.push(filter.clone());
            parts.track(&result)?;
            match clause {
                _ if fallback.is_some() => {}
                Clause::Terms(_) => {
                    rendered = true;
                    parts.text(" WHEN ");
                    if single {
                        write!(parts.resolved(), "({})", statement.sql).unwrap();
                        parts.sql.push_str(&statement.sql);
                    } else {
                        parts.text(&statement.sql);
                    }
                    parts.params.extend(
                        statement
                            .binds
                            .iter()
                            .map(|&(_, index)| Parameter::Filter(filter.clone(), index)),
                    );
                    parts.text(" THEN ");
                    parts.source(&result);
                }
                Clause::Constant(false) => {}
                Clause::Constant(true) => fallback = Some(result.clone()),
                Clause::Omitted => return None,
            }
            results.push(result);
        }
        // Django renders only the default here, with a cast in some versions.
        if !rendered {
            return None;
        }
        let default = tree(item.get_item(2).ok()?)?;
        parts.track(&default)?;
        let (kind, field) = match output_kind(&item.get_item(3).ok()?)? {
            Some(kind) => (kind, None),
            None => output(&results.iter().chain([&default]).collect::<Vec<_>>())?,
        };
        // Django casts a CASE of these types.
        if matches!(kind, Kind::Time | Kind::Uuid) {
            return None;
        }
        parts.text(" ELSE ");
        parts.source(fallback.as_ref().unwrap_or(&default));
        parts.text(" END");
        parts.finish(kind, field)
    }
}

impl Context<'_, '_> {
    /// Copy the values of one Q. An application can change the Q later.
    fn condition(&self, q: &Bound<'_, PyAny>) -> Option<Filter> {
        let q_cls = self.q_cls?;
        if !q.is_exact_instance(q_cls) {
            return None;
        }
        let py = q.py();
        let args = PyTuple::new(py, [q]).ok()?;
        // Django raises the error again if the caller changed the Q to an invalid state.
        Filter::parse(self.schema, q_cls, &args, &PyDict::new(py), false).ok()?
    }
}
