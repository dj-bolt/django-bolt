//! PostgreSQL date/time casts and extracts. A datetime can first be cast to
//! date or time, then reduced to an integer component. Django compares a year
//! or an ISO year with the first and last moment of that year.

use super::plan::{Kind, Op};
use pyo3::intern;
use pyo3::prelude::*;
use pyo3::types::{PyDict, PyTuple};
use std::fmt::Display;

#[derive(Debug, Clone, Copy)]
enum Cast {
    Date,
    Time,
}

#[derive(Debug, Clone, Copy, PartialEq, Eq)]
enum Part {
    Year,
    IsoYear,
    Month,
    Day,
    Quarter,
    Week,
    WeekDay,
    IsoWeekDay,
    Hour,
    Minute,
    Second,
}

const DATE: &[(&str, Part)] = &[
    ("year", Part::Year),
    ("iso_year", Part::IsoYear),
    ("month", Part::Month),
    ("day", Part::Day),
    ("quarter", Part::Quarter),
    ("week", Part::Week),
    ("week_day", Part::WeekDay),
    ("iso_week_day", Part::IsoWeekDay),
];
const TIME: &[(&str, Part)] = &[
    ("hour", Part::Hour),
    ("minute", Part::Minute),
    ("second", Part::Second),
];

/// The moment at one end of a year. The backend finds it in the active time zone.
#[derive(Debug, Clone, Copy)]
pub(super) struct YearBound {
    date: bool,
    iso: bool,
    last: bool,
}

impl YearBound {
    pub(super) const COUNT: usize = 8;

    pub(super) fn index(self) -> usize {
        usize::from(self.date) << 2 | usize::from(self.iso) << 1 | usize::from(self.last)
    }

    pub(super) fn at(index: usize) -> Self {
        Self {
            date: index & 4 != 0,
            iso: index & 2 != 0,
            last: index & 1 != 0,
        }
    }

    pub(super) fn bind<'py>(
        self,
        year: Bound<'py, PyAny>,
        adapters: &Bound<'py, PyTuple>,
    ) -> PyResult<Bound<'py, PyAny>> {
        let options = PyDict::new(adapters.py());
        options.set_item(intern!(adapters.py(), "iso_year"), self.iso)?;
        let bounds = adapters.get_item(4 + usize::from(self.date))?;
        if bounds.is_none() {
            // Subquery::new() reads only the text of the statement.
            return Ok(year);
        }
        bounds
            .call((year,), Some(&options))?
            .get_item(usize::from(self.last))
    }
}

#[derive(Debug, Clone, Copy)]
pub(super) struct Transform {
    cast: Option<Cast>,
    part: Option<Part>,
    pub zone: bool,
    /// The input of the extract is a date.
    date: bool,
}

impl Transform {
    pub(super) fn parse<'a>(
        source: Kind,
        mut suffix: &'a str,
        field: usize,
        lookups: &mut Vec<(usize, &'static str)>,
    ) -> Option<(Self, Kind, &'a str)> {
        let mut output = source;
        let mut cast = None;
        if matches!(source, Kind::DateTime | Kind::NaiveDateTime) {
            let (name, tail) = suffix.split_once("__").unwrap_or((suffix, "exact"));
            let conversion = match name {
                "date" => Some(("date", Cast::Date, Kind::Date)),
                "time" => Some(("time", Cast::Time, Kind::Time)),
                _ => None,
            };
            if let Some((name, target, kind)) = conversion {
                lookups.push((field, name));
                output = kind;
                suffix = tail;
                cast = Some(target);
            }
        }
        // Each transform resolves the next name against its own output
        // field. Keep their order so Django's live registries can be checked.
        let (name, tail) = suffix.split_once("__").unwrap_or((suffix, "exact"));
        let date = matches!(output, Kind::Date | Kind::NaiveDateTime | Kind::DateTime);
        let time = matches!(output, Kind::Time | Kind::NaiveDateTime | Kind::DateTime);
        let component = DATE
            .iter()
            .find(|(part, _)| date && *part == name)
            .or_else(|| TIME.iter().find(|(part, _)| time && *part == name));
        let input = output;
        let part = if let Some(&(name, part)) = component {
            lookups.push((field, name));
            output = Kind::Int4;
            suffix = tail;
            Some(part)
        } else if cast.is_some() {
            None
        } else {
            return None;
        };
        Some((
            Self {
                cast,
                part,
                zone: source == Kind::DateTime,
                date: input == Kind::Date,
            },
            output,
            suffix,
        ))
    }

    /// Django reads the column itself in a comparison with a year. Return the
    /// ends of the year that the comparison uses, or None if the year has none.
    #[allow(clippy::type_complexity)]
    pub(super) fn year(
        &mut self,
        op: Op,
        year: i64,
    ) -> Option<Option<(Op, YearBound, Option<YearBound>)>> {
        let iso = match self.part {
            Some(Part::Year) => false,
            Some(Part::IsoYear) => true,
            _ => return Some(None),
        };
        if op.comparison().is_none() {
            return Some(None);
        }
        // Python has no moment for some ends of the other years.
        if !(2..=9998).contains(&year) {
            return None;
        }
        let bound = |last| YearBound {
            date: self.date,
            iso,
            last,
        };
        let test = match op {
            Op::Eq => (Op::Range, bound(false), Some(bound(true))),
            Op::Gt | Op::Lte => (op, bound(true), None),
            _ => (op, bound(false), None),
        };
        self.part = None;
        self.zone &= self.cast.is_some();
        Some(Some(test))
    }

    /// Resolved Extract() also allows PostgreSQL units without a Django
    /// lookup class. As in the backend, restrict these to bare keywords.
    pub(super) fn resolved_extract(unit: &str, input: &str) -> Option<String> {
        if let Some(&(_, part)) = DATE.iter().chain(TIME).find(|(name, _)| *name == unit) {
            return Some(
                Self {
                    cast: None,
                    part: Some(part),
                    zone: false,
                    date: false,
                }
                .extract(input),
            );
        }
        if unit.is_empty() || !unit.bytes().all(|c| c == b'_' || c.is_ascii_alphabetic()) {
            return None;
        }
        let unit = unit.to_ascii_uppercase();
        Some(format!("EXTRACT({unit} FROM {input})"))
    }

    pub(super) fn truncate_seconds(self) -> bool {
        self.part == Some(Part::Second)
    }

    pub(super) fn parameters(self) -> usize {
        usize::from(self.truncate_seconds()) + usize::from(self.zone)
    }

    pub(super) fn apply(self, column: &str) -> String {
        let zone = if self.zone { " AT TIME ZONE %s" } else { "" };
        match self.cast {
            Some(Cast::Date) => self.extract(format_args!("({column}{zone})::date")),
            Some(Cast::Time) => self.extract(format_args!("({column}{zone})::time")),
            None => self.extract(format_args!("{column}{zone}")),
        }
    }

    fn extract(self, input: impl Display) -> String {
        let Some(part) = self.part else {
            return input.to_string();
        };
        let unit = match part {
            Part::Year => "YEAR",
            Part::IsoYear => "ISOYEAR",
            Part::Month => "MONTH",
            Part::Day => "DAY",
            Part::Quarter => "QUARTER",
            Part::Week => "WEEK",
            // Django numbers weekdays from Sunday = 1. PostgreSQL uses 0.
            Part::WeekDay => return format!("EXTRACT(DOW FROM {input}) + 1"),
            Part::IsoWeekDay => "ISODOW",
            Part::Hour => "HOUR",
            Part::Minute => "MINUTE",
            // Truncate fractional seconds before comparing.
            Part::Second => return format!("EXTRACT(SECOND FROM DATE_TRUNC(%s, {input}))"),
        };
        format!("EXTRACT({unit} FROM {input})")
    }
}
