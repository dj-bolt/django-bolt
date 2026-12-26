//! Resolved right-hand expressions within a predicate tree. The original
//! Python expression is replayed from its immutable constructor snapshot.

use super::annotations::ALIAS;
use super::expressions::{Context, Expression};
use super::plan::{Op, Schema};
use super::scope;
use super::sql::{AliasColumn, Clause, Statement};
use pyo3::prelude::*;
use pyo3::types::PyTuple;
use std::fmt::{self, Write};
use std::ops::Range;
use std::sync::Arc;

#[pyclass(frozen, name = "_OrmOperand", module = "django_bolt._core")]
pub(super) struct Snapshot {
    #[pyo3(get)]
    pub tree: Py<PyTuple>,
}

#[pymethods]
impl Snapshot {
    #[new]
    fn new(tree: Py<PyTuple>) -> Self {
        Self { tree }
    }
}

impl Snapshot {
    /// Read an operand that refers to an outer query.
    pub fn correlated(
        &self,
        schema: &Schema,
        py: Python<'_>,
    ) -> Option<(Arc<Expression>, Py<PyTuple>)> {
        let context = Context {
            schema,
            q_cls: None,
            functions: false,
            resolve: &|name| Expression::column(schema, schema.find(name)?),
            annotations: None,
            aggregate: None,
        };
        let expr = Expression::parse(self.tree.bind(py), &context)?;
        // A local column could need its own join or null test.
        (scope::is_open(&expr.sql) && expr.paths == 0).then(|| (expr, self.tree.clone_ref(py)))
    }
}

#[derive(Clone)]
pub(super) enum Rhs {
    Expression(Arc<Expression>),
    /// Share the SELECT text and bind indexes with the validated operand.
    Subquery(Arc<Statement>),
}

/// A text test with a pattern that the server makes from an expression.
#[derive(Clone, Copy)]
pub(super) struct Pattern {
    upper: bool,
    exact: bool,
    left: bool,
    right: bool,
}

impl Pattern {
    pub fn new(op: Op) -> Option<Self> {
        let upper = matches!(
            op,
            Op::IExact | Op::IContains | Op::IStartsWith | Op::IEndsWith
        );
        let (exact, left, right) = match op {
            Op::IExact => (true, false, false),
            Op::Contains | Op::IContains => (false, true, true),
            Op::StartsWith | Op::IStartsWith => (false, false, true),
            Op::EndsWith | Op::IEndsWith => (false, true, false),
            _ => return None,
        };
        Some(Self {
            upper,
            exact,
            left,
            right,
        })
    }

    fn render(self, lhs: &str, rhs: &str, sql: &mut String) {
        let (open, close) = if self.upper {
            ("UPPER(", ")")
        } else {
            ("", "")
        };
        write!(sql, "{open}{lhs}::text{close}").unwrap();
        if self.exact {
            write!(sql, " = {open}{rhs}{close}").unwrap();
            return;
        }
        sql.push_str(" LIKE ");
        if self.left {
            sql.push_str("'%%' || ");
        }
        write!(
            sql,
            r"{open}REPLACE(REPLACE(REPLACE({rhs}, E'\\', E'\\\\'), E'%%', E'\\%%'), E'_', E'\\_'){close}"
        )
        .unwrap();
        if self.right {
            sql.push_str(" || '%%'");
        }
    }
}

#[derive(Clone)]
pub(super) struct Operand {
    pub field: usize,
    pub operator: &'static str,
    pub rhs: Rhs,
    /// Set for a text test. It replaces the operator.
    pub pattern: Option<Pattern>,
    pub values: Range<usize>,
    pub guard: bool,
}

impl fmt::Debug for Operand {
    fn fmt(&self, f: &mut fmt::Formatter<'_>) -> fmt::Result {
        f.debug_struct("Operand")
            .field("field", &self.field)
            .field("operator", &self.operator)
            .field("values", &self.values)
            .finish_non_exhaustive()
    }
}

fn reference<'a>(
    schema: &'a Schema,
    aliases: &'a [AliasColumn],
    statement: &mut Statement,
    field: usize,
) -> Option<&'a str> {
    if field < ALIAS {
        return Some(schema.columns.get(field)?);
    }
    let alias = aliases.iter().find(|c| c.field == field)?;
    statement
        .binds
        .extend(alias.params.clone().map(|i| (ALIAS, i)));
    Some(&alias.sql)
}

impl Operand {
    pub fn rhs_paths(&self) -> u64 {
        match &self.rhs {
            Rhs::Expression(expr) => expr.paths,
            _ => 0,
        }
    }

    pub fn is_subquery(&self) -> bool {
        matches!(self.rhs, Rhs::Subquery(_))
    }

    pub fn nullable_rhs(&self, schema: &Schema) -> Option<usize> {
        if self.field >= ALIAS {
            return None;
        }
        let Rhs::Expression(expr) = &self.rhs else {
            return None;
        };
        let field = expr.field?;
        // Django checks the nullable flag of the RHS field itself. A
        // nullable join alone does not introduce this additional test.
        let nullable = schema.joins.as_ref().map_or_else(
            || schema.fields[field].nullable,
            |joins| joins.field_nullable(field),
        );
        nullable.then_some(field)
    }

    /// Count the null tests below a negated group.
    pub fn guards(&self, schema: &Schema, negated: bool) -> usize {
        let lhs = self.guard && self.field < ALIAS && schema.fields[self.field].nullable;
        usize::from(negated && lhs) + usize::from(negated && self.nullable_rhs(schema).is_some())
    }

    pub fn render(
        &self,
        schema: &Schema,
        aliases: &[AliasColumn],
        statement: &mut Statement,
        filter: usize,
        or: bool,
        negated: bool,
    ) -> Option<Clause> {
        let lhs = reference(schema, aliases, statement, self.field)?;
        let lhs_guard =
            negated && self.guard && self.field < ALIAS && schema.fields[self.field].nullable;
        let rhs_guard = negated.then(|| self.nullable_rhs(schema)).flatten();
        let guards = usize::from(lhs_guard) + usize::from(rhs_guard.is_some());
        if guards > 0 && or {
            statement.sql.push('(');
        }
        if self.pattern.is_none() {
            statement.sql.push_str(lhs);
            statement.sql.push_str(self.operator);
        }
        match &self.rhs {
            Rhs::Expression(expr) if let Some(pattern) = self.pattern => {
                pattern.render(lhs, &format!("({})", expr.sql), &mut statement.sql);
            }
            Rhs::Expression(expr) if expr.wrap_rhs() => {
                write!(statement.sql, "({})", expr.sql).unwrap();
            }
            Rhs::Expression(expr) => statement.sql.push_str(&expr.sql),
            Rhs::Subquery(inner) => {
                statement.sql.push('(');
                scope::embed(&inner.sql, schema, &mut statement.sql)?;
                statement.sql.push(')');
            }
        }
        statement
            .binds
            .extend(self.values.clone().map(|i| (filter, i)));
        if lhs_guard {
            write!(statement.sql, " AND {lhs} IS NOT NULL").unwrap();
        }
        if let Some(rhs) = rhs_guard {
            write!(statement.sql, " AND {} IS NOT NULL", schema.columns[rhs]).unwrap();
        }
        if guards > 0 && or {
            statement.sql.push(')');
            return Some(Clause::Terms(1));
        }
        Some(Clause::Terms(1 + guards))
    }
}
