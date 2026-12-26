//! A SELECT inside another query. Only a validated plan can construct this
//! operand. Keep its parameter references separate so the execution-time
//! adapters also bind inner values.

use std::fmt;
use std::ops::Range;
use std::sync::Arc;

use pyo3::exceptions::PyIndexError;
use pyo3::prelude::*;
use pyo3::types::PyTuple;

use super::super::expressions::Expression;
use super::super::plan::{Kind, Op, Projection};
use super::super::scope;
use super::super::sql::{Clause, Statement};
use super::{Filter, Predicate, Query, Schema, Step, Terminal, sql};

#[derive(Clone, Copy, PartialEq, Eq)]
pub(in crate::orm) enum Form {
    In,
    Exact,
    Exists,
    NotExists,
    /// One column in an annotation. Django keeps the ordering of its query.
    Scalar,
}

impl Form {
    fn parse(name: &str) -> Option<Self> {
        match name {
            "in" => Some(Self::In),
            "exact" => Some(Self::Exact),
            "exists" => Some(Self::Exists),
            "not exists" => Some(Self::NotExists),
            "scalar" => Some(Self::Scalar),
            _ => None,
        }
    }

    pub fn is_exists(self) -> bool {
        matches!(self, Self::Exists | Self::NotExists)
    }

    /// The lookup that accepts this operand on its right side.
    pub fn operator(self) -> Option<Op> {
        match self {
            Self::In => Some(Op::In),
            Self::Exact => Some(Op::Eq),
            _ => None,
        }
    }
}

#[pyclass(frozen, name = "_OrmSubquery", module = "django_bolt._core")]
pub(in crate::orm) struct Subquery {
    filters: Vec<Arc<Step>>,
    snapshot: Py<PyAny>,
    pub(in crate::orm) form: Form,
    pub(in crate::orm) statement: Arc<Statement>,
    /// The number of nested queries below this one. It selects the alias prefix.
    level: usize,
    /// The type of the result, and if a filter can compare it with a value.
    output: (Kind, bool),
}

#[derive(Clone)]
enum Body {
    Exists(Arc<Statement>),
    NotExists(Arc<Statement>),
    Lookup(Arc<Expression>),
}

/// EXISTS or a comparison of two expressions, as a condition of its own.
#[derive(Clone)]
pub(in crate::orm) struct Existence {
    body: Body,
    values: Range<usize>,
    /// The joins that the outer references need.
    pub paths: u64,
}

impl fmt::Debug for Existence {
    fn fmt(&self, f: &mut fmt::Formatter<'_>) -> fmt::Result {
        f.debug_struct("Existence")
            .field("values", &self.values)
            .finish_non_exhaustive()
    }
}

impl Existence {
    pub fn new(operand: &Subquery, start: usize, schema: &Schema) -> Option<Self> {
        let statement = operand.statement.clone();
        Some(Self {
            body: match operand.form {
                Form::Exists => Body::Exists(statement),
                Form::NotExists => Body::NotExists(statement),
                _ => return None,
            },
            values: start..start + operand.parameters(),
            paths: scope::paths(&operand.statement.sql, schema)?,
        })
    }

    pub fn lookup(expr: Arc<Expression>, start: usize) -> Self {
        Self {
            values: start..start + expr.parameters(),
            paths: expr.paths,
            body: Body::Lookup(expr),
        }
    }

    pub fn render(&self, schema: &Schema, out: &mut Statement, filter: usize) -> Option<Clause> {
        let (open, statement) = match &self.body {
            Body::Exists(statement) => ("EXISTS(", statement),
            Body::NotExists(statement) => ("NOT EXISTS(", statement),
            Body::Lookup(expr) => {
                out.sql.push_str(&expr.sql);
                out.binds.extend(self.values.clone().map(|i| (filter, i)));
                return Some(Clause::Terms(1));
            }
        };
        out.sql.push_str(open);
        scope::embed(&statement.sql, schema, &mut out.sql)?;
        out.sql.push(')');
        out.binds.extend(self.values.clone().map(|i| (filter, i)));
        Some(Clause::Terms(1))
    }
}

impl Subquery {
    /// ``level`` tells that the plan already has the aliases of a live query.
    pub(super) fn new(
        plan: &Query,
        snapshot: Py<PyAny>,
        form: &str,
        level: Option<usize>,
    ) -> Option<Self> {
        let form = Form::parse(form)?;
        let mut select = plan.select.clone();
        // An F() operand needs no annotation of its own.
        if select
            .annotations
            .as_ref()
            .is_some_and(|annotations| !annotations.items.is_empty())
            || plan.comparisons().next().is_some()
            || select.distinct_on()
            || select.loaded.is_some()
            || !select.orders_by_name()
            || plan.combined().is_some()
        {
            return None;
        }
        let filters: Vec<_> = plan.filters().collect();
        let nested = filters
            .iter()
            .flat_map(|filter| filter.subqueries())
            .map(|operand| operand.level + 1)
            .max()
            .unwrap_or(0);
        let predicates: Vec<_> = filters.iter().map(|filter| &filter.predicate).collect();
        if level.is_some_and(|level| level != nested) || predicates.iter().any(|p| splits(p)) {
            return None;
        }
        let terminal = match form {
            Form::Exists | Form::NotExists => {
                // Django keeps the columns of a sliced DISTINCT.
                if select.keep_columns(Terminal::Exists) {
                    return None;
                }
                Terminal::Exists
            }
            Form::In => {
                if !select.is_sliced() {
                    select.reset_ordering(false);
                }
                Terminal::All
            }
            Form::Scalar => Terminal::All,
            // A bad limit is a construction-time ValueError in Django.
            Form::Exact => {
                if select.high?.checked_sub(select.low)? != 1 {
                    return None;
                }
                Terminal::All
            }
        };
        if !form.is_exists() {
            if let Some(projection) = &select.projection {
                if projection.fields.len() != 1 {
                    return None;
                }
            } else {
                // The primary key that Django selects has no alias.
                let pk = plan.schema.pk_order.field;
                select.projection = Some(Arc::new(Projection {
                    names: vec![],
                    fields: vec![pk],
                }));
                select.loaded = Some([pk].into());
            }
        }
        let output = match (form, &select.projection) {
            (Form::Exists | Form::NotExists, _) => (Kind::Bool, true),
            (_, Some(projection)) => {
                let field = plan.schema.fields.get(*projection.fields.first()?)?;
                let supported = field.kind.is_integer()
                    || matches!(
                        field.kind,
                        Kind::Float | Kind::Text | Kind::LongText | Kind::Bool
                    );
                (field.kind, supported && field.name == field.attname)
            }
            _ => return None,
        };
        // DISTINCT adds a hidden column for each other ORDER BY term.
        if select.distinct.is_some() && !select.orders(&plan.schema, terminal)?.is_empty() {
            return None;
        }
        if let Some(joins) = &plan.schema.joins {
            // The compiler adds the joins of ORDER BY after it sets the
            // aliases. A fresh plan can also reserve a join it never uses.
            joins.covers(
                &plan.schema,
                &select,
                &predicates,
                terminal,
                level.is_none(),
            )?;
        }
        // Without a column reference, Django has no alias to rename.
        let aliased = level.is_none()
            && plan.steps.iter().any(|step| match &**step {
                Step::Filter(filter, _) => !filter.is_empty(),
                Step::Project(..) => true,
                _ => false,
            });
        let scoped = if aliased {
            Some(plan.schema.scoped(nested)?)
        } else {
            None
        };
        let schema = scoped.as_ref().unwrap_or(&plan.schema);
        let statement = sql::compile(schema, &select, &predicates, terminal)?;
        // Django folds a constant only in the clause that contains it.
        if statement.sql.is_empty() && form != Form::In {
            return None;
        }
        // Statement.binds numbers only filters. Keep direct references so a
        // long chain doesn't need a scan through all steps for each value.
        let filters = plan
            .steps
            .iter()
            .filter(|step| matches!(step.as_ref(), Step::Filter(..)))
            .cloned()
            .collect();
        Some(Self {
            filters,
            snapshot,
            form,
            statement: Arc::new(statement),
            level: nested,
            output,
        })
    }

    /// The type of the result as a column, if it has a known type.
    pub(in crate::orm) fn kind(&self) -> Option<Kind> {
        (self.output.0 != Kind::Other && self.form.operator().is_none()).then_some(self.output.0)
    }

    /// Tell if a filter can compare the result with a number, a string or a boolean.
    pub(in crate::orm) fn is_comparable(&self) -> bool {
        self.output.1
    }

    /// Render the operand as an expression of its outer query.
    pub(in crate::orm) fn expression(&self, schema: &Schema) -> Option<String> {
        let mut sql = String::new();
        sql.push_str(match self.form {
            Form::Exists => "EXISTS(",
            Form::NotExists => "NOT EXISTS(",
            _ => "(",
        });
        scope::embed(&self.statement.sql, schema, &mut sql)?;
        sql.push(')');
        Some(sql)
    }

    /// EXISTS selects a constant, which is its first parameter.
    pub(in crate::orm) fn parameters(&self) -> usize {
        self.statement.binds.len() + usize::from(self.form.is_exists())
    }

    pub(in crate::orm) fn bind<'py>(
        &self,
        index: usize,
        integers: &Bound<'py, PyTuple>,
    ) -> PyResult<Bound<'py, PyAny>> {
        let index = if !self.form.is_exists() {
            index
        } else if index == 0 {
            return integers.get_item(1)?.call1((1,));
        } else {
            index - 1
        };
        let &(filter, item) = self
            .statement
            .binds
            .get(index)
            .ok_or_else(|| PyIndexError::new_err("Invalid subquery parameter"))?;
        match self.filters.get(filter).map(Arc::as_ref) {
            Some(Step::Filter(filter, _)) => filter.bind(item, integers),
            _ => Err(PyIndexError::new_err("Invalid subquery filter")),
        }
    }

    pub(in crate::orm) fn replay<'py>(&self, py: Python<'py>) -> PyResult<Bound<'py, PyAny>> {
        let snapshot = self.snapshot.bind(py);
        if self.form.operator().is_none() {
            // Django resolves a copy of an expression.
            return Ok(snapshot.clone());
        }
        // Resolve a fresh clone without touching the original QuerySet.
        snapshot.call_method0("all")
    }
}

#[pymethods]
impl Subquery {
    /// The expression that an annotation resolves again.
    #[getter]
    fn source<'py>(&self, py: Python<'py>) -> &Bound<'py, PyAny> {
        self.snapshot.bind(py)
    }
}

/// Django numbers the aliases of an excluded reverse relation differently.
fn splits(predicate: &Predicate) -> bool {
    match predicate {
        Predicate::Exists(_) => true,
        Predicate::Group { children, .. } => children.iter().any(splits),
        _ => false,
    }
}

impl Filter {
    pub(in crate::orm) fn contains_subquery(predicate: &Predicate) -> bool {
        match predicate {
            Predicate::Subquery(_) => true,
            Predicate::Comparison(test) => test.is_subquery(),
            Predicate::Group { children, .. } => children.iter().any(Self::contains_subquery),
            _ => false,
        }
    }
}
