//! Immutable query plans at the Django boundary.
//!
//! Each clone shares the model schema and previous operations. Keep validated
//! inputs for Django only until a caller inspects or extends the query.

mod combined;
mod subquery;

pub(super) use subquery::{Existence, Subquery};

use std::ops::Range;
use std::sync::Arc;

use pyo3::prelude::*;
use pyo3::types::{PyDict, PyList, PyString, PyTuple, PyType};

use super::annotated_sql;
use super::annotations::{ALIAS, Annotations, Comparison, Input, Right};
use super::expressions::FUNCTION;
use super::joins::{JoinStep, Link};
use super::plan::{Field, Kind, Predicate, Projection, Schema, Select, Terminal};
use super::predicate::{Filter, Source};
use super::summary::Summary;
use super::{sql, writes};

enum Step {
    Combine(combined::Combined),
    Filter(Filter, bool),
    Annotate(Range<usize>, bool),
    Compare(Comparison),
    /// The keys of order_by() and, if one of them is an expression, their description.
    Order(Py<PyTuple>, Option<Py<PyTuple>>),
    Distinct(Py<PyTuple>),
    Reverse,
    Project(Py<PyTuple>, Arc<Projection>),
    Related(Py<PyTuple>),
    /// The arguments, the operation and the attributes that it keeps.
    Load(Py<PyTuple>, bool, Py<PyTuple>),
    Slice(usize, Option<usize>),
}

#[derive(Clone)]
#[pyclass(frozen, name = "_OrmQuery", module = "django_bolt._core")]
struct Query {
    schema: Arc<Schema>,
    select: Select,
    steps: Vec<Arc<Step>>,
}

impl Query {
    fn filters(&self) -> impl Iterator<Item = &Filter> {
        self.steps.iter().filter_map(|step| match &**step {
            Step::Filter(filter, _) => Some(filter),
            _ => None,
        })
    }

    fn join_history(&self) -> impl Iterator<Item = JoinStep<'_>> + Clone {
        self.steps.iter().filter_map(|step| match &**step {
            Step::Filter(filter, _) => Some(JoinStep::Filter(&filter.predicate)),
            Step::Project(_, projection) => Some(JoinStep::Project(&projection.fields)),
            Step::Annotate(range, _) => Some(JoinStep::Annotate(range)),
            Step::Compare(test) => Some(JoinStep::Compare(test)),
            _ => None,
        })
    }

    fn comparisons(&self) -> impl Iterator<Item = &Comparison> {
        self.steps.iter().filter_map(|step| match &**step {
            Step::Compare(test) => Some(test),
            _ => None,
        })
    }

    fn push(&self, select: Select, step: Step) -> Option<Self> {
        // Django can add or drop columns of a deferred model for these steps.
        if self.select.loaded.is_some()
            && !matches!(
                step,
                Step::Filter(..)
                    | Step::Annotate(..)
                    | Step::Compare(_)
                    | Step::Order(..)
                    | Step::Related(_)
                    | Step::Reverse
                    | Step::Slice(..)
            )
        {
            return None;
        }
        // Limit work for long programmatic chains. Django can replay the prefix.
        if self.steps.len() >= 64
            || self.combined().is_some()
                && !matches!(
                    step,
                    Step::Order(..) | Step::Reverse | Step::Project(..) | Step::Slice(..)
                )
        {
            return None;
        }
        let mut steps = Vec::with_capacity(self.steps.len() + 1);
        steps.extend_from_slice(&self.steps);
        steps.push(Arc::new(step));
        Some(Self {
            schema: self.schema.clone(),
            select,
            steps,
        })
    }
}

fn names(items: &Bound<'_, PyTuple>) -> Option<Vec<String>> {
    if !items.is_exact_instance_of::<PyTuple>() {
        return None;
    }
    items
        .iter()
        .map(|item| {
            item.cast_exact::<PyString>()
                .ok()?
                .to_str()
                .ok()
                .map(str::to_owned)
        })
        .collect()
}

type FieldInfo = (String, String, String, String, bool);

#[pyfunction]
fn _orm_query(
    table: String,
    fields: Vec<FieldInfo>,
    pk: usize,
    ordering: Vec<String>,
    version: (u8, u8),
) -> Option<Query> {
    let fields = fields
        .into_iter()
        .map(|(name, attname, column, kind, nullable)| {
            let kind = Kind::parse(&kind)?;
            Some(Field {
                name,
                attname,
                column,
                kind,
                nullable,
            })
        })
        .collect::<Option<_>>()?;
    Some(Query {
        schema: Arc::new(Schema::new(table, fields, pk, ordering, version)?),
        select: Select::default(),
        steps: Vec::new(),
    })
}

type LinkInfo = (
    String,
    usize,
    usize,
    usize,
    bool,
    bool,
    Py<Query>,
    Vec<String>,
);

#[pymethods]
impl Query {
    #[pyo3(signature = (links, selected, ordering, trimmed=None))]
    fn join_graph(
        &self,
        py: Python<'_>,
        links: Vec<LinkInfo>,
        selected: Vec<usize>,
        ordering: Option<Vec<String>>,
        trimmed: Option<Vec<(usize, String)>>,
    ) -> Option<Self> {
        if !self.steps.is_empty() {
            return None;
        }
        let links = links
            .into_iter()
            .map(
                |(path, parent, left, right, reverse, many, child, ordering)| Link {
                    path,
                    parent,
                    left,
                    right,
                    reverse,
                    many,
                    child: child.bind(py).get().schema.clone(),
                    ordering,
                },
            )
            .collect();
        let mut schema = Schema::join_graph(&self.schema, links, selected, ordering)?;
        if let Some(targets) = trimmed {
            // Only compare these table identities. They never enter the SQL.
            Arc::get_mut(schema.joins.as_mut()?)?.trimmed = targets
                .into_iter()
                .map(|(field, table)| (field, format!(r#""{table}""#)))
                .collect();
        }
        Some(Self {
            schema: Arc::new(schema),
            select: Select::default(),
            steps: Vec::new(),
        })
    }

    #[pyo3(signature = (q_cls, snapshot, form, level=None))]
    fn as_subquery(
        &self,
        q_cls: &Bound<'_, PyType>,
        snapshot: Py<PyAny>,
        form: &str,
        level: Option<usize>,
    ) -> PyResult<Option<Subquery>> {
        Subquery::new(self, q_cls, snapshot, form, level)
    }

    /// Give the tables the aliases that Django gives a nested query.
    #[pyo3(signature = (prefix, start=0))]
    fn aliased(&self, prefix: &str, start: usize) -> Option<Self> {
        if !self.steps.is_empty() {
            return None;
        }
        let level = super::scope::level(prefix)?;
        let schema = if start == 0 {
            self.schema.scoped(level)?
        } else {
            self.schema.renamed(super::scope::PREFIXES[level], start)?
        };
        Some(Self {
            schema,
            select: Select::default(),
            steps: Vec::new(),
        })
    }

    #[pyo3(signature = (operation, others, all, resolved=false))]
    fn combine_queries(
        &self,
        py: Python<'_>,
        operation: &str,
        others: Vec<Py<Query>>,
        all: bool,
        resolved: bool,
    ) -> Option<Self> {
        self.combine(py, operation, others, all, resolved)
    }

    /// Match no rows, as `Query.set_empty()`. Only a live query has this state.
    fn none(&self) -> Self {
        let mut query = self.clone();
        query.select.empty = true;
        query
    }

    fn with_joins(&self, expanded: &Self) -> Option<Self> {
        if self.combined().is_some() {
            return self.join_combined(expanded);
        }
        // A new path can expose a column named like an earlier aggregate,
        // e.g. parent__count. Django gives the annotation precedence.
        if self.select.annotations.as_ref().is_some_and(|annotations| {
            annotations
                .items
                .iter()
                .any(|item| expanded.schema.find(&item.alias).is_some())
        }) {
            return None;
        }
        Some(Self {
            schema: Schema::extend_joins(&self.schema, &expanded.schema)?,
            ..self.clone()
        })
    }

    fn select_related(&self, keys: &Bound<'_, PyTuple>) -> Option<Self> {
        if self.select.projection.is_some() {
            return None;
        }
        self.push(self.select.clone(), Step::Related(keys.clone().unbind()))
    }

    /// Load a subset of the model's columns, in the order of the model.
    fn load(
        &self,
        fields: &Bound<'_, PyTuple>,
        defer: bool,
        attributes: &Bound<'_, PyTuple>,
    ) -> Option<Self> {
        let select = &self.select;
        if select.loaded.is_some()
            || select.projection.is_some()
            || select.distinct.is_some()
            || self.has_aggregates()
        {
            return None;
        }
        let columns: Vec<_> = names(attributes)?
            .iter()
            .map(|name| self.schema.find(name))
            .collect::<Option<_>>()?;
        if !columns.contains(&self.schema.pk_order.field) {
            return None;
        }
        let step = Step::Load(fields.clone().unbind(), defer, attributes.clone().unbind());
        let mut plan = self.push(select.clone(), step)?;
        plan.select.loaded = Some(columns.into());
        Some(plan)
    }

    /// Load a subset of the columns of each model of select_related().
    fn load_related(&self, models: Vec<Vec<String>>) -> Option<Self> {
        let columns = self.schema.joins.as_ref()?.load(&models)?;
        let mut query = self.clone();
        query.select.related = Some(columns.into());
        Some(query)
    }

    /// The arguments of only() or defer(), and a flag for defer().
    #[getter]
    fn loading(&self, py: Python<'_>) -> Option<(Py<PyTuple>, bool)> {
        self.steps.iter().rev().find_map(|step| match &**step {
            Step::Load(fields, defer, _) => Some((fields.clone_ref(py), *defer)),
            _ => None,
        })
    }

    /// The attributes of a row after only() or defer().
    #[getter]
    fn loaded(&self, py: Python<'_>) -> Option<Py<PyTuple>> {
        self.select.loaded.as_ref()?;
        // The columns of a combined query are those of its first operand.
        if let Some(combined) = self.combined() {
            return combined.first().loaded(py);
        }
        self.steps.iter().rev().find_map(|step| match &**step {
            Step::Load(_, _, attributes) => Some(attributes.clone_ref(py)),
            _ => None,
        })
    }

    /// Check that this plan renders exactly the joins of a live query.
    fn matches_joins(&self, joins: Vec<(bool, bool)>) -> bool {
        self.schema.joins.as_ref().is_some_and(|graph| {
            let filters = self.filters().map(|filter| &filter.predicate);
            graph.matches_existing(&self.select, filters, &joins)
        })
    }

    /// Reuse the builder for concrete Django lookups in their original order.
    /// Read and validate the whole AND before parsing it as one filter step.
    #[pyo3(signature = (q_cls, guard, children, classes, targets, joins=None, annotations=None, nested=None, scoped=false))]
    #[allow(clippy::too_many_arguments)] // Python passes the live state of one query.
    fn filter_resolved<'py>(
        &self,
        q_cls: &Bound<'py, PyType>,
        guard: &super::guard::SchemaGuard,
        children: &Bound<'py, PyList>,
        classes: &Bound<'py, PyDict>,
        targets: &Bound<'py, PyDict>,
        joins: Option<&Bound<'py, PyDict>>,
        annotations: Option<&Bound<'py, PyDict>>,
        nested: Option<&Bound<'py, PyAny>>,
        scoped: bool,
    ) -> PyResult<Option<Self>> {
        let Some((args, guards)) = guard.conditions(
            q_cls,
            children,
            classes,
            targets,
            joins,
            annotations,
            nested,
            scoped,
        )?
        else {
            return Ok(None);
        };
        let Some(plan) = self.filter(q_cls, &args, &PyDict::new(children.py()), false)? else {
            return Ok(None);
        };
        if guards.optional {
            let mut tests = Vec::with_capacity(guards.tests.len());
            let filter = plan.filters().last();
            if !filter.is_some_and(|f| f.predicate.guards(&plan.schema, false, &mut tests))
                || tests != guards.tests
            {
                return Ok(None);
            }
        }
        Ok(Some(plan))
    }

    fn filter(
        &self,
        q_cls: &Bound<'_, PyType>,
        args: &Bound<'_, PyTuple>,
        kwargs: &Bound<'_, PyDict>,
        negate: bool,
    ) -> PyResult<Option<Self>> {
        if self.select.is_sliced() {
            return Ok(None);
        }
        if !negate
            && args.is_empty()
            && let Some(annotations) = &self.select.annotations
            && let Some(test) =
                annotations.scalar_comparison(&self.schema, kwargs, self.filters().count())
        {
            return Ok(self.push(self.select.clone(), Step::Compare(test)));
        }
        let parse = |schema| {
            Filter::parse_with_annotations(
                schema,
                Some(&self.select),
                q_cls,
                args,
                kwargs,
                negate,
                self.join_history(),
            )
        };
        let Some(mut filter) = parse(&self.schema)? else {
            return Ok(None);
        };
        // push() already shares the schema. Only replace it when the
        // filter actually introduces a new alias for a repeated join.
        let mut replacement = None;
        if let Some(joins) = &self.schema.joins {
            let Some(repeated) = joins.filter_paths(&filter.predicate).and_then(|paths| {
                joins.repeated(&self.select, self.filters().map(|f| &f.predicate), paths)
            }) else {
                return Ok(None);
            };
            if repeated != 0 {
                let Some(expanded) = joins.duplicate(&self.schema, repeated) else {
                    return Ok(None);
                };
                let Some(scoped) = parse(&expanded)? else {
                    return Ok(None);
                };
                filter = scoped;
                replacement = Some(expanded);
            }
        }
        let mut select = self.select.clone();
        if let (Some(joins), Some(expanded)) = (&self.schema.joins, &replacement)
            && select.follow_joins(joins, expanded).is_none()
        {
            return Ok(None);
        }
        if filter.has_operands() {
            select.annotations.get_or_insert_with(Arc::default);
        }
        if let Some(annotations) = &mut select.annotations
            && annotations.promoted != 0
        {
            let schema = replacement.as_ref().unwrap_or(&self.schema);
            let Some(required) = schema
                .joins
                .as_ref()
                .map_or(Some(0), |joins| joins.required(&filter.predicate))
            else {
                return Ok(None);
            };
            Arc::make_mut(annotations).promoted &= !required;
        }
        let mut query = self.push(select, Step::Filter(filter, negate));
        if let (Some(query), Some(schema)) = (query.as_mut(), replacement) {
            query.schema = schema;
        }
        Ok(query)
    }

    fn compare(&self, key: &Bound<'_, PyAny>, tree: &Bound<'_, PyTuple>) -> Option<Self> {
        if self.is_sliced() {
            return None;
        }
        let mut select = self.select.clone();
        let annotations = select.annotations.get_or_insert_with(Arc::default);
        let test = annotations.comparison(
            &self.schema,
            super::value::string(key)?,
            Input::Expression(tree),
            self.filters().count(),
        )?;
        if test.field < ALIAS {
            Arc::make_mut(annotations)
                .comparison_fields
                .push(test.field);
        }
        if let Some(joins) = &self.schema.joins {
            let paths = joins.path(test.field)
                | match &test.value {
                    Right::Expression(expr, _) => expr.paths,
                    Right::Scalar(_) => 0,
                };
            let repeated =
                joins.repeated(&self.select, self.filters().map(|f| &f.predicate), paths)?;
            if repeated != 0 {
                let mut scoped = self.clone();
                scoped.schema = joins.duplicate(&self.schema, repeated)?;
                scoped.select.follow_joins(joins, &scoped.schema)?;
                return scoped.compare(key, tree);
            }
            let annotations = Arc::make_mut(annotations);
            annotations.comparison_paths |= paths;
            // Django returns no inner join votes for annotation lookups,
            // including joins added while resolving F() on the right.
            if test.field < ALIAS {
                annotations.comparison_required |= paths;
                annotations.promoted &= !paths;
            }
        }
        self.push(select, Step::Compare(test))
    }

    fn annotate(
        &self,
        q_cls: &Bound<'_, PyType>,
        inputs: &Bound<'_, PyTuple>,
        visible: bool,
    ) -> PyResult<Option<Self>> {
        let mut select = self.select.clone();
        let Some(range) = select.annotate(&self.schema, q_cls, inputs, visible)? else {
            return Ok(None);
        };
        if let Some(joins) = &self.schema.joins
            && let Some(annotations) = select.annotations.clone()
        {
            for condition in range.clone().flat_map(|i| annotations.conditions(i)) {
                let previous = self.filters().map(|f| &f.predicate);
                let Some(promoted) =
                    joins.promoted(&self.schema.fields, &select, previous, &condition.predicate)
                else {
                    return Ok(None);
                };
                if promoted != 0 {
                    let annotations = select.annotations.get_or_insert_with(Arc::default);
                    Arc::make_mut(annotations).promoted |= promoted;
                }
            }
        }
        Ok(self.push(select, Step::Annotate(range, visible)))
    }

    /// Django shares existing lookup objects with the next filtered clone.
    /// A comparison can add a predicate without an indexed field lookup.
    #[getter]
    fn has_predicates(&self) -> bool {
        self.steps
            .iter()
            .any(|step| matches!(&**step, Step::Filter(_, _) | Step::Compare(_)))
    }

    #[getter]
    fn has_annotations(&self) -> bool {
        self.select.annotations.is_some()
    }

    #[getter]
    fn has_aggregates(&self) -> bool {
        self.select
            .annotations
            .as_ref()
            .is_some_and(|a| a.groups.is_some())
    }

    #[getter]
    fn has_windows(&self) -> bool {
        self.select
            .annotations
            .as_ref()
            .is_some_and(|a| a.items.iter().any(|item| item.is_window()))
    }

    /// Tell if an annotation needs the checks of the database functions.
    #[getter]
    fn has_functions(&self) -> bool {
        self.needs() & FUNCTION != 0
    }

    /// The checks that the annotations of this query and of its operands need.
    #[getter]
    fn needs(&self) -> u8 {
        let annotations = self.select.annotations.iter();
        let sources = annotations.flat_map(|a| a.items.iter().filter_map(|a| a.source.as_ref()));
        let ordered = self.select.ordered_expressions();
        let needs = sources.chain(ordered).map(|expr| expr.needs);
        let needs = needs.chain(self.filters().map(Filter::needs));
        let needs = needs.fold(0, |all, needs| all | needs);
        self.combined().map_or(needs, |combined| {
            let parts = combined.parts().iter();
            parts.fold(needs, |needs, part| needs | part.needs())
        })
    }

    fn annotation_shape<'py>(
        &self,
        py: Python<'py>,
    ) -> PyResult<Option<(Bound<'py, PyTuple>, Bound<'py, PyTuple>)>> {
        self.select
            .annotations
            .as_ref()
            .map(|annotations| annotations.shape(&self.schema, &self.select, py))
            .transpose()
    }

    fn expression_lookups<'py>(&self, py: Python<'py>) -> PyResult<Bound<'py, PyTuple>> {
        let mut lookups: Vec<_> = self
            .comparisons()
            .filter(|t| t.target.is_none())
            .map(|t| (Some(t.kind.lookup_name()), t.lookup))
            .collect();
        lookups.extend(
            self.filters()
                .flat_map(Filter::expression_lookups)
                .map(|&(kind, lookup)| (Some(kind.lookup_name()), lookup)),
        );
        // Explicit Lookups bypass field lookup registries.
        lookups.extend(
            self.filters()
                .flat_map(Filter::conditions)
                .map(|&lookup| (None, lookup)),
        );
        if let Some(annotations) = &self.select.annotations {
            let conditions = (0..annotations.items.len()).flat_map(|i| annotations.conditions(i));
            lookups.extend(
                conditions
                    .flat_map(|filter| filter.expression_lookups())
                    .map(|&(kind, lookup)| (Some(kind.lookup_name()), lookup)),
            );
            lookups.extend(
                annotations
                    .items
                    .iter()
                    .filter_map(|a| Some((None, a.lookup?))),
            );
        }
        PyTuple::new(py, lookups)
    }

    fn reverse(&self) -> Option<Self> {
        let mut select = self.select.clone();
        select.reverse()?;
        self.push(select, Step::Reverse)
    }

    #[getter]
    fn is_sliced(&self) -> bool {
        self.select.is_sliced()
    }

    /// Tell if Django adds a node that matches no rows. A slice of no rows has one.
    #[getter]
    fn is_empty(&self) -> bool {
        self.select.is_empty()
    }

    #[getter]
    fn first_from_cache(&self) -> bool {
        self.select.first_from_cache(&self.schema)
    }

    fn order_by(&self, keys: &Bound<'_, PyTuple>) -> Option<Self> {
        if self.combined().is_some() {
            return self.order_combined(keys, names(keys)?);
        }
        let mut select = self.select.clone();
        select.order_by(&self.schema, names(keys)?)?;
        self.push(select, Step::Order(keys.clone().unbind(), None))
    }

    /// Order by expressions. The inputs describe the keys, which only Django reads again.
    fn order_by_expressions(
        &self,
        keys: &Bound<'_, PyTuple>,
        inputs: &Bound<'_, PyTuple>,
        q_cls: &Bound<'_, PyType>,
    ) -> Option<Self> {
        if self.combined().is_some() || keys.len() != inputs.len() {
            return None;
        }
        let mut select = self.select.clone();
        select.order_by_expressions(&self.schema, inputs, q_cls)?;
        let step = Step::Order(keys.clone().unbind(), Some(inputs.clone().unbind()));
        self.push(select, step)
    }

    /// The current keys of order_by() and their description, if one of them is an expression.
    #[getter]
    fn order_expressions(&self, py: Python<'_>) -> Option<(Py<PyTuple>, Py<PyTuple>)> {
        if self.select.orders_by_name() {
            return None;
        }
        self.steps.iter().rev().find_map(|step| match &**step {
            Step::Order(keys, Some(inputs)) => Some((keys.clone_ref(py), inputs.clone_ref(py))),
            _ => None,
        })
    }

    fn distinct(&self, keys: &Bound<'_, PyTuple>) -> Option<Self> {
        let mut select = self.select.clone();
        select.distinct(&self.schema, names(keys)?)?;
        self.push(select, Step::Distinct(keys.clone().unbind()))
    }

    #[getter]
    fn distinct_fields(&self, py: Python<'_>) -> Option<Py<PyTuple>> {
        self.select.distinct.as_ref()?;
        if let Some(combined) = self.combined() {
            return combined.first().distinct_fields(py);
        }
        self.steps.iter().rev().find_map(|step| match &**step {
            Step::Distinct(keys) => Some(keys.clone_ref(py)),
            _ => None,
        })
    }

    fn project(&self, columns: &Bound<'_, PyTuple>) -> Option<Self> {
        let mut select = self.select.clone();
        select.project(&self.schema, names(columns)?)?;
        let projection = select.projection.clone()?;
        self.push(select, Step::Project(columns.clone().unbind(), projection))
    }

    /// Select columns, and group by the keys that a live query resolved.
    fn group(&self, columns: &Bound<'_, PyTuple>, keys: &Bound<'_, PyTuple>) -> Option<Self> {
        let mut query = self.project(columns)?;
        let keys = names(keys)?;
        let annotations = Arc::make_mut(query.select.annotations.as_mut()?);
        annotations.group(&self.schema, &keys)?;
        Some(query)
    }

    #[pyo3(signature = (start, stop))]
    fn slice(&self, start: usize, stop: Option<usize>) -> Option<Self> {
        let mut select = self.select.clone();
        select.slice(start, stop)?;
        self.push(select, Step::Slice(start, stop))
    }

    #[pyo3(signature = (latest=false))]
    fn lookups<'py>(&self, py: Python<'py>, latest: bool) -> PyResult<Bound<'py, PyTuple>> {
        let logical = |(field, lookup)| (self.schema.lookup_field(field), lookup);
        if let Some(annotations) = &self.select.annotations {
            let start = if latest {
                self.steps.len().saturating_sub(1)
            } else {
                0
            };
            let mut keys = Vec::new();
            for step in &self.steps[start..] {
                match &**step {
                    Step::Filter(filter, _) => keys.extend_from_slice(filter.lookups()),
                    Step::Annotate(range, _) => {
                        for filter in range.clone().flat_map(|i| annotations.conditions(i)) {
                            keys.extend_from_slice(filter.lookups());
                        }
                    }
                    Step::Compare(test) => {
                        if let Some(index) = test.target {
                            keys.push((index, test.lookup));
                        }
                    }
                    _ => {}
                }
            }
            for expr in self.select.ordered_expressions() {
                keys.extend(expr.filters.iter().flat_map(|f| f.lookups()).copied());
            }
            return PyTuple::new(py, keys.into_iter().map(logical));
        }
        if latest {
            return match self.steps.last().map(Arc::as_ref) {
                Some(Step::Filter(filter, _)) => {
                    PyTuple::new(py, filter.lookups().iter().copied().map(logical))
                }
                _ => Ok(PyTuple::empty(py)),
            };
        }
        let mut filters = self.filters();
        let Some(first) = filters.next() else {
            return Ok(PyTuple::empty(py));
        };
        // A single filter already has an exact-size slice. Pass that
        // directly to PyTuple instead of collecting a temporary Vec.
        let Some(second) = filters.next() else {
            return PyTuple::new(py, first.lookups().iter().copied().map(logical));
        };
        let keys: Vec<_> = [first, second]
            .into_iter()
            .chain(filters)
            .flat_map(|f| f.lookups().iter().copied())
            .collect();
        PyTuple::new(py, keys.into_iter().map(logical))
    }

    /// Materialize the operation log only when Django takes over.
    fn steps<'py>(&self, q_cls: &Bound<'py, PyType>) -> PyResult<Bound<'py, PyList>> {
        let py = q_cls.py();
        let ops = PyList::empty(py);
        for step in &self.steps {
            match &**step {
                Step::Combine(combined) => combined.replay(&ops)?,
                Step::Filter(filter, negate) => {
                    let (args, kwargs) = filter.replay(q_cls, Source::Django)?;
                    let operation = match (*negate, filter.has_operands()) {
                        (false, false) => "filter",
                        (true, false) => "exclude",
                        (false, true) => "filter_expression",
                        (true, true) => "exclude_expression",
                    };
                    ops.append((operation, args, kwargs))?;
                }
                Step::Annotate(range, select) => {
                    let items = self.select.annotations.as_ref().expect("annotated step");
                    let bindings = items.replay(range.clone(), q_cls, Source::Django)?;
                    ops.append((
                        if *select { "annotate" } else { "alias" },
                        bindings,
                        PyDict::new(py),
                    ))?;
                }
                Step::Compare(test) => {
                    let kwargs = PyDict::new(py);
                    let operation = match &test.value {
                        Right::Scalar(value) => {
                            kwargs.set_item(&test.key, value.python(py)?)?;
                            "compare"
                        }
                        Right::Expression(_, tree) => {
                            kwargs.set_item(&test.key, tree.bind(py))?;
                            if test.field >= ALIAS {
                                "compare"
                            } else {
                                "expression"
                            }
                        }
                    };
                    ops.append((operation, PyTuple::empty(py), kwargs))?;
                }
                Step::Reverse => ops.append(("reverse", PyTuple::empty(py), PyDict::new(py)))?,
                Step::Order(keys, _) => ops.append(("order_by", keys.bind(py), PyDict::new(py)))?,
                Step::Distinct(keys) => ops.append(("distinct", keys.bind(py), PyDict::new(py)))?,
                Step::Project(names, _) => {
                    ops.append(("values", names.bind(py), PyDict::new(py)))?
                }
                Step::Related(names) => {
                    ops.append(("select_related", names.bind(py), PyDict::new(py)))?
                }
                Step::Load(fields, defer, _) => ops.append((
                    if *defer { "defer" } else { "only" },
                    fields.bind(py),
                    PyDict::new(py),
                ))?,
                Step::Slice(start, stop) => {
                    ops.append(("slice", (start, stop), PyDict::new(py)))?
                }
            }
        }
        Ok(ops)
    }

    fn compile<'py>(
        &self,
        operation: &str,
        integers: &Bound<'py, PyTuple>,
    ) -> PyResult<Option<(String, Bound<'py, PyTuple>)>> {
        let terminal = match operation {
            "all" => Terminal::All,
            "first" => Terminal::First,
            "last" => Terminal::Last,
            "get" => Terminal::Get,
            "count" => Terminal::Count,
            "exists" => Terminal::Exists,
            _ => return Ok(None),
        };
        self.statement(terminal, integers)
    }

    fn compile_insert(
        &self,
        fields: Vec<String>,
        types: Vec<String>,
        conflict: &str,
        unique: Vec<String>,
        updates: Vec<String>,
    ) -> Option<String> {
        if self.schema.joins.is_some() || !self.steps.is_empty() {
            return None;
        }
        writes::insert(&self.schema, &fields, &types, conflict, &unique, &updates)
    }

    fn compile_update<'py>(
        &self,
        assignments: Vec<writes::Assignment<'py>>,
        integers: &Bound<'py, PyTuple>,
    ) -> PyResult<Option<writes::Compiled<'py>>> {
        let Some(filters) = self.write_filters() else {
            return Ok(None);
        };
        writes::update(&self.schema, &filters, integers, assignments)
    }

    fn compile_delete<'py>(
        &self,
        integers: &Bound<'py, PyTuple>,
    ) -> PyResult<Option<writes::Compiled<'py>>> {
        let Some(filters) = self.write_filters() else {
            return Ok(None);
        };
        writes::delete(&self.schema, &filters, integers)
    }

    fn compile_bulk_update<'py>(
        &self,
        keys: Vec<Bound<'py, PyAny>>,
        batches: Vec<writes::Batch<'py>>,
        integers: &Bound<'py, PyTuple>,
    ) -> PyResult<Option<writes::Compiled<'py>>> {
        let Some(filters) = self.write_filters() else {
            return Ok(None);
        };
        writes::bulk_update(&self.schema, &filters, integers, keys, batches)
    }

    /// Resolve the arguments of aggregate() against the live columns and annotations.
    fn summary(
        &self,
        q_cls: &Bound<'_, PyType>,
        inputs: &Bound<'_, PyTuple>,
    ) -> PyResult<Option<Summary>> {
        Summary::parse(&self.schema, &self.select, q_cls, inputs)
    }

    /// Compile a summary of this same plan.
    fn compile_summary<'py>(
        &self,
        summary: &Bound<'py, Summary>,
        integers: &Bound<'py, PyTuple>,
    ) -> PyResult<Option<(String, Bound<'py, PyTuple>)>> {
        self.statement(Terminal::Summary(summary.get()), integers)
    }
}

impl Query {
    fn write_filters(&self) -> Option<Vec<&Filter>> {
        if self.schema.joins.is_some()
            || self.select.is_sliced()
            || self.steps.iter().any(|step| {
                !matches!(
                    &**step,
                    Step::Filter(..) | Step::Order(..) | Step::Project(..) | Step::Reverse
                )
            })
        {
            return None;
        }
        Some(self.filters().collect())
    }

    fn statement<'py>(
        &self,
        terminal: Terminal<'_>,
        integers: &Bound<'py, PyTuple>,
    ) -> PyResult<Option<(String, Bound<'py, PyTuple>)>> {
        if let Some(combined) = self.combined() {
            return combined.statement(self, terminal, integers);
        }
        if self.select.loaded.is_some()
            && self.select.related.is_none()
            && matches!(&self.schema.joins, Some(joins) if joins.selects_related())
        {
            return Ok(None);
        }
        let filters: Vec<_> = self.filters().collect();
        let empty = Annotations::default();
        let annotations = match &self.select.annotations {
            None if matches!(terminal, Terminal::Summary(_)) => Some(&empty),
            annotations => annotations.as_deref(),
        };
        if let Some(annotations) = annotations {
            let comparisons: Vec<_> = self.comparisons().collect();
            return annotated_sql::compile(
                &self.schema,
                &self.select,
                annotations,
                &filters,
                &comparisons,
                terminal,
                integers,
            );
        }
        let predicates: Vec<_> = filters.iter().map(|f| &f.predicate).collect();
        let Some(statement) = sql::compile(&self.schema, &self.select, &predicates, terminal)
        else {
            return Ok(None);
        };
        let mut params = Vec::with_capacity(statement.binds.len() + 1);
        if terminal == Terminal::Exists && !statement.sql.is_empty() {
            params.push(integers.get_item(1)?.call1((1,))?);
        }
        for (filter, value) in statement.binds {
            params.push(filters[filter].bind(value, integers)?);
        }
        Ok(Some((statement.sql, PyTuple::new(integers.py(), params)?)))
    }
}

pub(super) fn register(m: &Bound<'_, PyModule>) -> PyResult<()> {
    m.add_class::<Query>()?;
    m.add_class::<Subquery>()?;
    m.add_class::<Summary>()?;
    m.add_function(wrap_pyfunction!(_orm_query, m)?)?;
    Ok(())
}
