//! Django's split_exclude() semantics. A negated multi-valued lookup
//! constrains the existence of a matching row, independently for each leaf.
//! Keep the input tree for replay and only join the single-valued prefix
//! outside the correlated SELECT.

use std::fmt::Write;

use super::{Joins, Op, Predicate, Schema};
use crate::orm::sql::{Clause, Statement, render_test};

#[derive(Debug, Clone)]
pub(in crate::orm) struct Exclusion {
    pub outer: usize,
    pub nullable: Option<usize>,
    pub group_by_exists: bool,
    source: usize,
    key: usize,
    test: Predicate,
}

impl Joins {
    pub fn split_exclude(&self, expr: &mut Predicate) -> Option<()> {
        if self.many != 0 {
            self.split_branch(expr, false, &mut 0)?;
        }
        Some(())
    }

    fn split_branch(&self, expr: &mut Predicate, negated: bool, seen: &mut u64) -> Option<()> {
        match expr {
            Predicate::Group {
                negated: invert,
                children,
                ..
            } => {
                for child in children {
                    // Even a double negative disallows multi-valued joins
                    // inside the branch. This differs from NULL guard parity.
                    self.split_branch(child, negated || *invert, seen)?;
                }
            }
            Predicate::Test { field, op, .. } => {
                let path = self.path(*field);
                let many = path & self.many;
                if !negated || many == 0 {
                    *seen |= path;
                    return Some(());
                }
                let first = many.trailing_zeros() as usize;
                let link = &self.tables[first].link;
                let prefix = self.offset(link.parent) + link.left;
                let keep_parent = *op == Op::IsNull;
                let (source, mut key) = if keep_parent {
                    // Starting at the child would lose parents with no rows.
                    (link.parent, link.left)
                } else {
                    (first + 1, link.right)
                };
                let nullable =
                    (keep_parent && self.has_outer_prefix(path, first)).then_some(prefix);
                let outer = if let Some(table) = self.reused_alias(source, path, *seen) {
                    // A previous sibling in this same Q may have introduced
                    // the alias selected by the inner query. In this case
                    // compare primary keys of the two *related* rows.
                    key = self.model(source).pk_order.field;
                    let model = self.model(table);
                    if model.fields[model.pk_order.field].column
                        != self.model(source).fields[key].column
                    {
                        return None;
                    }
                    self.offset(table) + model.pk_order.field
                } else {
                    prefix
                };
                *expr = Predicate::Exists(Box::new(Exclusion {
                    outer,
                    nullable,
                    source,
                    key,
                    test: expr.clone(),
                    // ResolvedOuterRef marks a reference spanning a relation
                    // as possibly multivalued, even if its join was trimmed.
                    group_by_exists: link.parent != 0 && outer == prefix,
                }));
            }
            Predicate::Comparison(test) => {
                let path = self.path(test.field);
                // A correlated comparison against a multivalued left hand
                // side needs a separate inner scope for F() references.
                if negated && path & self.many != 0 {
                    return None;
                }
                *seen |= path | test.rhs_paths();
            }
            Predicate::Exists(_) => {}
        }
        Some(())
    }

    fn offset(&self, table: usize) -> usize {
        if table == 0 {
            0
        } else {
            self.tables[table - 1].offset
        }
    }

    fn model(&self, table: usize) -> &Schema {
        if table == 0 {
            &self.root
        } else {
            &self.tables[table - 1].link.child
        }
    }

    fn has_outer_prefix(&self, path: u64, first: usize) -> bool {
        (0..first).any(|i| path & (1 << i) != 0 && self.tables[i].nullable)
    }

    /// Django allocates aliases for the inner query starting with a fresh
    /// base table. Match the alias *before* its subquery prefix is bumped.
    fn reused_alias(&self, source: usize, path: u64, seen: u64) -> Option<usize> {
        if seen == 0 || source == 0 {
            return None;
        }
        let name = &self.model(source).table;
        let prefix = path & ((1 << (source - 1)) - 1);
        let duplicate = self.root.table == *name
            || self
                .tables
                .iter()
                .enumerate()
                .any(|(i, t)| prefix & (1 << i) != 0 && t.link.child.table == *name);
        let alias;
        let alias = if duplicate {
            let index = prefix.count_ones() + 2;
            alias = if self.root.features.quote_join_aliases {
                format!(r#""T{index}""#)
            } else {
                format!("T{index}")
            };
            &alias
        } else {
            name
        };
        self.tables
            .iter()
            .enumerate()
            .find_map(|(i, table)| (seen & (1 << i) != 0 && table.alias == *alias).then_some(i + 1))
    }

    pub fn render_exists(
        &self,
        schema: &Schema,
        statement: &mut Statement,
        filter: usize,
        exclusion: &Exclusion,
        grouping: bool,
    ) -> Option<Clause> {
        // The NULL guard is a separate grouping column.
        let nullable = if grouping { None } else { exclusion.nullable };
        let Predicate::Test {
            field,
            op,
            values,
            transform,
            ..
        } = &exclusion.test
        else {
            return None;
        };
        let op = if *op == Op::InOrNull { Op::In } else { *op };
        if op == Op::In && values.len() == transform.map_or(0, |part| part.parameters()) {
            return Some(Clause::Constant(false));
        }
        let inner = exclusion.source;
        let path = self.path(*field);
        // A local subquery alias must never shadow an outer reference.
        let alias = |table: usize| {
            let mut name = format!(r#""U{table}""#);
            while schema.table == name || self.tables.iter().any(|t| t.alias == name) {
                name.insert(1, 'U');
            }
            name
        };
        let first = alias(inner);
        let sql = &mut statement.sql;
        if nullable.is_some() {
            sql.push('(');
        }
        write!(
            sql,
            "EXISTS(SELECT 1 FROM {} {first}",
            self.model(inner).table
        )
        .unwrap();
        let mut parent = first.clone();
        let mut remaining = path & !(1u64.checked_shl(inner as u32).unwrap_or(0).wrapping_sub(1));
        while remaining != 0 {
            let i = remaining.trailing_zeros() as usize;
            remaining &= remaining - 1;
            let link = &self.tables[i].link;
            let left = &self.model(link.parent).fields[link.left].column;
            let right = &link.child.fields[link.right].column;
            let join = if op == Op::IsNull {
                "LEFT OUTER"
            } else {
                "INNER"
            };
            let child = alias(i + 1);
            write!(
                sql,
                r#" {join} JOIN {} {child} ON ({parent}."{left}" = {child}."{right}")"#,
                link.child.table
            )
            .unwrap();
            parent = child;
        }
        // Use the actual (possibly trimmed) column. For example, tag__pk
        // becomes tag_id on the through table, without joining the tag.
        let table = &self.tables[(u64::BITS - path.leading_zeros() - 1) as usize];
        let suffix = schema.columns[*field].strip_prefix(&table.alias)?;
        let column = format!("{parent}{suffix}");
        sql.push_str(" WHERE ");
        render_test(
            statement, &column, false, filter, op, values, false, false, *transform,
        )?;
        let key = &self.model(inner).fields[exclusion.key].column;
        write!(
            statement.sql,
            r#" AND {first}."{key}" = {} LIMIT 1)"#,
            schema.columns[exclusion.outer]
        )
        .unwrap();
        if let Some(field) = nullable {
            write!(statement.sql, " OR {} IS NULL)", schema.columns[field]).unwrap();
        }
        Some(Clause::Terms(1))
    }
}
