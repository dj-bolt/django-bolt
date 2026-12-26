//! Combine numbers, dates and durations with Django's rules for the output type.
//! Render an ExpressionWrapper, which gives a type to such an expression.

use super::super::plan::Kind;
use super::super::value::string;
use super::functions::{Parts, output_kind};
use super::{Context, Expression, FUNCTION, Top, Wrapped};
use pyo3::prelude::*;
use pyo3::types::PyTuple;
use std::sync::Arc;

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

/// Find the type of a sum or a difference that contains a date, a time or a duration.
fn moment(lhs: Kind, op: &str, rhs: Kind) -> Option<Kind> {
    use Kind::*;
    let instant = |kind| matches!(kind, DateTime | NaiveDateTime);
    match (lhs, op, rhs) {
        (Duration, "+" | "-", Duration) => Some(Duration),
        (Time, "+" | "-", Duration) | (Duration, "+", Time) => Some(Time),
        // The result is a DateTimeField. The kind of its values depends on USE_TZ,
        // which a date does not tell, so that no lookup can use it.
        (Date, "+" | "-", Duration) | (Duration, "+", Date) => Some(Other),
        (kind, "+" | "-", Duration) | (Duration, "+", kind) if instant(kind) => Some(kind),
        (Time, "-", Time) => Some(Duration),
        (a, "-", b) if (a == Date || instant(a)) && (b == Date || instant(b)) => Some(Duration),
        _ => None,
    }
}

fn is_moment(kind: Option<Kind>) -> bool {
    use Kind::*;
    matches!(
        kind,
        Some(Date | DateTime | NaiveDateTime | Time | Duration)
    )
}

impl Expression {
    /// `untyped` accepts operands for which Django has no common type.
    /// An ExpressionWrapper does not use the type of its operand.
    pub(super) fn arithmetic(
        op: &str,
        item: &Bound<'_, PyTuple>,
        context: &Context<'_, '_>,
        depth: usize,
        untyped: bool,
    ) -> Option<Arc<Self>> {
        if !matches!(op, "+" | "-" | "*" | "/" | "%%" | "^") {
            return None;
        }
        let child = |i| {
            let item = item.get_item(i).ok()?.cast_into_exact::<PyTuple>().ok()?;
            Self::operand(&item, context, depth + 1, untyped)
        };
        let lhs = child(1)?;
        let rhs = child(2)?;
        let nodes = lhs.nodes + rhs.nodes + 1;
        if nodes > 256 {
            return None;
        }
        let mut needs = lhs.needs | rhs.needs;
        let mut open = "(";
        let mut close = ")";
        let kind = if is_moment(lhs.kind) || is_moment(rhs.kind) {
            // An UPDATE has no checks for these operators.
            if !context.functions {
                return None;
            }
            needs |= FUNCTION;
            if op == "-" && lhs.kind == Some(Kind::Date) && rhs.kind == lhs.kind {
                (open, close) = ("(interval '1 day' * (", "))");
            }
            lhs.kind
                .zip(rhs.kind)
                .and_then(|(lhs, rhs)| moment(lhs, op, rhs))
        } else {
            combined(lhs.kind, op, rhs.kind)
        };
        let kind = kind.or(untyped.then_some(Kind::Other))?;
        let aggregate = lhs.contains_aggregate() || rhs.contains_aggregate();
        // Django groups by the content of a wrapper, not by the wrapper.
        if aggregate && (lhs.wrapped.is_some() || rhs.wrapped.is_some()) {
            return None;
        }
        Some(Arc::new(Self {
            sql: format!("{open}{} {op} {}{close}", lhs.sql, rhs.sql),
            resolved: (lhs.resolved.is_some() || rhs.resolved.is_some()).then(|| {
                let (lhs, rhs) = (lhs.resolved_sql(), rhs.resolved_sql());
                format!("{open}{lhs} {op} {rhs}{close}")
            }),
            groups: aggregate.then(|| {
                lhs.group_keys()
                    .iter()
                    .chain(rhs.group_keys())
                    .cloned()
                    .collect()
            }),
            params: lhs.params.iter().chain(&rhs.params).cloned().collect(),
            kind: Some(kind),
            field: None,
            output: None,
            paths: lhs.paths | rhs.paths,
            nodes,
            filters: lhs.filters.iter().chain(&rhs.filters).cloned().collect(),
            needs,
            top: Top::Plain,
            wrapped: None,
        }))
    }

    fn operand(
        item: &Bound<'_, PyTuple>,
        context: &Context<'_, '_>,
        depth: usize,
        untyped: bool,
    ) -> Option<Arc<Self>> {
        if untyped && depth <= 12 && item.len() == 3 {
            let op = item.get_item(0).ok()?;
            return Self::arithmetic(string(&op)?, item, context, depth, untyped);
        }
        Self::node(item, context, depth)
    }

    /// Django gives an output field to the operand, but it does not change the SQL.
    pub(super) fn wrapper(
        item: &Bound<'_, PyTuple>,
        context: &Context<'_, '_>,
        depth: usize,
    ) -> Option<Arc<Self>> {
        let kind = output_kind(&item.get_item(2).ok()?)??;
        let args = item.get_item(1).ok()?.cast_into_exact::<PyTuple>().ok()?;
        let inner = args.get_item(0).ok()?;
        let mut parts = Parts::new("");
        let Ok(tree) = inner.cast_exact::<PyTuple>() else {
            // Django groups by the wrapper if its operand is a condition.
            parts.predicate(context, &inner)?;
            parts.nodes = 2;
            return parts.finish(kind, None);
        };
        let inner = Self::operand(tree, context, depth + 1, true)?;
        // Django does not group by a value.
        if inner.literal_only() {
            return None;
        }
        parts.source(&inner);
        parts.track(&inner)?;
        let name = tree.get_item(0).ok()?;
        let name = string(&name)?;
        parts.wrapped = Some(match (inner.field, inner.wrapped) {
            (Some(field), _) => Wrapped::Column(field),
            (_, Some(Wrapped::Column(field))) => Wrapped::Column(field),
            (_, Some(wrapped)) if inner.kind == Some(kind) => wrapped,
            (_, Some(_)) => Wrapped::Typed,
            _ if name == "CAST"
                || name.starts_with("Trunc") && inner.kind != Some(kind)
                || name == "CASE" && matches!(kind, Kind::Time | Kind::Uuid) =>
            {
                Wrapped::Typed
            }
            _ => Wrapped::Expression,
        });
        parts.groups = inner.groups.clone();
        parts.finish(kind, None)
    }
}
