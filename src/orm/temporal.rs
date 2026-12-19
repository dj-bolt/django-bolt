//! PostgreSQL date/time casts and extracts. A datetime can first be cast to
//! date or time, then reduced to an integer component. Django treats year and
//! ISO year comparisons as range lookups, not ordinary extracts.

use super::plan::Kind;
use std::fmt::Display;

#[derive(Debug, Clone, Copy)]
enum Cast {
    Date,
    Time,
}

#[derive(Debug, Clone, Copy, PartialEq, Eq)]
enum Part {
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

#[derive(Debug, Clone, Copy)]
pub(super) struct Transform {
    cast: Option<Cast>,
    part: Option<Part>,
    pub zone: bool,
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
            },
            output,
            suffix,
        ))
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
                }
                .extract(input),
            );
        }
        if unit.is_empty() || !unit.bytes().all(|c| c == b'_' || c.is_ascii_alphabetic()) {
            return None;
        }
        let unit = if unit == "iso_year" {
            "ISOYEAR".to_owned()
        } else {
            unit.to_ascii_uppercase()
        };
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
