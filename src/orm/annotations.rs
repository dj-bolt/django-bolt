//! Resolve annotations as they are added. The model schema stays immutable.
//! Annotation IDs stay stable when later operations add joined model columns.

use super::expressions::{
    Aggregate, AggregateReader, Call, Context, Expression, ListOptions, Parameter, Top, Window,
};
use super::joins::Joins;
use super::plan::{Function, Kind, Projection, Schema, Select};
use super::predicate::{Filter, Source};
use super::query::Subquery;
use super::sql::{Clause, Statement, condition};
use super::value::{Scalar, string};
use pyo3::prelude::*;
use pyo3::types::{PyBool, PyDict, PyInt, PyList, PyNone, PyString, PyTuple, PyType};
use std::ops::Range;
use std::sync::Arc;

// Model fields grow from zero. The high bit identifies an annotation
// independently of the number of fields on the current join graph.
pub(super) const ALIAS: usize = 1 << (usize::BITS - 1);

fn comparison_operator(name: &str) -> Option<(&'static str, &'static str)> {
    match name {
        "exact" => Some(("exact", " = ")),
        "gt" => Some(("gt", " > ")),
        "gte" => Some(("gte", " >= ")),
        "lt" => Some(("lt", " < ")),
        "lte" => Some(("lte", " <= ")),
        _ => None,
    }
}

/// Split the lookup from the name of an annotation. Django reads the first
/// underscore of x___gt as a part of the lookup.
pub(super) fn split_lookup(key: &str) -> Option<(&str, &str)> {
    key.rsplit_once("__")
        .filter(|(name, _)| !name.ends_with('_'))
}

/// The tag, the function, the operand, DISTINCT, the FILTER and the default.
pub(super) type AggregateInput<'py> = (
    Bound<'py, PyAny>,
    Bound<'py, PyAny>,
    Bound<'py, PyAny>,
    Bound<'py, PyBool>,
    Bound<'py, PyAny>,
    Bound<'py, PyAny>,
);

/// Read an aggregate that is part of a tree. The options of a list follow its other values.
pub(super) fn aggregate_node<'py>(
    node: &Bound<'py, PyTuple>,
) -> Option<(AggregateInput<'py>, Bound<'py, PyAny>)> {
    Some((node.get_slice(0, 6).extract().ok()?, node.get_item(6).ok()?))
}

/// Read a default that Django binds with the output field of the aggregate.
pub(super) fn read_default(
    function: Function,
    output: Kind,
    default: &Bound<'_, PyAny>,
) -> Option<(Scalar, Kind)> {
    if function == Function::Count {
        return None;
    }
    let read = match output {
        Kind::Float if default.is_exact_instance_of::<PyInt>() => Kind::Int8,
        Kind::Float | Kind::Decimal => output,
        kind if kind.is_text() || kind.is_integer() => output,
        _ => return None,
    };
    Some((Scalar::read(read, default)?, output))
}

/// The FILTER of an aggregate.
pub(super) struct Condition {
    pub filter: Arc<Filter>,
    pub statement: Statement,
    /// Django adds parentheses when it resolves the aggregate again.
    single: bool,
}

/// The one column of a subquery, as the outer query reads it.
#[derive(Clone, Copy)]
pub(super) struct Nested {
    pub kind: Kind,
    /// A filter can compare this column.
    pub comparable: bool,
    /// Without a converter, the driver decodes the type of the inner column.
    pub converter: Option<&'static str>,
}

impl Nested {
    pub fn column(kind: Kind, comparable: bool) -> Self {
        Self {
            kind,
            comparable,
            converter: None,
        }
    }
}

/// Convert the value of an expression that is not a column.
fn scalar_converter(source: &Expression, kind: Kind) -> Option<&'static str> {
    if source.field.is_some() {
        return None;
    }
    match kind {
        // The driver can bind a float literal as a numeric.
        Kind::Float => Some("float"),
        // Integer powers can promote a decimal expression to double precision.
        Kind::Decimal => Some("decimal"),
        // A combined integer expression can produce double precision
        // (PostgreSQL exponentiation) or numeric (SUM of a bigint).
        kind if kind.is_integer() && !kind.is_auto() && !source.literal_only() => Some("int"),
        _ => None,
    }
}

pub(super) struct Annotation {
    pub lookup: Option<&'static str>,
    pub alias: String,
    pub function: Option<Function>,
    pub source: Option<Arc<Expression>>,
    distinct: bool,
    snapshot: Option<Py<PyTuple>>,
    pub filter: Option<Condition>,
    pub kind: Kind,
    /// Set for a subquery.
    nested: Option<Nested>,
    /// Set for a Q. Django groups by the columns of its lookups.
    condition: bool,
    /// Set for a window. The value is its converter.
    window: Option<Option<&'static str>>,
}

impl Annotation {
    fn parse(
        schema: &Schema,
        existing: &Annotations,
        q_cls: &Bound<'_, PyType>,
        input: &Bound<'_, PyTuple>,
        filter: Option<Filter>,
    ) -> Option<Self> {
        if input.len() != 5 {
            return None;
        }
        let alias = string(&input.get_item(0).ok()?)?.to_owned();
        if alias.is_empty()
            || !alias.chars().all(|c| c == '_' || c.is_alphanumeric())
            || schema.find(&alias).is_some()
            || existing.find(&alias).is_some()
        {
            return None;
        }
        let distinct = input
            .get_item(3)
            .ok()?
            .cast_exact::<PyBool>()
            .ok()?
            .is_true();
        let function = input.get_item(1).ok()?;
        let options = PyNone::get(function.py()).to_owned().into_any();
        let raw = input.get_item(2).ok()?;
        // Django found an aggregate in a resolved expression.
        let marked = function.is(PyBool::new(function.py(), true));
        if !marked && !function.is_none() {
            let function = Function::parse(string(&function)?, distinct)?;
            return Self::aggregate(
                schema, existing, q_cls, alias, function, distinct, raw, filter, &options,
            );
        }
        if distinct || filter.is_some() {
            return None;
        }
        let mut lookup = None;
        let mut nested = None;
        let tree = raw.cast_into_exact::<PyTuple>().ok()?;
        if string(&tree.get_item(0).ok()?) == Some("WIN") {
            return (!marked)
                .then(|| Self::window(schema, existing, q_cls, alias, tree))
                .flatten();
        }
        let condition = string(&tree.get_item(0).ok()?)? == "Q";
        let source = if let Ok(operand) = tree.get_item(1).ok()?.cast_exact::<Subquery>() {
            if tree.len() != 2 {
                return None;
            }
            nested = Some(operand.get().output());
            Expression::subquery(operand, schema)?
        } else if let Some((name, source)) = existing.lookup(schema, q_cls, &tree) {
            lookup = Some(name);
            source
        } else {
            existing.expression(schema, Some(q_cls), &tree, true)?
        };
        // Django can group by an operand of an aggregate expression. Such a key
        // has no alias, and Django compares it with the other keys by its arguments.
        if marked && !source.contains_aggregate()
            || source.contains_aggregate()
                && source.group_keys().iter().any(|key| key.field.is_none())
        {
            return None;
        }
        Some(Self {
            lookup,
            alias,
            function: None,
            kind: source.kind?,
            source: Some(source),
            distinct,
            snapshot: Some(tree.unbind()),
            filter: None,
            nested,
            condition,
            window: None,
        })
    }

    #[allow(clippy::too_many_arguments)] // The arguments of one aggregate.
    fn aggregate(
        schema: &Schema,
        existing: &Annotations,
        q_cls: &Bound<'_, PyType>,
        alias: String,
        function: Function,
        distinct: bool,
        raw: Bound<'_, PyAny>,
        filter: Option<Filter>,
        options: &Bound<'_, PyAny>,
    ) -> Option<Self> {
        let read =
            |tree: &Bound<'_, PyTuple>| existing.expression(schema, Some(q_cls), tree, false);
        let options = ListOptions::parse(options, function, read)?;
        let (source, snapshot, kind) = if raw.is_none() {
            if function != Function::Count || distinct || filter.is_some() {
                return None;
            }
            (None, None, Kind::Int4)
        } else {
            let tree = raw.cast_into_exact::<PyTuple>().ok()?;
            let mut source = read(&tree)?;
            let kind = function.output(source.kind?)?;
            if let Some(options) = &options {
                source = source.with_options(options, schema)?;
            }
            (Some(source), Some(tree.unbind()), kind)
        };
        let filter = if let Some(filter) = filter {
            let (statement, Clause::Terms(_), single) = condition(schema, &filter.predicate, &[])?
            else {
                return None;
            };
            Some(Condition {
                filter: Arc::new(filter),
                statement,
                single,
            })
        } else {
            None
        };
        Some(Self {
            lookup: None,
            alias,
            function: Some(function),
            source,
            distinct,
            snapshot,
            filter,
            kind,
            nested: None,
            condition: false,
            window: None,
        })
    }

    fn window(
        schema: &Schema,
        existing: &Annotations,
        q_cls: &Bound<'_, PyType>,
        alias: String,
        tree: Bound<'_, PyTuple>,
    ) -> Option<Self> {
        let read = |tree: &Bound<'_, PyTuple>| existing.expression(schema, Some(q_cls), tree, true);
        let window = Window::parse(&tree, read)?;
        let name = window.function.get_item(0).ok()?;
        let (function, converter) = match string(&name)? {
            "AGG" => {
                let (item, default) = existing.aggregate_item(schema, q_cls, &window.function)?;
                if !default.is_none() || item.function.is_none_or(Function::is_list) {
                    return None;
                }
                let operand = item.operand(schema.joins.as_deref(), true);
                (operand, item.cast())
            }
            name => {
                let args = window.function.get_item(1).ok()?;
                let call = Call::parse(name, args.cast_exact().ok()?, read)?;
                let converter = call
                    .source
                    .and_then(|source| scalar_converter(&source, source.kind?));
                (call.expression, converter)
            }
        };
        let source = window.over(&function)?;
        Some(Self {
            lookup: None,
            alias,
            function: None,
            kind: source.kind?,
            source: Some(source),
            distinct: false,
            snapshot: Some(tree.unbind()),
            filter: None,
            nested: None,
            condition: false,
            window: Some(converter),
        })
    }

    pub fn is_window(&self) -> bool {
        self.window.is_some()
    }

    /// The SQL of an annotation that only renames a column.
    pub fn column<'a>(&self, schema: &'a Schema) -> Option<&'a str> {
        let field = self
            .source
            .as_ref()
            .filter(|_| self.function.is_none())?
            .field?;
        schema.columns.get(field).map(String::as_str)
    }

    pub fn is_literal(&self) -> bool {
        self.function.is_none() && self.source.as_ref().is_some_and(|s| s.literal_only())
    }

    /// The number of nested queries below a subquery in this annotation.
    pub fn level(&self) -> Option<usize> {
        self.source.as_ref()?.level
    }

    /// Tell if Django puts a filter on this annotation in HAVING.
    pub fn has_aggregate(&self) -> bool {
        self.function.is_some() || !self.is_window() && self.has_operand_keys()
    }

    /// Tell if Django groups by the operands of this annotation, not by its result.
    pub fn has_operand_keys(&self) -> bool {
        self.function.is_none() && self.source.as_ref().is_some_and(|s| s.contains_aggregate())
    }

    /// Tell if Django groups by this annotation, or by an operand of it.
    pub fn group_key(&self) -> bool {
        self.function.is_none()
            && self
                .source
                .as_ref()
                .is_some_and(|s| !s.group_keys().is_empty())
    }

    /// Add the keys that Query.set_group_by() takes from this selected annotation.
    fn add_groups(&self, field: usize, groups: &mut Vec<usize>) {
        if self.has_aggregate() || self.is_window() {
            for column in self.group_columns() {
                if !groups.contains(&column) {
                    groups.push(column);
                }
            }
        } else if self.group_key() {
            groups.push(field);
        }
    }

    /// Tell if a key of an operand is not a plain column.
    fn has_expression_keys(&self) -> bool {
        let mut keys = self.source.iter().flat_map(|source| source.group_keys());
        keys.any(|key| key.field.is_none())
    }

    /// The columns that an expression with an aggregate groups by.
    pub fn group_columns(&self) -> impl Iterator<Item = usize> {
        let source = self.source.as_ref();
        source
            .filter(|s| self.function.is_none() && s.contains_aggregate())
            .into_iter()
            .flat_map(|source| source.group_keys().iter().filter_map(|key| key.field))
    }

    /// The model field that supplies the output field of Django.
    fn output(&self) -> Option<usize> {
        let source = self.source.as_ref()?;
        (self.function != Some(Function::Count) && source.kind == Some(self.kind))
            .then_some(source.output)
            .flatten()
    }

    /// Describe an aggregate as an operand. `nested` tells if only the operand joins its columns.
    fn operand(&self, joins: Option<&Joins>, nested: bool) -> Arc<Expression> {
        let (mut sql, mut resolved) = (String::new(), String::new());
        self.render_sql(&mut sql, true);
        self.render_sql(&mut resolved, false);
        let mut needs = self.source.as_ref().map_or(0, |source| source.needs);
        let mut params = Vec::new();
        let (mut paths, mut filters) = (0, Vec::new());
        if let Some(source) = &self.source {
            params.extend_from_slice(source.params());
            if nested {
                paths = source.paths;
                filters.extend_from_slice(&source.filters);
            }
        }
        if let Some(Condition {
            filter, statement, ..
        }) = &self.filter
        {
            needs |= filter.needs();
            let binds = statement.binds.iter();
            params.extend(binds.map(|&(_, index)| Parameter::Filter(filter.clone(), index)));
            if nested {
                filters.push(filter.clone());
                if let Some(joins) = joins {
                    let fields = filter.lookups().iter();
                    paths = fields.fold(paths, |paths, &(field, _)| paths | joins.path(field));
                }
            }
        }
        Expression::aggregate(Aggregate {
            resolved: (resolved != sql).then_some(resolved),
            sql,
            params,
            kind: self.kind,
            output: self.output(),
            paths,
            filters,
            needs,
            nodes: self.source.as_ref().map_or(1, |source| source.nodes),
        })
    }

    /// Reuse the source field's lookup registry unless Django created an
    /// independent output field for the expression (e.g. Count or Avg).
    pub fn lookup_target(&self, schema: &Schema) -> Option<(Kind, Option<usize>)> {
        if let Some(nested) = self.nested {
            return nested.comparable.then_some((self.kind, None));
        }
        if self.function.is_none()
            && self
                .source
                .as_ref()
                .is_some_and(|source| matches!(source.top, Top::Year))
        {
            return None;
        }
        if self.is_window() {
            // Django puts a filter on a window in another subquery.
            return None;
        }
        let target = self.output();
        if let Some(index) = target {
            let field = &schema.fields[index];
            if field.name != field.attname || self.kind == Kind::Other {
                return None;
            }
        } else if !matches!(
            self.kind,
            Kind::Int4
                | Kind::Int8
                | Kind::Float
                | Kind::Text
                | Kind::LongText
                | Kind::Bool
                | Kind::Date
                | Kind::DateTime
                | Kind::NaiveDateTime
                | Kind::Time
                | Kind::Duration
        ) {
            return None;
        }
        Some((self.kind, target))
    }

    /// Describe this annotation as the one column of a subquery.
    pub fn nested_output(&self, schema: &Schema) -> Nested {
        Nested {
            kind: self.kind,
            comparable: self.lookup_target(schema).is_some(),
            // Django uses only the output field of the inner column.
            converter: self.cast(),
        }
    }

    /// Name the conversion of a value. A time zone comes with its name.
    fn converter<'py>(&self, py: Python<'py>) -> PyResult<Option<Bound<'py, PyAny>>> {
        let source = self.source.as_ref().filter(|_| self.function.is_none());
        let name = match source.map(|source| &source.top) {
            Some(Top::Aware(tzinfo)) => {
                return Ok(Some(("aware", tzinfo).into_pyobject(py)?.into_any()));
            }
            Some(Top::Convert(name)) => Some(*name),
            _ => self.cast(),
        };
        Ok(name.map(|name| PyString::intern(py, name).into_any()))
    }

    /// The conversion that follows from the output field.
    fn cast(&self) -> Option<&'static str> {
        if let Some(nested) = self.nested {
            return nested.converter;
        }
        if let Some(converter) = self.window {
            return converter;
        }
        let source = self.source.as_ref()?;
        match (self.function, source.kind?) {
            (Some(Function::Count), _) => None,
            (Some(Function::Average | Function::Spread(_)), kind) if kind.is_integer() => {
                Some("float")
            }
            (Some(Function::Sum), Kind::Int8 | Kind::Positive8) => Some("int"),
            (_, kind) => scalar_converter(source, kind),
        }
    }

    fn render_sql(&self, sql: &mut String, selected: bool) {
        if let Some(function) = self.function {
            sql.push_str(function.sql());
            sql.push('(');
            if self.distinct {
                sql.push_str("DISTINCT ");
            }
        }
        if let Some(source) = &self.source {
            sql.push_str(if selected {
                &source.sql
            } else {
                source.resolved_sql()
            });
        } else {
            sql.push('*');
        }
        if self.function.is_some() {
            sql.push(')');
        }
        if let Some(condition) = &self.filter {
            // Resolving a referenced aggregate again marks its WhereNode as a
            // resolved condition, even if it has only one child.
            let (open, close) = if condition.single && !selected {
                (" FILTER (WHERE (", "))")
            } else {
                (" FILTER (WHERE ", ")")
            };
            sql.push_str(open);
            sql.push_str(&condition.statement.sql);
            sql.push_str(close);
        }
    }

    pub fn render<'py>(
        &self,
        sql: &mut String,
        integers: &Bound<'py, PyTuple>,
        params: &mut Vec<Bound<'py, PyAny>>,
        selected: bool,
    ) -> PyResult<()> {
        self.render_sql(sql, selected);
        if let Some(source) = &self.source {
            source.bind(integers, params)?;
        }
        if let Some(Condition {
            filter, statement, ..
        }) = &self.filter
        {
            for &(_, value) in &statement.binds {
                params.push(filter.bind(value, integers)?);
            }
        }
        Ok(())
    }
}

/// Column layout used by both SQL generation and row decoding.
pub(super) struct Output<'a> {
    pub field: usize,
    pub name: &'a str,
    pub aliased: bool,
}

#[derive(Default, Clone)]
pub(super) struct Annotations {
    pub items: Vec<Arc<Annotation>>,
    selected: u64,
    // The minimum GROUP BY at the time an aggregate was added. A later
    // values() may hide one of these columns without removing a group key.
    pub groups: Option<Vec<usize>>,
    /// The group keys that Django resolved to the alias of an annotation.
    pub group_references: u64,
    pub comparison_paths: u64,
    pub comparison_required: u64,
    /// A later join of the same foreign key must also be an inner join.
    pub comparison_fields: Vec<usize>,
    /// Joins of earlier filters that the condition of an annotation makes OUTER.
    pub promoted: u64,
}

impl Annotations {
    pub fn get(&self, field: usize) -> Option<&Annotation> {
        self.items.get(field.checked_sub(ALIAS)?).map(Arc::as_ref)
    }

    pub fn find(&self, name: &str) -> Option<usize> {
        Some(ALIAS + self.items.iter().position(|a| a.alias == name)?)
    }

    /// The conditions in this annotation: its FILTER and those of each CASE.
    pub fn conditions(&self, index: usize) -> impl Iterator<Item = &Arc<Filter>> {
        let item = &self.items[index];
        let nested = item.source.iter().flat_map(|source| &source.filters);
        nested.chain(item.filter.iter().map(|condition| &condition.filter))
    }

    /// The number of nested queries below each subquery.
    pub fn levels(&self) -> impl Iterator<Item = usize> {
        let items = self.items.iter().filter_map(|item| item.level());
        let conditions = (0..self.items.len()).flat_map(|index| self.conditions(index));
        items.chain(conditions.flat_map(|filter| filter.subqueries().map(|inner| inner.level)))
    }

    pub fn visible(&self, field: usize) -> bool {
        self.selected & (1 << (field - ALIAS)) != 0
    }

    pub fn width(&self) -> usize {
        self.selected.count_ones() as usize
    }

    /// The selected annotations in the order of a model row.
    pub fn visible_columns(&self) -> Vec<(usize, &str)> {
        self.items
            .iter()
            .enumerate()
            .filter(|(i, _)| self.selected & (1 << i) != 0)
            .map(|(i, item)| (ALIAS + i, item.alias.as_str()))
            .collect()
    }

    /// Select a column under an alias that Django generates. It has no lookups.
    pub fn add_column(&mut self, schema: &Schema, field: usize, alias: &str) -> Option<()> {
        if self.items.len() >= 64 || self.find(alias).is_some() {
            return None;
        }
        let source = Expression::column(schema, field)?;
        self.selected |= 1 << self.items.len();
        self.items.push(Arc::new(Annotation {
            lookup: None,
            alias: alias.into(),
            function: None,
            kind: source.kind?,
            source: Some(source),
            distinct: false,
            snapshot: None,
            filter: None,
            nested: None,
            condition: false,
            window: None,
        }));
        Some(())
    }

    pub fn group_reference(&self, field: usize) -> bool {
        field >= ALIAS && self.group_references & (1 << (field - ALIAS)) != 0
    }

    pub fn mask(&mut self, schema: &Schema, fields: &[usize], was_model: bool) {
        if !fields.is_empty() {
            self.selected = 0;
            for &field in fields {
                if let Some(i) = field.checked_sub(ALIAS) {
                    self.selected |= 1 << i;
                }
            }
            self.group_references &= self.selected;
        }
        if was_model && self.groups.is_some() {
            self.model_groups(schema);
        }
    }

    /// Set the group keys that Query.set_group_by() found.
    pub fn group(&mut self, schema: &Schema, keys: &[String]) -> Option<()> {
        let fields = keys
            .iter()
            .map(|name| self.find(name).or_else(|| schema.find(name)))
            .collect::<Option<Vec<_>>>()?;
        let window = |&field: &usize| self.get(field).is_some_and(Annotation::is_window);
        if fields.iter().any(window) {
            return None;
        }
        self.group_references = fields
            .iter()
            .filter_map(|field| field.checked_sub(ALIAS))
            .fold(0, |mask, index| mask | 1 << index);
        self.groups = Some(fields);
        Some(())
    }

    fn model_groups(&mut self, schema: &Schema) {
        // Query.group_by=True isn't frozen until set_values() or exists().
        // Keep field order until compilation: HAVING can retain a non-PK
        // column even after exists() or values() removes it from SELECT.
        let mut groups: Vec<usize> = (0..schema.width()).collect();
        for (i, item) in self.items.iter().enumerate() {
            if self.selected & (1 << i) != 0 {
                item.add_groups(ALIAS + i, &mut groups);
            }
        }
        self.groups = Some(groups);
        self.group_references = 0;
    }

    pub fn output<'a>(&'a self, schema: &'a Schema, select: &'a Select) -> Vec<Output<'a>> {
        if let Some(p) = &select.projection
            && !p.fields.is_empty()
        {
            // The primary key that Django selects for a subquery has no name.
            return p
                .fields
                .iter()
                .enumerate()
                .map(|(i, &field)| Output {
                    field,
                    name: p.names.get(i).map_or("", |name| name),
                    aliased: i < p.names.len(),
                })
                .collect();
        }
        let loaded = select.loaded.as_deref();
        let base = (0..loaded.map_or_else(|| schema.width(), <[usize]>::len)).map(|index| {
            let field = loaded.map_or(index, |fields| fields[index]);
            Output {
                field,
                name: &schema.fields[field].attname,
                aliased: false,
            }
        });
        let selected = self.items.iter().enumerate().filter_map(|(index, a)| {
            (self.selected & (1 << index) != 0).then_some(Output {
                field: ALIAS + index,
                name: &a.alias,
                aliased: true,
            })
        });
        base.chain(selected).collect()
    }

    pub fn shape<'py>(
        &self,
        schema: &Schema,
        select: &Select,
        py: Python<'py>,
    ) -> PyResult<(Bound<'py, PyTuple>, Bound<'py, PyTuple>)> {
        let columns = self.output(schema, select);
        let names = PyTuple::new(py, columns.iter().map(|c| c.name))?;
        let mut casts = Vec::new();
        for (index, column) in columns.iter().enumerate() {
            if let Some(item) = self.get(column.field)
                && let Some(convert) = item.converter(py)?
            {
                casts.push((index, convert));
            }
        }
        Ok((names, PyTuple::new(py, casts)?))
    }

    pub fn add(
        &mut self,
        schema: &Schema,
        projection: &mut Option<Arc<Projection>>,
        q_cls: &Bound<'_, PyType>,
        inputs: &Bound<'_, PyTuple>,
        select: bool,
    ) -> PyResult<Option<Range<usize>>> {
        let start = self.items.len();
        if inputs.is_empty() || start + inputs.len() > 64 {
            return Ok(None);
        }
        let py = q_cls.py();
        for raw in inputs {
            let Ok(input) = raw.cast_exact::<PyTuple>() else {
                return Ok(None);
            };
            if input.len() != 5 {
                return Ok(None);
            }
            let condition = input.get_item(4)?;
            let filter = if condition.is_none() {
                None
            } else {
                if !condition.is_exact_instance(q_cls) {
                    return Ok(None);
                }
                let args = PyTuple::new(py, [condition])?;
                let Some(filter) = Filter::parse(schema, q_cls, &args, &PyDict::new(py), false)?
                else {
                    return Ok(None);
                };
                Some(filter)
            };
            let Some(item) = Annotation::parse(schema, self, q_cls, input, filter) else {
                return Ok(None);
            };
            if select {
                self.selected |= 1 << self.items.len();
                if let Some(p) = projection
                    && !p.fields.is_empty()
                {
                    let p = Arc::make_mut(p);
                    p.fields.push(ALIAS + self.items.len());
                    p.names.push(item.alias.clone());
                }
            }
            self.items.push(Arc::new(item));
        }
        if self.items[start..].iter().any(|a| a.has_aggregate()) {
            let mut groups = Vec::new();
            if let Some(p) = projection
                && !p.fields.is_empty()
            {
                // Django groups by the alias of an earlier window. PostgreSQL then raises an error.
                if self.items.iter().any(|a| a.is_window()) {
                    return Ok(None);
                }
                // Query.set_group_by() lists the columns before the annotations.
                groups.extend(p.fields.iter().copied().filter(|&field| field < ALIAS));
                let mut selected = p.fields.to_vec();
                selected.retain(|&field| field >= ALIAS);
                selected.sort_unstable();
                for field in selected {
                    self.items[field - ALIAS].add_groups(field, &mut groups);
                }
                self.group_references = groups
                    .iter()
                    .filter_map(|field| field.checked_sub(ALIAS))
                    .fold(0, |mask, index| mask | 1 << index);
                self.groups = Some(groups);
            } else {
                self.model_groups(schema);
            }
        } else if projection.is_none() && self.groups.is_some() {
            self.model_groups(schema);
        }
        // Lookup groups by its inputs, and a subquery groups by its outer
        // columns. Other scalar annotations group by the result.
        if self.groups.is_some()
            && self.items.iter().any(|item| {
                item.lookup.is_some()
                    || item.condition
                    || item.level().is_some()
                    || item.is_window() && item.has_expression_keys()
            })
        {
            return Ok(None);
        }
        Ok(Some(start..self.items.len()))
    }

    pub fn replay<'py>(
        &self,
        range: Range<usize>,
        q_cls: &Bound<'py, PyType>,
        source: Source,
    ) -> PyResult<Bound<'py, PyList>> {
        let py = q_cls.py();
        let bindings = PyList::empty(py);
        for item in &self.items[range] {
            let condition = match &item.filter {
                Some(Condition { filter, .. }) => {
                    Some(filter.replay(q_cls, source)?.0.get_item(0)?)
                }
                None => None,
            };
            bindings.append((
                &item.alias,
                item.function.map(Function::sql),
                item.snapshot.as_ref(),
                item.distinct,
                condition,
            ))?;
        }
        Ok(bindings)
    }

    /// Describe an annotation for an expression that names it.
    pub fn reference(&self, field: usize) -> Option<Arc<Expression>> {
        let item = self.get(field)?;
        if item.nested.is_some() || item.lookup.is_some() || item.condition || item.is_window() {
            return None;
        }
        if item.function.is_some() {
            return Some(item.operand(None, false));
        }
        item.source.clone()
    }

    /// Read an aggregate that is an operand of another expression.
    fn aggregate(
        &self,
        schema: &Schema,
        q_cls: &Bound<'_, PyType>,
        input: &Bound<'_, PyTuple>,
    ) -> Option<Arc<Expression>> {
        let (item, default) = self.aggregate_item(schema, q_cls, input)?;
        let operand = item.operand(schema.joins.as_deref(), true);
        if default.is_none() {
            return Some(operand);
        }
        Some(operand.with_default(read_default(item.function?, item.kind, &default)?))
    }

    fn aggregate_item<'py>(
        &self,
        schema: &Schema,
        q_cls: &Bound<'py, PyType>,
        input: &Bound<'py, PyTuple>,
    ) -> Option<(Annotation, Bound<'py, PyAny>)> {
        let ((_, function, tree, distinct, condition, default), options) = aggregate_node(input)?;
        let distinct = distinct.is_true();
        let function = Function::parse(string(&function)?, distinct)?;
        let filter = if condition.is_none() {
            None
        } else if condition.is_exact_instance(q_cls) {
            Some(Filter::parse_condition(schema, None, q_cls, &condition).ok()??)
        } else {
            return None;
        };
        let alias = String::new();
        let item = Annotation::aggregate(
            schema, self, q_cls, alias, function, distinct, tree, filter, &options,
        )?;
        Some((item, default))
    }

    /// Resolve a tree. `aggregates` tells if it can name or contain an aggregate.
    pub fn expression(
        &self,
        schema: &Schema,
        q_cls: Option<&Bound<'_, PyType>>,
        tree: &Bound<'_, PyTuple>,
        aggregates: bool,
    ) -> Option<Arc<Expression>> {
        let resolve = |name: &str| {
            if let Some(field) = schema.find(name) {
                return Expression::column(schema, field);
            }
            let field = self.find(name)?;
            if !aggregates && self.get(field)?.has_aggregate() {
                return None;
            }
            self.reference(field)
        };
        let aggregate = |input: &Bound<'_, PyTuple>| self.aggregate(schema, q_cls?, input);
        Expression::parse(
            tree,
            &Context {
                schema,
                q_cls,
                functions: q_cls.is_some(),
                resolve: &resolve,
                annotations: aggregates.then_some(self),
                aggregate: aggregates.then_some(&aggregate as &AggregateReader<'_, '_>),
            },
        )
    }

    /// Read a comparison that Django uses as an expression of its own.
    pub fn lookup(
        &self,
        schema: &Schema,
        q_cls: &Bound<'_, PyType>,
        tree: &Bound<'_, PyTuple>,
    ) -> Option<(&'static str, Arc<Expression>)> {
        let (name, operator) = comparison_operator(string(&tree.get_item(0).ok()?)?)?;
        if tree.len() != 3 {
            return None;
        }
        let operand = |i| {
            let item = tree.get_item(i).ok()?;
            self.expression(schema, Some(q_cls), item.cast_exact().ok()?, false)
        };
        let expr = Expression::comparison(operand(1)?.as_ref(), operator, operand(2)?.as_ref())?;
        Some((name, expr))
    }

    pub fn scalar_comparison(
        &self,
        schema: &Schema,
        kwargs: &Bound<'_, PyDict>,
        after: usize,
    ) -> Option<Comparison> {
        if !kwargs.is_exact_instance_of::<PyDict>() || kwargs.len() != 1 {
            return None;
        }
        let (raw, value) = kwargs.iter().next()?;
        self.comparison(schema, string(&raw)?, Input::Scalar(&value), after)
    }

    pub fn comparison(
        &self,
        schema: &Schema,
        key: &str,
        input: Input<'_, '_>,
        after: usize,
    ) -> Option<Comparison> {
        let resolve = |name: &str| self.find(name).or_else(|| schema.find(name));
        let (field, lookup) = if let Some(field) = resolve(key) {
            (field, "exact")
        } else {
            let (name, lookup) = split_lookup(key)?;
            (resolve(name)?, lookup)
        };
        let (lookup, operator) = comparison_operator(lookup)?;
        let (kind, target, mut having) = if let Some(item) = self.get(field) {
            let (kind, target) = item.lookup_target(schema)?;
            (kind, target, item.has_aggregate())
        } else {
            // Scalar predicates on ordinary fields go through Filter::parse.
            if !matches!(input, Input::Expression(_)) {
                return None;
            }
            let attr = schema.fields.get(field)?;
            if attr.name != attr.attname || attr.kind == Kind::Other {
                return None;
            }
            (attr.kind, Some(field), false)
        };
        let value = match input {
            Input::Scalar(value) => {
                if value.is_none() || matches!(kind, Kind::Bool | Kind::Text) {
                    return None;
                }
                let value_kind = if kind == Kind::Float && value.is_exact_instance_of::<PyInt>() {
                    Kind::Int8
                } else {
                    kind
                };
                Right::Scalar(Scalar::read(value_kind, value)?)
            }
            Input::Expression(tree) => {
                let expr = self.expression(schema, None, tree, true)?;
                if expr.literal_only()
                    || expr.kind.is_none()
                    || (field >= ALIAS && kind == Kind::Bool)
                {
                    return None;
                }
                having |= expr.contains_aggregate();
                Right::Expression(expr, tree.clone().unbind())
            }
        };
        Some(Comparison {
            key: key.into(),
            field,
            operator,
            lookup,
            target,
            kind,
            value,
            having,
            after,
        })
    }
}

pub(super) enum Input<'a, 'py> {
    Scalar(&'a Bound<'py, PyAny>),
    Expression(&'a Bound<'py, PyTuple>),
}

pub(super) enum Right {
    Scalar(Scalar),
    Expression(Arc<Expression>, Py<PyTuple>),
}

pub(super) struct Comparison {
    pub key: String,
    pub field: usize,
    pub operator: &'static str,
    pub lookup: &'static str,
    pub target: Option<usize>,
    pub kind: Kind,
    pub value: Right,
    /// Number of preceding regular filters, used to preserve bind order.
    pub after: usize,
    pub having: bool,
}

impl Select {
    pub fn annotate(
        &mut self,
        schema: &Schema,
        q_cls: &Bound<'_, PyType>,
        inputs: &Bound<'_, PyTuple>,
        select: bool,
    ) -> PyResult<Option<Range<usize>>> {
        let annotations = self.annotations.get_or_insert_with(Arc::default);
        Arc::make_mut(annotations).add(schema, &mut self.projection, q_cls, inputs, select)
    }
}
