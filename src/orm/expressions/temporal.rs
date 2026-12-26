//! Render the standard date and time functions. Decline each combination of
//! types for which Django raises an error.

use super::super::plan::Kind;
use super::super::value::string;
use super::functions::{Parts, output_kind};
use super::{AWARE, Context, Expression, NAIVE, Parameter, Top, ZONE, groups};
use pyo3::prelude::*;
use pyo3::types::{PyBool, PyTuple};
use std::sync::Arc;

/// The unit of Django and the field name of PostgreSQL.
const UNITS: &[(&str, &str)] = &[
    ("year", "YEAR"),
    ("iso_year", "ISOYEAR"),
    ("quarter", "QUARTER"),
    ("month", "MONTH"),
    ("week", "WEEK"),
    ("week_day", "DOW"),
    ("iso_week_day", "ISODOW"),
    ("day", "DAY"),
    ("hour", "HOUR"),
    ("minute", "MINUTE"),
    ("second", "SECOND"),
];

fn extracts(unit: &str, input: Kind) -> bool {
    let clock = matches!(unit, "hour" | "minute" | "second");
    match input {
        Kind::DateTime | Kind::NaiveDateTime => true,
        Kind::Date => !clock,
        Kind::Time => clock,
        Kind::Duration => clock || unit == "day",
        _ => false,
    }
}

fn truncates(unit: &str, input: Kind, output: Kind) -> bool {
    let clock = matches!(unit, "hour" | "minute" | "second");
    if matches!(unit, "iso_year" | "week_day" | "iso_week_day") {
        return false;
    }
    match input {
        Kind::DateTime | Kind::NaiveDateTime => {
            output == input || matches!(output, Kind::Date | Kind::Time)
        }
        Kind::Date => !clock && output == Kind::Date,
        Kind::Time => clock && output == Kind::Time,
        _ => false,
    }
}

impl Expression {
    pub(super) fn temporal<'py>(
        name: &str,
        item: &Bound<'py, PyTuple>,
        context: &Context<'_, 'py>,
        depth: usize,
    ) -> Option<Arc<Self>> {
        let args = item.get_item(1).ok()?.cast_into_exact::<PyTuple>().ok()?;
        let explicit = output_kind(&item.get_item(2).ok()?)?;
        let detail = item.get_item(3).ok()?.cast_into_exact::<PyTuple>().ok()?;
        let aware = detail
            .get_item(1)
            .ok()?
            .cast_exact::<PyBool>()
            .ok()?
            .is_true();
        let instant = if aware {
            Kind::DateTime
        } else {
            Kind::NaiveDateTime
        };
        let mode = if aware { AWARE } else { NAIVE };
        if name == "Now" {
            let mut parts = Parts::new("STATEMENT_TIMESTAMP()");
            parts.needs |= mode;
            // It is not a literal: Django groups by it.
            parts.nodes = 2;
            return parts.finish(explicit.unwrap_or(instant), None);
        }
        let source = Self::node(
            args.get_item(0).ok()?.cast_exact::<PyTuple>().ok()?,
            context,
            depth + 1,
        )?;
        let input = source.kind?;
        let tzinfo = detail.get_item(3).ok()?;
        let dated = matches!(input, Kind::DateTime | Kind::NaiveDateTime);
        if dated && input != instant || !dated && !tzinfo.is_none() {
            return None;
        }
        let unit = detail.get_item(0).ok()?;
        let unit = string(&unit)?;
        let known = UNITS.iter().find(|(name, _)| *name == unit);
        let truncate = |unit| Some(Parameter::Unit(unit));
        let mut top = Top::Plain;
        let (leading, open, close, kind, output) = match name {
            // Django applies the time zone of these casts to each type of input.
            "TruncDate" | "TruncTime" if !dated || explicit.is_some() => return None,
            "TruncDate" => (None, "(".into(), ")::date", Kind::Date, None),
            "TruncTime" => (None, "(".into(), ")::time", Kind::Time, None),
            _ if name.starts_with("Extract") => {
                let &(unit, field) = known.filter(|_| extracts(unit, input))?;
                if matches!(name, "ExtractYear" | "ExtractIsoYear") {
                    top = Top::Year;
                }
                let kind = explicit.unwrap_or(Kind::Int4);
                match unit {
                    // Remove the fraction of the second.
                    "second" => (
                        truncate(unit),
                        "EXTRACT(SECOND FROM DATE_TRUNC(%s, ".into(),
                        "))",
                        kind,
                        None,
                    ),
                    // Django numbers the weekdays from Sunday = 1.
                    "week_day" => (None, "EXTRACT(DOW FROM ".into(), ") + 1", kind, None),
                    _ => (None, format!("EXTRACT({field} FROM "), ")", kind, None),
                }
            }
            _ => {
                let kind = explicit.unwrap_or(input);
                let &(unit, _) = known.filter(|_| truncates(unit, input, kind))?;
                top = match kind {
                    Kind::DateTime => Top::Aware((!tzinfo.is_none()).then(|| tzinfo.unbind())),
                    Kind::Date => Top::Convert("date"),
                    Kind::Time => Top::Convert("time"),
                    _ => Top::Plain,
                };
                let close = if kind == Kind::Time { ")::time" } else { ")" };
                let output = source.output.filter(|_| explicit.is_none());
                (
                    truncate(unit),
                    "DATE_TRUNC(%s, ".into(),
                    close,
                    kind,
                    output,
                )
            }
        };
        let mut parts = Parts::new(&open);
        parts.needs |= mode;
        parts.params.extend(leading);
        parts.source(&source);
        if input == Kind::DateTime {
            let zone = detail.get_item(2).ok()?;
            let zone = if zone.is_none() {
                parts.needs |= ZONE;
                None
            } else {
                Some(string(&zone)?.into())
            };
            parts.text(" AT TIME ZONE %s");
            parts.params.push(Parameter::Zone(zone));
        }
        parts.text(close);
        parts.track(&source)?;
        parts.top = top;
        parts.groups = groups(std::iter::once(&source));
        parts.finish(kind, output)
    }
}
