//! A SELECT inside another query. Only a validated plan can construct this
//! operand. Keep its parameter references separate so the execution-time
//! adapters also bind inner values.

use std::fmt;
use std::ops::Range;
use std::sync::{Arc, Mutex};

use pyo3::exceptions::PyIndexError;
use pyo3::prelude::*;
use pyo3::types::{PyDict, PyInt, PyString, PyTuple, PyType};

use super::super::annotations::{Nested, Right};
use super::super::expressions::Expression;
use super::super::plan::{Kind, Op, Projection};
use super::super::predicate::Source;
use super::super::scope;
use super::super::sql::{Clause, Statement};
use super::{Filter, Predicate, Query, Schema, Select, Step, Terminal, sql};

#[derive(Clone, Copy, PartialEq, Eq)]
pub(in crate::orm) enum Form {
    In,
    Exact,
    /// Another comparison with one value. Django keeps the ordering of its query.
    Compare(Op),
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
            "gt" => Some(Self::Compare(Op::Gt)),
            "gte" => Some(Self::Compare(Op::Gte)),
            "lt" => Some(Self::Compare(Op::Lt)),
            "lte" => Some(Self::Compare(Op::Lte)),
            "exists" => Some(Self::Exists),
            "not exists" => Some(Self::NotExists),
            "scalar" => Some(Self::Scalar),
            _ => None,
        }
    }

    fn terminal(self) -> Terminal<'static> {
        if self.is_exists() {
            Terminal::Exists
        } else {
            Terminal::All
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
            Self::Compare(op) => Some(op),
            _ => None,
        }
    }
}

/// The source of the parameters.
enum Values {
    /// Each bind of the statement is a filter and an index in that filter.
    Filters(Vec<Arc<Step>>),
    Plan(Box<Annotated>),
}

/// A subquery with annotations, or a set operation. Its compiler binds each value as it writes it.
struct Annotated {
    plan: Query,
    form: Form,
    /// The adapters of the last read, and the values that they gave.
    #[allow(clippy::type_complexity)]
    bound: Mutex<Option<(Py<PyTuple>, Py<PyTuple>)>>,
}

impl Annotated {
    fn compile<'py>(
        &self,
        integers: &Bound<'py, PyTuple>,
    ) -> PyResult<Option<(String, Bound<'py, PyTuple>)>> {
        self.plan.statement(self.form.terminal(), integers)
    }

    fn bind<'py>(
        &self,
        index: usize,
        integers: &Bound<'py, PyTuple>,
    ) -> PyResult<Bound<'py, PyAny>> {
        let py = integers.py();
        let known = self
            .bound
            .lock()
            .unwrap()
            .as_ref()
            .and_then(|(key, values)| {
                // The lock holds no Python object that can run code when it goes.
                key.is(integers).then(|| values.clone_ref(py))
            });
        if let Some(values) = known {
            return values.bind(py).get_item(index);
        }
        let Some((_, values)) = self.compile(integers)? else {
            return Err(PyIndexError::new_err("Invalid subquery plan"));
        };
        let entry = (integers.clone().unbind(), values.clone().unbind());
        let previous = self.bound.lock().unwrap().replace(entry);
        drop(previous);
        values.get_item(index)
    }
}

#[pyclass(frozen, name = "_OrmSubquery", module = "django_bolt._core")]
pub(in crate::orm) struct Subquery {
    values: Values,
    snapshot: Py<PyAny>,
    /// Tell if the snapshot is an expression, not a QuerySet.
    expression: bool,
    pub(in crate::orm) form: Form,
    pub(in crate::orm) statement: Arc<Statement>,
    /// The number of nested queries below this one. It selects the alias prefix.
    pub(in crate::orm) level: usize,
    output: Nested,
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
        q_cls: &Bound<'_, PyType>,
        snapshot: Py<PyAny>,
        form: &str,
        level: Option<usize>,
    ) -> PyResult<Option<Self>> {
        let Some(mut operand) = Self::build(q_cls.py(), plan, snapshot, form, level) else {
            return Ok(None);
        };
        if let Values::Plan(annotated) = &mut operand.values {
            if level.is_none() {
                let Some(aliased) = annotated.plan.aliased_copy(q_cls, operand.level)? else {
                    return Ok(None);
                };
                annotated.plan = aliased;
            }
            // The text does not depend on the adapters of a connection.
            let py = q_cls.py();
            let (int, none) = (py.get_type::<PyInt>(), py.None());
            let integers = (&int, &int, &int, &none, &none, &none).into_pyobject(py)?;
            let Some((sql, values)) = annotated.compile(&integers)? else {
                return Ok(None);
            };
            let constants = usize::from(operand.form.is_exists());
            if values.len() < constants {
                return Ok(None);
            }
            operand.statement = Arc::new(Statement {
                sql,
                binds: (constants..values.len()).map(|i| (0, i)).collect(),
            });
        }
        // Django folds a constant only in the clause that contains it.
        if operand.statement.sql.is_empty() && operand.form != Form::In {
            return Ok(None);
        }
        Ok(Some(operand))
    }

    fn build(
        py: Python<'_>,
        plan: &Query,
        snapshot: Py<PyAny>,
        form: &str,
        level: Option<usize>,
    ) -> Option<Self> {
        let form = Form::parse(form)?;
        let mut select = plan.select.clone();
        let annotated = select.annotations.is_some();
        if select.distinct_on() || select.loaded.is_some() || !select.orders_by_name() {
            return None;
        }
        if plan.combined().is_some() {
            return (form == Form::In && level.is_none())
                .then(|| Self::combined(py, plan, snapshot))
                .flatten();
        }
        let filters: Vec<_> = plan.filters().collect();
        let nested = filters
            .iter()
            .flat_map(|filter| filter.subqueries())
            .map(|operand| operand.level)
            .chain(select.annotations.iter().flat_map(|a| a.levels()))
            .map(|level| level + 1)
            .max()
            .unwrap_or(0);
        let predicates: Vec<_> = filters.iter().map(|filter| &filter.predicate).collect();
        if level.is_some_and(|level| level != nested) || predicates.iter().any(|p| splits(p)) {
            return None;
        }
        let terminal = form.terminal();
        match form {
            Form::Exists | Form::NotExists => {
                // Django keeps the columns of a sliced DISTINCT.
                if select.keep_columns(Terminal::Exists) {
                    return None;
                }
            }
            Form::In => {
                if !select.is_sliced() {
                    select.reset_ordering(false);
                }
            }
            // A bad limit is a construction-time ValueError in Django.
            Form::Exact => {
                if select.high?.checked_sub(select.low)? != 1 {
                    return None;
                }
            }
            Form::Compare(_) if select.projection.is_none() => return None,
            Form::Compare(_) | Form::Scalar => {}
        }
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
                if !annotated {
                    select.loaded = Some([pk].into());
                }
            }
        }
        let output = match (form, &select.projection) {
            (Form::Exists | Form::NotExists, _) => Nested::column(Kind::Bool, true),
            (_, Some(projection)) => {
                let field = *projection.fields.first()?;
                if let Some(item) = select.annotations.as_ref().and_then(|a| a.get(field)) {
                    item.nested_output(&plan.schema)
                } else {
                    let field = plan.schema.fields.get(field)?;
                    let supported = field.kind.is_integer()
                        || matches!(
                            field.kind,
                            Kind::Float | Kind::Text | Kind::LongText | Kind::Bool
                        );
                    Nested::column(field.kind, supported && field.name == field.attname)
                }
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
                Step::Annotate(range, _) => {
                    let items = select
                        .annotations
                        .iter()
                        .flat_map(|a| &a.items[range.clone()]);
                    let mut sources = items.filter_map(|item| item.source.as_ref());
                    sources.any(|source| source.level.is_none() && source.sql.contains('"'))
                }
                _ => false,
            });
        if annotated {
            return (aliased || plan.schema.is_nested()).then(|| Self {
                values: Values::Plan(Box::new(Annotated {
                    plan: Query {
                        select,
                        ..plan.clone()
                    },
                    form,
                    bound: Mutex::new(None),
                })),
                snapshot,
                expression: level.is_some(),
                form,
                statement: Arc::default(),
                level: nested,
                output,
            });
        }
        let scoped = if aliased {
            Some(plan.schema.scoped(nested)?)
        } else {
            None
        };
        let schema = scoped.as_ref().unwrap_or(&plan.schema);
        let statement = sql::compile(schema, &select, &predicates, terminal)?;
        // Statement.binds numbers only filters. Keep direct references so a
        // long chain doesn't need a scan through all steps for each value.
        let filters = plan
            .steps
            .iter()
            .filter(|step| matches!(step.as_ref(), Step::Filter(..)))
            .cloned()
            .collect();
        Some(Self {
            values: Values::Filters(filters),
            snapshot,
            expression: level.is_some(),
            form,
            statement: Arc::new(statement),
            level: nested,
            output,
        })
    }

    /// Read a set operation on the right side of IN. Django gives each operand its own aliases.
    fn combined(py: Python<'_>, plan: &Query, snapshot: Py<PyAny>) -> Option<Self> {
        let plan = plan.unordered(py, false);
        if !plan.is_operand() {
            return None;
        }
        Some(Self {
            values: Values::Plan(Box::new(Annotated {
                plan,
                form: Form::In,
                bound: Mutex::new(None),
            })),
            snapshot,
            expression: false,
            form: Form::In,
            statement: Arc::default(),
            level: 0,
            // Only IN reads this operand.
            output: Nested::column(Kind::Other, false),
        })
    }

    /// The type of the result as a column, if it has a known type.
    pub(in crate::orm) fn kind(&self) -> Option<Kind> {
        let kind = self.output.kind;
        (kind != Kind::Other && self.form.operator().is_none()).then_some(kind)
    }

    pub(in crate::orm) fn output(&self) -> Nested {
        self.output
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
        let filters = match &self.values {
            Values::Plan(annotated) => return annotated.bind(index, integers),
            Values::Filters(filters) => filters,
        };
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
        match filters.get(filter).map(Arc::as_ref) {
            Some(Step::Filter(filter, _)) => filter.bind(item, integers),
            _ => Err(PyIndexError::new_err("Invalid subquery filter")),
        }
    }

    pub(in crate::orm) fn replay<'py>(&self, py: Python<'py>) -> PyResult<Bound<'py, PyAny>> {
        let snapshot = self.snapshot.bind(py);
        if self.expression {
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

impl Query {
    /// Tell if each operand of a set operation can take the aliases of a subquery.
    fn is_operand(&self) -> bool {
        let select = &self.select;
        if select
            .projection
            .as_ref()
            .is_none_or(|p| p.fields.len() != 1)
            || select.distinct_on()
            || select.loaded.is_some()
            || !select.orders_by_name()
        {
            return false;
        }
        if let Some(combined) = self.combined() {
            return combined.parts().iter().all(Self::is_operand);
        }
        let predicates: Vec<_> = self.filters().map(|filter| &filter.predicate).collect();
        // Django gives an operand with a subquery another alias prefix than its sibling.
        let nested = predicates
            .iter()
            .any(|p| Filter::contains_subquery(p) || splits(p))
            || select
                .annotations
                .as_ref()
                .is_some_and(|a| a.levels().next().is_some());
        !nested
            && self.schema.joins.as_ref().is_none_or(|joins| {
                let covers = joins.covers(&self.schema, select, &predicates, Terminal::All, true);
                covers.is_some()
            })
    }

    /// Give the tables of an operand the aliases of a subquery. Keep the current selection.
    pub(super) fn aliased_copy(
        &self,
        q_cls: &Bound<'_, PyType>,
        level: usize,
    ) -> PyResult<Option<Self>> {
        if let Some(combined) = self.combined() {
            return combined.aliased(self, q_cls, level);
        }
        // The text of an annotation contains the names of its tables.
        let Some(mut query) = self.rescoped(q_cls, level)? else {
            return Ok(None);
        };
        let mut select = self.select.clone();
        select.annotations = query.select.annotations;
        if let Some(projection) = &select.projection
            && projection.names.is_empty()
            && let Some(annotations) = &mut select.annotations
        {
            Arc::make_mut(annotations).mask(&query.schema, &projection.fields, false);
        }
        query.select = select;
        Ok(Some(query))
    }

    /// Repeat the operations on tables that have the aliases of a subquery.
    fn rescoped(&self, q_cls: &Bound<'_, PyType>, level: usize) -> PyResult<Option<Self>> {
        let Some(schema) = self.schema.scoped(level) else {
            return Ok(None);
        };
        let mut query = Self {
            schema: schema.clone(),
            select: Select::default(),
            steps: Vec::with_capacity(self.steps.len()),
        };
        let py = q_cls.py();
        for step in &self.steps {
            let next = match &**step {
                Step::Combine(_) | Step::Related(_) | Step::Load(..) => None,
                Step::Filter(filter, negate) => {
                    let (args, kwargs) = filter.replay(q_cls, Source::Plan)?;
                    query.filter(q_cls, &args, &kwargs, *negate)?
                }
                Step::Annotate(range, visible) => {
                    let items = self.select.annotations.as_ref().expect("annotated step");
                    let inputs = items.replay(range.clone(), q_cls, Source::Plan)?;
                    query.annotate(q_cls, &inputs.to_tuple(), *visible)?
                }
                Step::Compare(test) => match &test.value {
                    Right::Scalar(value) => {
                        let kwargs = PyDict::new(py);
                        kwargs.set_item(&test.key, value.python(py)?)?;
                        query.filter(q_cls, &PyTuple::empty(py), &kwargs, false)?
                    }
                    Right::Expression(_, tree) => {
                        query.compare(PyString::new(py, &test.key).as_any(), tree.bind(py))
                    }
                },
                Step::Order(keys, _) => query.order_by(keys.bind(py)),
                Step::Distinct(keys) => query.distinct(keys.bind(py)),
                Step::Reverse => query.reverse(),
                Step::Project(names, _) => query.project(names.bind(py)),
                Step::Slice(start, stop) => query.slice(*start, *stop),
            };
            let Some(next) = next else {
                return Ok(None);
            };
            query = next;
        }
        // Django numbers the aliases of a repeated join in filter order.
        Ok(Arc::ptr_eq(&query.schema, &schema).then_some(query))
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
