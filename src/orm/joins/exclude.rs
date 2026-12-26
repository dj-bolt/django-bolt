//! Django's split_exclude() semantics. A negated multi-valued lookup
//! constrains the existence of a matching row, independently for each leaf.
//! Keep the input tree for replay and only join the single-valued prefix
//! outside the correlated SELECT.

use std::fmt::Write;

use super::{JoinStep, Joins, Op, Predicate, Schema, Select};
use crate::orm::annotations::Right;
use crate::orm::expressions::Expression;
use crate::orm::predicate::{NEVER, number};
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

// Django's alias_map is populated in filter order. The schema graph also
// contains paths reserved by order_by(), select_related() or an earlier
// subquery. They must not take an alias from a join in this filter.
struct Scope {
    allocated: u64,
    reusable: u64,
    // Zero is the table name. A repeated table receives T2 through T65.
    numbers: [u8; 64],
    // Some direct FK columns have no destination node in the graph.
    trimmed: Vec<usize>,
}

impl Joins {
    pub(super) fn may_split(expr: &Predicate) -> bool {
        matches!(expr, Predicate::Group { negated, children, .. }
            if *negated || children.iter().any(Self::may_split))
    }

    pub(super) fn split_exclude<'a>(
        &self,
        expr: &mut Predicate,
        select: &Select,
        previous: impl Iterator<Item = JoinStep<'a>>,
    ) -> Option<()> {
        let mut scope = Scope {
            allocated: 0,
            reusable: 0,
            numbers: [0; 64],
            trimmed: Vec::new(),
        };
        // Earlier filter scopes keep their aliases, but only joins from
        // this filter are candidates for split_exclude()'s can_reuse.
        for step in previous {
            match step {
                JoinStep::Filter(predicate) => self.reserve_prior(&mut scope, predicate),
                JoinStep::Project(fields) => {
                    for &field in fields {
                        self.reserve_column(&mut scope, field);
                    }
                }
                JoinStep::Annotate(range) => {
                    let annotations = select.annotations.as_ref()?;
                    for index in range.clone() {
                        let annotation = annotations.items.get(index)?;
                        if let Some(source) = &annotation.source {
                            self.reserve_expression(&mut scope, source);
                        }
                        for filter in annotations.conditions(index) {
                            self.reserve_prior(&mut scope, &filter.predicate);
                        }
                    }
                }
                JoinStep::Compare(test) => {
                    if let Right::Expression(expr, _) = &test.value {
                        self.reserve_expression(&mut scope, expr);
                    }
                    self.reserve_column(&mut scope, test.field);
                }
            }
        }
        self.split_branch(expr, false, &mut scope)
    }

    fn reserve_expression(&self, scope: &mut Scope, expression: &Expression) {
        if let Some(field) = expression.field {
            self.reserve_column(scope, field);
        } else {
            self.allocate(scope, expression.paths);
        }
    }

    // A zero-refcount alias no longer appears in SQL but remains in
    // Query.alias_map. This includes the trimmed FK of a projected column
    // or an earlier correlated subquery's outer reference.
    fn reserve_prior(&self, scope: &mut Scope, predicate: &Predicate) {
        match predicate {
            Predicate::Group { children, .. } => {
                for child in children {
                    self.reserve_prior(scope, child);
                }
            }
            Predicate::Test { field, .. } => self.reserve_column(scope, *field),
            Predicate::Comparison(test) => {
                self.allocate(scope, test.rhs_paths());
                self.reserve_column(scope, test.field);
            }
            Predicate::Exists(test) => self.reserve_column(scope, test.outer),
            Predicate::Subquery(test) => self.allocate(scope, test.paths),
        }
    }

    fn reserve_column(&self, scope: &mut Scope, field: usize) {
        let Some(&path) = self.votes.get(field) else {
            return;
        };
        self.allocate(scope, path);
        if self.trimmed_target(field).is_some() && !scope.trimmed.contains(&field) {
            scope.trimmed.push(field);
        }
    }

    fn allocate(&self, scope: &mut Scope, paths: u64) {
        let mut pending = paths & !scope.allocated;
        while pending != 0 {
            let index = pending.trailing_zeros() as usize;
            pending &= pending - 1;
            scope.numbers[index] = self.alias_number(index, scope.allocated, &scope.trimmed);
            scope.allocated |= 1 << index;
        }
    }

    fn split_branch(&self, expr: &mut Predicate, negated: bool, scope: &mut Scope) -> Option<()> {
        match expr {
            Predicate::Group {
                negated: invert,
                children,
                ..
            } => {
                for child in children {
                    // Even a double negative disallows multi-valued joins
                    // inside the branch. This differs from NULL guard parity.
                    self.split_branch(child, negated || *invert, scope)?;
                }
            }
            Predicate::Test { field, op, .. } => {
                let path = self.path(*field);
                let many = path & self.many;
                if !negated || many == 0 {
                    // setup_joins allocates aliases before trim_joins.
                    // Only untrimmed aliases are added to can_reuse.
                    self.reserve_column(scope, *field);
                    scope.reusable |= path;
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
                let outer = if let Some(table) = self.reused_alias(source, path, scope) {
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
                    // ResolvedOuterRef resolves the single-valued prefix.
                    self.allocate(scope, path & ((1 << first) - 1));
                    prefix
                };
                if nullable.is_some() {
                    scope.reusable |= self.path(prefix);
                }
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
                self.allocate(scope, test.rhs_paths());
                self.reserve_column(scope, test.field);
                scope.reusable |= path | test.rhs_paths();
            }
            Predicate::Exists(_) => {}
            Predicate::Subquery(test) => self.allocate(scope, test.paths),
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

    fn alias_number(&self, index: usize, mut prior: u64, trimmed: &[usize]) -> u8 {
        let name = &self.tables[index].link.child.table;
        let next = u8::try_from(prior.count_ones() as usize + trimmed.len() + 2).unwrap_or(u8::MAX);
        if self.root.table == *name
            || trimmed
                .iter()
                .any(|&field| self.trimmed_target(field) == Some(name.as_str()))
        {
            return next;
        }
        while prior != 0 {
            let i = prior.trailing_zeros() as usize;
            if self.tables[i].link.child.table == *name {
                return next;
            }
            prior &= prior - 1;
        }
        0
    }

    /// The inner query starts with a fresh base table. Compare its alias
    /// before bump_prefix(), independent of our emitted SQL alias spelling.
    fn reused_alias(&self, source: usize, path: u64, scope: &Scope) -> Option<usize> {
        if scope.reusable == 0 || source == 0 {
            return None;
        }
        let prefix = path & ((1 << (source - 1)) - 1);
        let number = self.alias_number(source - 1, prefix, &[]);
        let mut reusable = scope.reusable;
        while reusable != 0 {
            let i = reusable.trailing_zeros() as usize;
            if scope.numbers[i] == number
                && (number != 0 || self.model(i + 1).table == self.model(source).table)
            {
                return Some(i + 1);
            }
            reusable &= reusable - 1;
        }
        None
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
            // Django binds the value of an EXISTS that has no rows.
            statement.sql.push_str("%s");
            statement.binds.push((filter, NEVER));
            return Some(Clause::Terms(1));
        }
        let inner = exclusion.source;
        let path = self.path(*field);
        // The inner query of Django joins only the tables of this lookup.
        let alias = |table: usize| {
            let joined = path & 1u64.checked_shl(table as u32).unwrap_or(0).wrapping_sub(1);
            schema.features.alias('U', joined.count_ones() as usize)
        };
        // Leave a table with the name of such an alias to Django.
        let collides = |name: &str| {
            let name = name.trim_matches('"');
            (0..=path.count_ones()).any(|number| name == format!("U{number}"))
        };
        if collides(&schema.table) || self.tables.iter().any(|t| collides(&t.alias)) {
            return None;
        }
        let first = alias(inner);
        let sql = &mut statement.sql;
        if nullable.is_some() {
            sql.push('(');
        }
        write!(
            sql,
            r#"EXISTS(SELECT %s AS "a" FROM {} {first}"#,
            self.model(inner).table
        )
        .unwrap();
        statement.binds.push((filter, number(1)));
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
        sql.push_str(" WHERE (");
        render_test(
            statement, &column, false, filter, op, values, false, false, *transform,
        )?;
        let key = &self.model(inner).fields[exclusion.key].column;
        write!(
            statement.sql,
            r#" AND {first}."{key}" = ({})) LIMIT 1)"#,
            schema.columns[exclusion.outer]
        )
        .unwrap();
        if let Some(field) = nullable {
            write!(statement.sql, " OR {} IS NULL)", schema.columns[field]).unwrap();
        }
        Some(Clause::Terms(1))
    }
}
