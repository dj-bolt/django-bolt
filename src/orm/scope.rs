//! The names of a subquery. Django gives each nested SELECT its own alias
//! prefix. A reference to the outer query stays open until the outer query
//! renders the subquery, because only that query knows its own aliases.

use super::expressions::Expression;
use super::plan::{Features, Kind, Schema};
use super::value::string;
use pyo3::prelude::*;
use pyo3::types::PyTuple;
use std::fmt::Write;
use std::sync::{Arc, OnceLock};

/// Identifiers and SQL text never contain this character.
const OUTER: char = '\0';
/// One mark for each further query between the reference and its table.
const UP: char = '^';
pub(super) const PREFIXES: [char; 4] = ['U', 'V', 'W', 'X'];

/// Django increments the prefix once for each level of nested queries.
pub(super) fn level(prefix: &str) -> Option<usize> {
    PREFIXES
        .iter()
        .position(|&name| prefix.strip_prefix(name) == Some(""))
}

/// The aliased copies of a schema. A changed schema starts without any.
#[derive(Debug, Default)]
pub(super) struct Scopes([OnceLock<Option<Arc<Schema>>>; PREFIXES.len()]);

impl Clone for Scopes {
    fn clone(&self) -> Self {
        Self::default()
    }
}

impl Features {
    pub fn alias(&self, prefix: char, number: usize) -> String {
        if self.quote_join_aliases {
            format!(r#""{prefix}{number}""#)
        } else {
            format!("{prefix}{number}")
        }
    }
}

impl Schema {
    /// Tell if the tables have the aliases of a subquery.
    pub fn is_nested(&self) -> bool {
        self.prefix.is_some()
    }

    /// Give all tables the aliases of a subquery. Field numbers do not change.
    pub fn scoped(&self, level: usize) -> Option<Arc<Self>> {
        self.scopes
            .0
            .get(level)?
            .get_or_init(|| self.renamed(PREFIXES[level], 0))
            .clone()
    }

    /// Number the aliases from ``start``. Django trims the first tables of an
    /// excluded relation, but the other tables keep their numbers.
    pub fn renamed(&self, prefix: char, start: usize) -> Option<Arc<Self>> {
        if self.prefix.is_some() {
            return None;
        }
        if self.joins.is_some() {
            return self.rename_joins(prefix, start);
        }
        let table = self.features.alias(prefix, start);
        let columns: Vec<_> = self
            .fields
            .iter()
            .map(|field| format!(r#"{table}."{}""#, field.column))
            .collect();
        Some(Arc::new(Self {
            source: format!("{} {table}", self.table),
            table,
            prefix: Some((prefix, start)),
            all: columns.join(", "),
            columns,
            ..self.clone()
        }))
    }
}

/// Read a reference to a column of an outer query.
pub(super) fn reference(item: &Bound<'_, PyTuple>) -> Option<Arc<Expression>> {
    let name = item.get_item(1).ok()?;
    let depth: usize = item.get_item(2).ok()?.extract().ok()?;
    let kind = Kind::parse(string(&item.get_item(3).ok()?)?)?;
    let name = string(&name)?;
    if kind == Kind::Other || depth >= PREFIXES.len() || name.contains([OUTER, UP]) {
        return None;
    }
    let marks = UP.to_string().repeat(depth);
    Some(Expression::outer(
        format!("{OUTER}{marks}{name}{OUTER}"),
        kind,
    ))
}

/// Tell if the text is one outer column, without an operator around it.
pub(super) fn is_bare(sql: &str) -> bool {
    sql.starts_with(OUTER)
}

pub(super) fn is_open(sql: &str) -> bool {
    sql.contains(OUTER)
}

/// Return the joins that the references of a subquery need in this query.
pub(super) fn paths(sql: &str, schema: &Schema) -> Option<u64> {
    let mut paths = 0;
    for name in sql.split(OUTER).skip(1).step_by(2) {
        if !name.starts_with(UP) {
            let field = schema.find(name)?;
            paths |= schema.joins.as_ref().map_or(0, |joins| joins.path(field));
        }
    }
    Some(paths)
}

/// Copy a subquery into its outer query and fill in the columns of that query.
pub(super) fn embed(sql: &str, schema: &Schema, out: &mut String) -> Option<()> {
    for (i, part) in sql.split(OUTER).enumerate() {
        if i % 2 == 0 {
            out.push_str(part);
        } else if let Some(name) = part.strip_prefix(UP) {
            write!(out, "{OUTER}{name}{OUTER}").unwrap();
        } else {
            out.push_str(&schema.columns[schema.find(part)?]);
        }
    }
    Some(())
}

#[cfg(test)]
mod tests {
    use super::super::plan::Field;
    use super::*;

    fn schema(version: (u8, u8)) -> Schema {
        let field = |name: &str| Field {
            name: name.into(),
            attname: name.into(),
            column: name.into(),
            kind: Kind::Int4,
            nullable: false,
        };
        Schema::new(
            "item".into(),
            vec![field("id"), field("rank")],
            0,
            vec!["-rank".into()],
            version,
        )
        .unwrap()
    }

    #[test]
    fn each_release_quotes_the_aliases_of_a_subquery_in_its_own_way() {
        for (version, alias) in [((5, 2), "V0"), ((6, 0), "V0"), ((6, 1), "\"V0\"")] {
            let scoped = schema(version).scoped(1).unwrap();
            assert_eq!(scoped.source, format!(r#""item" {alias}"#));
            assert_eq!(scoped.columns[1], format!(r#"{alias}."rank""#));
            assert_eq!(scoped.ordering[0].field, 1);
            assert!(scoped.scoped(0).is_none());
        }
        assert!(schema((6, 1)).scoped(PREFIXES.len()).is_none());
    }

    #[test]
    fn an_outer_reference_stays_open_until_its_own_query() {
        let inner = "\0rank\0 = \0^id\0";
        assert_eq!(paths(inner, &schema((6, 1))), Some(0));
        let mut sql = String::new();
        embed(inner, &schema((6, 1)).scoped(0).unwrap(), &mut sql).unwrap();
        assert_eq!(sql, "\"U0\".\"rank\" = \0id\0");
        let mut whole = String::new();
        embed(&sql, &schema((6, 1)), &mut whole).unwrap();
        assert_eq!(whole, r#""U0"."rank" = "item"."id""#);
        assert!(!is_open(&whole));
        assert!(embed("\0other\0", &schema((6, 1)), &mut whole).is_none());
    }
}
