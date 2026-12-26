//! Terminal aggregates. A group, a slice or distinct rows need the subquery
//! of Query.get_aggregation(). Its inner SELECT supplies the operands by name.

use super::annotations::{ALIAS, Annotations};
use super::expressions::{Context, Expression, FUNCTION};
use super::plan::{Connector, Function, Kind, Predicate, Schema, Select};
use super::predicate::Filter;
use super::sql::{AliasColumn, Clause, Statement, annotated_conjunction};
use super::value::{Scalar, decimal_type, string};
use pyo3::exceptions::PyValueError;
use pyo3::prelude::*;
use pyo3::types::{PyBool, PyDict, PyFloat, PyInt, PyTuple, PyType};
use std::cell::{Cell, RefCell};
use std::fmt::{self, Write};
use std::sync::Arc;

struct Condition {
    filter: Filter,
    statement: Statement,
    /// The values of the annotations that the condition repeats.
    params: Vec<(Arc<Expression>, usize)>,
}

struct Item {
    alias: String,
    function: Function,
    /// None for COUNT(*).
    source: Option<Arc<Expression>>,
    distinct: bool,
    condition: Option<Condition>,
    /// The value to bind, and the caller's object for an empty result.
    default: Option<(Scalar, Py<PyAny>)>,
    /// The kind of the result. Other leaves the value of the driver unchanged.
    output: Kind,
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
            return Some(Expression::aggregate(name, item.kind, None, None));
        }
        // The outer SELECT repeats the expression of the annotation. Django puts
        // the query of a subquery annotation in its own subquery.
        if item.function.is_some() || item.lookup.is_some() || item.is_subquery() {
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
        Some(column.unwrap_or_else(|| Expression::aggregate(sql, kind, None, None)))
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
            // The native XOR has a shorter form than Django's.
            Predicate::Group {
                connector: Connector::Xor,
                ..
            } => return None,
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
            params.extend((0..source.parameters()).map(|i| (source.clone(), i)));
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
        matches!(clause, Some(Clause::Terms(_))).then_some(Condition {
            filter,
            statement,
            params,
        })
    }

    fn item(
        &self,
        q_cls: &Bound<'_, PyType>,
        input: &Bound<'_, PyTuple>,
        previous: &[Item],
    ) -> PyResult<Option<Item>> {
        let Ok((alias, function, tree, distinct, condition, default)) = input.extract::<(
            Bound<'_, PyAny>,
            Bound<'_, PyAny>,
            Bound<'_, PyAny>,
            Bound<'_, PyBool>,
            Bound<'_, PyAny>,
            Bound<'_, PyAny>,
        )>() else {
            return Ok(None);
        };
        let (Some(alias), Some(function)) = (string(&alias), string(&function)) else {
            return Ok(None);
        };
        // An aggregate can refer to an earlier one. Leave such names to Django.
        let earlier = |name: &str| previous.iter().any(|item| item.alias == name);
        let mentions = |filter: &Filter| previous.iter().any(|item| filter.mentions(&item.alias));
        let distinct = distinct.is_true();
        let Some(function) = Function::parse(function, distinct) else {
            return Ok(None);
        };
        if alias.is_empty()
            || !alias.chars().all(|c| c == '_' || c.is_alphanumeric())
            || earlier(alias)
            || self.annotations.is_some_and(|a| a.find(alias).is_some())
        {
            return Ok(None);
        }
        let mut output = Kind::Int4;
        let source = if tree.is_none() {
            if function != Function::Count || distinct {
                return Ok(None);
            }
            None
        } else {
            let Some(source) = tree.cast_exact::<PyTuple>().ok().and_then(|tree| {
                let resolve = |name: &str| {
                    if earlier(name) {
                        return None;
                    }
                    self.resolve(name)
                };
                // The conditions of a CASE name the columns of the table.
                let functions = !self.nested && self.schema.joins.is_none();
                let context = Context {
                    schema: self.schema,
                    q_cls: functions.then_some(q_cls),
                    functions,
                    resolve: &resolve,
                };
                Expression::parse(tree, &context)
            }) else {
                return Ok(None);
            };
            let Some(kind) = source.kind.filter(|kind| kind.supports(function)) else {
                return Ok(None);
            };
            if source.filters.iter().any(|filter| mentions(filter)) {
                return Ok(None);
            }
            output = match function {
                Function::Count => Kind::Int4,
                Function::Average if kind.is_integer() => Kind::Float,
                _ => kind,
            };
            Some(source)
        };
        let condition = if condition.is_none() {
            None
        } else {
            if !condition.is_exact_instance(q_cls) {
                return Ok(None);
            }
            let Some(filter) =
                Filter::parse_condition(self.schema, self.annotations, q_cls, &condition)?
            else {
                return Ok(None);
            };
            if mentions(&filter) {
                return Ok(None);
            }
            let Some(condition) = self.condition(filter) else {
                return Ok(None);
            };
            Some(condition)
        };
        let default = if default.is_none() {
            None
        } else {
            if function == Function::Count {
                return Ok(None);
            }
            let read = match output {
                Kind::Float if default.is_exact_instance_of::<PyInt>() => Kind::Int8,
                Kind::Float | Kind::Decimal => output,
                text if text.is_text() => output,
                integer if integer.is_integer() => output,
                _ => return Ok(None),
            };
            let Some(value) = Scalar::read(read, &default) else {
                return Ok(None);
            };
            Some((value, default.unbind()))
        };
        Ok(Some(Item {
            alias: alias.to_owned(),
            function,
            source,
            distinct,
            condition,
            default,
            output,
        }))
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
            let Some(item) = operands.item(q_cls, &input, &items)? else {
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
        self.items.iter().flat_map(|item| {
            let sources = item.source.iter().flat_map(|source| &source.filters);
            let condition = item.condition.iter().map(|condition| &condition.filter);
            sources.map(|filter| &**filter).chain(condition)
        })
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
            if item.default.is_some() {
                sql.push_str("COALESCE(");
            }
            sql.push_str(item.function.sql());
            sql.push_str(if item.distinct { "(DISTINCT " } else { "(" });
            if let Some(source) = &item.source {
                sql.push_str(&source.sql);
                source.bind(integers, params)?;
            } else {
                sql.push('*');
            }
            sql.push(')');
            if let Some(condition) = &item.condition {
                write!(sql, " FILTER (WHERE {})", condition.statement.sql).unwrap();
                for &(filter, value) in &condition.statement.binds {
                    params.push(if filter == ALIAS {
                        let (source, index) = &condition.params[value];
                        source.parameter(*index, integers)?
                    } else {
                        condition.filter.bind(value, integers)?
                    });
                }
            }
            if let Some((value, _)) = &item.default {
                sql.push_str(", %s)");
                params.push(value.bind(item.output, integers)?);
            }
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
        let sources = self.items.iter().filter_map(|item| item.source.as_ref());
        sources.fold(0, |needs, source| needs | source.needs)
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
                let value = match &item.default {
                    Some((_, default)) => default.bind(py).clone(),
                    None if item.function == Function::Count => PyInt::new(py, 0).into_any(),
                    None => py.None().into_bound(py),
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
