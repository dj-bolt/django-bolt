//! Terminal aggregates. A group, a slice or distinct rows need the subquery
//! of Query.get_aggregation(). Its inner SELECT supplies the operands by name.

use super::annotations::{ALIAS, AggregateInput, Annotations, aggregate_node, read_default};
use super::expressions::{Aggregate, Context, Expression, FUNCTION, ListOptions, Parameter};
use super::plan::{Function, Kind, Predicate, Schema, Select};
use super::predicate::Filter;
use super::sql::{AliasColumn, Clause, Statement, annotated_conjunction};
use super::value::{decimal_type, string};
use pyo3::exceptions::PyValueError;
use pyo3::prelude::*;
use pyo3::types::{PyDict, PyFloat, PyInt, PyNone, PyTuple, PyType};
use std::cell::{Cell, RefCell};
use std::fmt::{self, Write as _};
use std::sync::Arc;

/// The FILTER of an aggregate.
struct Condition {
    filter: Arc<Filter>,
    sql: String,
    params: Vec<Parameter>,
}

/// The value that Django returns if it sends no statement.
enum Empty {
    Null,
    Zero,
    Default(Py<PyAny>),
    /// Django sends a statement that matches no rows.
    Unknown,
}

struct Item {
    alias: String,
    expression: Arc<Expression>,
    /// The kind of the result. Other leaves the value of the driver unchanged.
    output: Kind,
    empty: Empty,
}

#[pyclass(frozen, name = "_OrmSummary", module = "django_bolt._core")]
pub(super) struct Summary {
    items: Vec<Item>,
    /// The aggregates read a subquery instead of the table.
    #[pyo3(get)]
    pub(super) nested: bool,
    /// The columns __col1, __col2 and so on that the subquery adds.
    pub(super) columns: Vec<(String, usize)>,
    /// The annotations that the aggregates refer to.
    references: u64,
    pub(super) paths: u64,
}

impl PartialEq for Summary {
    fn eq(&self, other: &Self) -> bool {
        std::ptr::eq(self, other)
    }
}

impl Eq for Summary {}

impl fmt::Debug for Summary {
    fn fmt(&self, f: &mut fmt::Formatter<'_>) -> fmt::Result {
        f.debug_struct("Summary")
            .field("nested", &self.nested)
            .field("columns", &self.columns)
            .finish_non_exhaustive()
    }
}

/// Resolve the operands of the aggregates in the order that Django visits them.
struct Operands<'a> {
    schema: &'a Schema,
    annotations: Option<&'a Annotations>,
    nested: bool,
    columns: RefCell<Vec<(String, usize)>>,
    references: Cell<u64>,
    paths: Cell<u64>,
}

impl Operands<'_> {
    fn column(&self, field: usize) -> String {
        if let Some(joins) = &self.schema.joins {
            self.paths.set(self.paths.get() | joins.path(field));
        }
        if !self.nested {
            return self.schema.columns[field].clone();
        }
        // group_id and group__id are two names for the same column.
        let sql = &self.schema.columns[field];
        let field = self
            .schema
            .columns
            .iter()
            .position(|column| column == sql)
            .unwrap_or(field);
        let mut columns = self.columns.borrow_mut();
        let index = columns
            .iter()
            .position(|&(_, previous)| previous == field)
            .unwrap_or_else(|| {
                let index = columns.len();
                columns.push((format!("__col{}", index + 1), field));
                index
            });
        format!(r#""{}""#, columns[index].0)
    }

    /// Django refuses an annotation that the SELECT list does not show.
    fn annotation(&self, field: usize) -> Option<Arc<Expression>> {
        let annotations = self.annotations?;
        let item = annotations
            .get(field)
            .filter(|_| annotations.visible(field))?;
        self.references
            .set(self.references.get() | 1 << (field - ALIAS));
        if self.nested {
            let name = format!(r#""{}""#, item.alias);
            return Some(Expression::outer(name, item.kind));
        }
        // The outer SELECT repeats the expression of the annotation. Django puts
        // the query of a subquery annotation in its own subquery.
        if item.has_aggregate()
            || item.lookup.is_some()
            || item.level().is_some()
            || item.is_window()
        {
            return None;
        }
        item.source.clone()
    }

    fn resolve(&self, name: &str) -> Option<Arc<Expression>> {
        if let Some(field) = self.annotations.and_then(|a| a.find(name)) {
            return self.annotation(field);
        }
        let field = self.schema.find(name)?;
        let sql = self.column(field);
        let column = Expression::column(self.schema, field).filter(|_| !self.nested);
        let kind = self.schema.fields[field].kind;
        Some(column.unwrap_or_else(|| Expression::outer(sql, kind)))
    }

    /// Select the columns of a condition. Return the annotations that it names.
    fn references(&self, predicate: &Predicate, aliases: &mut Vec<usize>) -> Option<()> {
        match predicate {
            Predicate::Test { field, .. } if *field >= ALIAS => {
                if !aliases.contains(field) {
                    aliases.push(*field);
                }
            }
            Predicate::Test { field, .. } => {
                // Django adds a second column for the operand of a relation lookup.
                let attr = &self.schema.fields[*field];
                if self.nested && attr.name != attr.attname {
                    return None;
                }
                self.column(*field);
            }
            Predicate::Group { children, .. } => {
                for child in children {
                    self.references(child, aliases)?;
                }
            }
            Predicate::Comparison(_) | Predicate::Exists(_) | Predicate::Subquery(_) => {
                return None;
            }
        }
        Some(())
    }

    fn condition(&self, filter: Filter) -> Option<Condition> {
        let mut fields = Vec::new();
        self.references(&filter.predicate, &mut fields)?;
        let mut params = Vec::new();
        let mut aliases = Vec::with_capacity(fields.len());
        for field in fields {
            let source = self.annotation(field)?;
            let start = params.len();
            params.extend_from_slice(source.params());
            aliases.push(AliasColumn {
                field,
                sql: source.resolved_sql().to_owned(),
                params: start..params.len(),
            });
        }
        let mut statement = Statement::default();
        let predicates = std::iter::once(&filter.predicate);
        let columns = self.columns.borrow();
        let clause = if columns.is_empty() {
            annotated_conjunction(self.schema, predicates, &mut statement, false, &aliases)
        } else {
            let mut schema = self.schema.clone();
            for column in &mut schema.columns {
                let source =
                    |&&(_, field): &&(String, usize)| self.schema.columns[field] == *column;
                if let Some((name, _)) = columns.iter().find(source) {
                    *column = format!(r#""{name}""#);
                }
            }
            annotated_conjunction(&schema, predicates, &mut statement, false, &aliases)
        };
        if !matches!(clause, Some(Clause::Terms(_))) {
            return None;
        }
        let filter = Arc::new(filter);
        let binds = statement.binds.iter().map(|&(source, index)| {
            if source == ALIAS {
                params[index].clone()
            } else {
                Parameter::Filter(filter.clone(), index)
            }
        });
        Some(Condition {
            params: binds.collect(),
            sql: statement.sql,
            filter,
        })
    }

    /// Read one aggregate with its default. Also return its value for no rows.
    fn aggregate<'py>(
        &self,
        q_cls: &Bound<'py, PyType>,
        input: &AggregateInput<'py>,
        options: &Bound<'py, PyAny>,
        previous: &[Item],
    ) -> Option<(Arc<Expression>, Empty)> {
        let (_, function, tree, distinct, condition, default) = input;
        // Django rejects an aggregate of an earlier one.
        let earlier = |name: &str| previous.iter().any(|item| item.alias == name);
        let mentions = |filter: &Filter| previous.iter().any(|item| filter.mentions(&item.alias));
        let distinct = distinct.is_true();
        let function = Function::parse(string(function)?, distinct)?;
        // The conditions of a CASE name the columns of the table.
        let conditions = !self.nested && self.schema.joins.is_none();
        let context = Context {
            schema: self.schema,
            q_cls: conditions.then_some(q_cls),
            functions: true,
            resolve: &|name| {
                if earlier(name) {
                    return None;
                }
                self.resolve(name)
            },
            annotations: None,
            aggregate: None,
        };
        let mut source = if tree.is_none() {
            if function != Function::Count || distinct {
                return None;
            }
            None
        } else {
            Some(Expression::parse(tree.cast_exact().ok()?, &context)?)
        };
        let kind = match &source {
            Some(source) => function.output(source.kind?)?,
            None => Kind::Int4,
        };
        let condition = if condition.is_none() {
            None
        } else {
            if !condition.is_exact_instance(q_cls) {
                return None;
            }
            let filter = Filter::parse_condition(self.schema, self.annotations, q_cls, condition);
            let filter = filter.ok()??;
            if mentions(&filter) {
                return None;
            }
            Some(self.condition(filter)?)
        };
        // Django selects the columns of ORDER BY after the columns of the filter.
        let read = |tree: &Bound<'py, PyTuple>| Expression::parse(tree, &context);
        if let Some(options) = ListOptions::parse(options, function, read)? {
            source = Some(source?.with_options(&options, self.schema)?);
        }
        if let Some(source) = &source
            && source.filters.iter().any(|filter| mentions(filter))
        {
            return None;
        }
        let mut sql = String::from(function.sql());
        sql.push_str(if distinct { "(DISTINCT " } else { "(" });
        sql.push_str(source.as_ref().map_or("*", |source| &source.sql));
        sql.push(')');
        let mut needs = source.as_ref().map_or(0, |source| source.needs);
        let (mut params, mut filters) = (Vec::new(), Vec::new());
        if let Some(source) = &source {
            params.extend_from_slice(source.params());
            filters.extend_from_slice(&source.filters);
        }
        if let Some(condition) = condition {
            write!(sql, " FILTER (WHERE {})", condition.sql).unwrap();
            params.extend(condition.params);
            needs |= condition.filter.needs();
            filters.push(condition.filter);
        }
        let expression = Expression::aggregate(Aggregate {
            sql,
            resolved: None,
            params,
            kind,
            output: None,
            paths: 0,
            filters,
            needs,
            nodes: source.as_ref().map_or(1, |source| source.nodes),
        });
        if default.is_none() {
            let empty = match function {
                Function::Count => Empty::Zero,
                _ => Empty::Null,
            };
            return Some((expression, empty));
        }
        let value = read_default(function, kind, default)?;
        let empty = Empty::Default(default.clone().unbind());
        Some((expression.with_default(value), empty))
    }

    fn item<'py>(
        &self,
        q_cls: &Bound<'py, PyType>,
        input: &Bound<'py, PyTuple>,
        previous: &[Item],
    ) -> Option<Item> {
        let input = input.extract::<AggregateInput<'_>>().ok()?;
        let alias = string(&input.0)?;
        if alias.is_empty()
            || !alias.chars().all(|c| c == '_' || c.is_alphanumeric())
            || previous.iter().any(|item| item.alias == alias)
            || self.annotations.is_some_and(|a| a.find(alias).is_some())
        {
            return None;
        }
        let tree = input.2.cast_exact::<PyTuple>().ok();
        let single = tree.filter(|tree| {
            let tag = tree.get_item(0);
            tag.is_ok_and(|tag| string(&tag) == Some("AGG"))
        });
        let (expression, empty) = if let Some(tree) = single {
            let (input, options) = aggregate_node(tree)?;
            self.aggregate(q_cls, &input, &options, previous)?
        } else if input.1.is_none() {
            let context = Context {
                schema: self.schema,
                q_cls: None,
                functions: true,
                // Django replaces the alias of an earlier aggregate with its expression.
                resolve: &|name| {
                    let earlier = previous.iter().find(|item| item.alias == name)?;
                    Some(earlier.expression.clone())
                },
                annotations: None,
                aggregate: Some(&|input| {
                    let (input, options) = aggregate_node(input)?;
                    Some(self.aggregate(q_cls, &input, &options, previous)?.0)
                }),
            };
            let expression = Expression::parse(input.2.cast_exact().ok()?, &context)?;
            if !expression.contains_aggregate() {
                return None;
            }
            (expression, Empty::Unknown)
        } else {
            let options = PyNone::get(q_cls.py()).to_owned().into_any();
            self.aggregate(q_cls, &input, &options, previous)?
        };
        Some(Item {
            alias: alias.to_owned(),
            output: expression.kind?,
            expression,
            empty,
        })
    }
}

impl Summary {
    pub(super) fn parse(
        schema: &Schema,
        select: &Select,
        q_cls: &Bound<'_, PyType>,
        inputs: &Bound<'_, PyTuple>,
    ) -> PyResult<Option<Self>> {
        // Django raises NotImplementedError for DISTINCT ON.
        if select.distinct_on() {
            return Ok(None);
        }
        let annotations = select.annotations.as_deref();
        let nested = select.is_sliced()
            || select.distinct.is_some()
            || annotations.is_some_and(|a| a.groups.is_some());
        let operands = Operands {
            schema,
            annotations,
            nested,
            columns: RefCell::default(),
            references: Cell::new(0),
            paths: Cell::new(0),
        };
        let mut items = Vec::with_capacity(inputs.len());
        for input in inputs {
            let Ok(input) = input.cast_into_exact::<PyTuple>() else {
                return Ok(None);
            };
            let Some(item) = operands.item(q_cls, &input, &items) else {
                return Ok(None);
            };
            // Django then loses the column of the same name from the subquery.
            let projection = select.projection.as_ref().filter(|_| nested);
            if projection.is_some_and(|p| p.names.contains(&item.alias)) {
                return Ok(None);
            }
            items.push(item);
        }
        Ok((!items.is_empty()).then(|| Self {
            items,
            nested,
            columns: operands.columns.into_inner(),
            references: operands.references.get(),
            paths: operands.paths.get(),
        }))
    }

    fn filters(&self) -> impl Iterator<Item = &Filter> {
        let filters = self.items.iter().flat_map(|item| &item.expression.filters);
        filters.map(|filter| &**filter)
    }

    pub(super) fn refers_to(&self, field: usize) -> bool {
        field >= ALIAS && self.references & (1 << (field - ALIAS)) != 0
    }

    /// Render the SELECT list. Only a direct aggregate has an alias.
    pub(super) fn render<'py>(
        &self,
        sql: &mut String,
        params: &mut Vec<Bound<'py, PyAny>>,
        integers: &Bound<'py, PyTuple>,
    ) -> PyResult<()> {
        for (i, item) in self.items.iter().enumerate() {
            if i != 0 {
                sql.push_str(", ");
            }
            sql.push_str(&item.expression.sql);
            item.expression.bind(integers, params)?;
            if !self.nested {
                write!(sql, r#" AS "{}""#, item.alias).unwrap();
            }
        }
        Ok(())
    }
}

#[pymethods]
impl Summary {
    /// The lookups of the filters, for a check against the live registry.
    #[getter]
    fn lookups<'py>(&self, py: Python<'py>) -> PyResult<Bound<'py, PyTuple>> {
        let lookups: Vec<_> = self.filters().flat_map(Filter::lookups).collect();
        PyTuple::new(py, lookups)
    }

    #[getter]
    fn has_functions(&self) -> bool {
        self.needs() & FUNCTION != 0
    }

    #[getter]
    fn needs(&self) -> u8 {
        let items = self.items.iter();
        items.fold(0, |needs, item| needs | item.expression.needs)
    }

    #[getter]
    fn has_filters(&self) -> bool {
        self.filters().next().is_some()
    }

    /// Tell if the result for no rows needs no statement.
    #[getter]
    fn known_empty(&self) -> bool {
        let mut items = self.items.iter();
        !items.any(|item| matches!(item.empty, Empty::Unknown))
    }

    #[getter]
    fn expression_lookups<'py>(&self, py: Python<'py>) -> PyResult<Bound<'py, PyTuple>> {
        let lookups: Vec<_> = self
            .filters()
            .flat_map(Filter::expression_lookups)
            .map(|&(kind, lookup)| (kind.lookup_name(), lookup))
            .collect();
        PyTuple::new(py, lookups)
    }

    /// Convert the values as the output fields of Django do. PostgreSQL returns
    /// numeric for AVG(integer) and SUM(bigint).
    fn result<'py>(
        &self,
        py: Python<'py>,
        row: Option<&Bound<'py, PyTuple>>,
    ) -> PyResult<Bound<'py, PyDict>> {
        if row.is_some_and(|r| r.len() != self.items.len()) {
            return Err(PyValueError::new_err(
                "Unexpected number of aggregate columns",
            ));
        }
        let result = PyDict::new(py);
        for (i, item) in self.items.iter().enumerate() {
            let Some(row) = row else {
                // Django skips a query that cannot match a row. It converts no value.
                let value = match &item.empty {
                    Empty::Default(default) => default.bind(py).clone(),
                    Empty::Zero => PyInt::new(py, 0).into_any(),
                    Empty::Null => py.None().into_bound(py),
                    Empty::Unknown => {
                        return Err(PyValueError::new_err("The result needs a statement"));
                    }
                };
                result.set_item(&item.alias, value)?;
                continue;
            };
            let value = row.get_borrowed_item(i)?;
            let cast = match item.output {
                _ if value.is_none() => None,
                Kind::Float => Some(py.get_type::<PyFloat>()),
                Kind::Decimal => Some(decimal_type(py)?.clone()),
                Kind::Auto | Kind::SmallAuto | Kind::BigAuto => None,
                kind if kind.is_integer() => Some(py.get_type::<PyInt>()),
                _ => None,
            };
            match cast {
                Some(cast) if !value.is_exact_instance(&cast) => {
                    result.set_item(&item.alias, cast.call1((value,))?)?;
                }
                _ => result.set_item(&item.alias, value)?,
            }
        }
        Ok(result)
    }
}

#[cfg(test)]
mod tests {
    use super::super::annotated_sql::compile;
    use super::super::plan::{Field, Terminal};
    use super::*;

    fn schema() -> Schema {
        let field = |name: &str, column: &str, kind| Field {
            name: name.into(),
            attname: name.into(),
            column: column.into(),
            kind,
            nullable: true,
        };
        Schema::new(
            "item".into(),
            vec![
                field("id", "code", Kind::Auto),
                field("title", "name", Kind::Text),
            ],
            0,
            vec!["-title".into()],
            (6, 1),
        )
        .unwrap()
    }

    #[test]
    fn summary_replaces_local_projection_but_respects_slicing() -> PyResult<()> {
        Python::initialize();
        Python::attach(|py| {
            let schema = schema();
            let adapters = py
                .eval(c"(int,int,int)", None, None)?
                .cast_into::<PyTuple>()?;
            let inputs = py
                .eval(
                    c"(('last', 'MAX', ('F', 'title'), False, None, None),)",
                    None,
                    None,
                )?
                .cast_into::<PyTuple>()?;
            let sql = |select: &Select| -> PyResult<Option<String>> {
                let q_cls = py.get_type::<PyAny>();
                let Some(summary) = Summary::parse(&schema, select, &q_cls, &inputs)? else {
                    return Ok(None);
                };
                let annotations = Annotations::default();
                let terminal = Terminal::Summary(&summary);
                let result = compile(&schema, select, &annotations, &[], &[], terminal, &adapters)?;
                Ok(result.map(|(sql, _)| sql))
            };
            let mut select = Select::default();
            select.project(&schema, vec!["id".into()]).unwrap();
            assert_eq!(
                sql(&select)?.unwrap(),
                r#"SELECT MAX("item"."name") AS "last" FROM "item""#
            );
            let mut on = select.clone();
            on.distinct(&schema, vec!["title".into()]).unwrap();
            assert!(sql(&on)?.is_none());
            select.slice(0, Some(1)).unwrap();
            assert_eq!(
                sql(&select)?.unwrap(),
                r#"SELECT MAX("__col1") FROM (SELECT "item"."code" AS "id", "item"."name" AS "__col1" FROM "item" ORDER BY "item"."name" DESC LIMIT 1) subquery"#
            );
            Ok(())
        })
    }
}
