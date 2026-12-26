//! Render CASE and the standard database functions from trusted names.
//! Infer the output type with Django's rule for mixed sources.

use super::super::annotations::ALIAS;
use super::super::operand::Rhs;
use super::super::plan::{Connector, Function, Kind, Predicate, Schema};
use super::super::predicate::Filter;
use super::super::sql::{AliasColumn, Clause, condition};
use super::super::value::string;
use super::{Context, Expression, Parameter, groups};
use pyo3::prelude::*;
use pyo3::types::PyTuple;
use std::fmt::Write;
use std::sync::Arc;

/// Django requires the first source field to be an instance of each other class.
fn instance_of(kind: Kind, class: Kind) -> bool {
    use Kind::*;
    kind == class
        || match class {
            Text => matches!(kind, Slug | Email | Url),
            Int4 => kind.is_integer(),
            Int8 => matches!(kind, BigAuto | Positive8),
            Int2 => matches!(kind, SmallAuto | Positive2),
            Auto => matches!(kind, BigAuto | SmallAuto),
            Date => matches!(kind, DateTime | NaiveDateTime),
            _ => false,
        }
}

/// PostgreSQL needs a cast of CASE to some types. Django cannot tell one
/// class from another for a file. Leave both to Django.
fn supported(kind: Kind) -> bool {
    !matches!(kind, Kind::Other | Kind::File | Kind::Time | Kind::Uuid)
}

/// Sources without a field do not take part. The output field is the
/// first field that remains.
fn output(sources: &[&Arc<Expression>]) -> Option<(Kind, Option<usize>)> {
    let mut fields = sources
        .iter()
        .filter_map(|s| Some((s.kind?, s.output)))
        .peekable();
    let &(kind, output) = fields.peek()?;
    fields
        .all(|(other, _)| instance_of(kind, other))
        .then_some((kind, output))
}

/// Django renders XOR as an expression that contains another CASE.
fn contains_xor(predicate: &Predicate) -> bool {
    match predicate {
        Predicate::Group {
            connector,
            children,
            ..
        } => *connector == Connector::Xor || children.iter().any(contains_xor),
        _ => false,
    }
}

/// Name the PostgreSQL type of a Cast. Django adds the precision of a decimal.
fn cast_type(kind: Kind) -> Option<&'static str> {
    Some(match kind {
        Kind::Int2 | Kind::Positive2 => "smallint",
        Kind::Int4 | Kind::Positive4 => "integer",
        Kind::Int8 | Kind::Positive8 => "bigint",
        Kind::Float => "double precision",
        Kind::Bool => "boolean",
        Kind::Text => "varchar",
        Kind::LongText => "text",
        _ => return None,
    })
}

fn output_kind(item: &Bound<'_, PyAny>) -> Option<Option<Kind>> {
    if item.is_none() {
        return Some(None);
    }
    Kind::parse(string(item)?).map(Some)
}

/// Collect the parts that a parent takes from its sources.
pub(super) struct Parts {
    sql: String,
    resolved: Option<String>,
    params: Vec<Parameter>,
    filters: Vec<Arc<Filter>>,
    paths: u64,
    nodes: usize,
    pub groups: Option<Box<[Arc<Expression>]>>,
    level: Option<usize>,
}

impl Parts {
    pub fn new(sql: &str) -> Self {
        Self {
            sql: sql.to_owned(),
            resolved: None,
            params: Vec::new(),
            filters: Vec::new(),
            paths: 0,
            nodes: 1,
            groups: None,
            level: None,
        }
    }

    pub fn text(&mut self, sql: &str) {
        self.sql.push_str(sql);
        if let Some(resolved) = &mut self.resolved {
            resolved.push_str(sql);
        }
    }

    fn resolved(&mut self) -> &mut String {
        self.resolved.get_or_insert_with(|| self.sql.clone())
    }

    pub fn source(&mut self, item: &Expression) {
        if let Some(sql) = &item.resolved {
            self.resolved().push_str(sql);
        } else if let Some(resolved) = &mut self.resolved {
            resolved.push_str(&item.sql);
        }
        self.sql.push_str(&item.sql);
        self.params.extend_from_slice(&item.params);
    }

    /// Django resolves the names of each source, even if it does not render it.
    pub fn track(&mut self, item: &Expression) -> Option<()> {
        self.filters.extend_from_slice(&item.filters);
        self.paths |= item.paths;
        self.level = self.level.max(item.level);
        self.nodes += item.nodes;
        (self.nodes <= 256).then_some(())
    }

    /// Write an operand and the text before it.
    pub fn operand(&mut self, before: &str, item: &Expression) -> Option<()> {
        self.text(before);
        self.source(item);
        self.track(item)
    }

    pub fn order(&mut self, keys: &[Key]) -> Option<()> {
        for (i, (key, descending)) in keys.iter().enumerate() {
            self.operand(if i == 0 { "ORDER BY " } else { ", " }, key)?;
            if let Some(descending) = descending {
                self.text(if *descending { " DESC" } else { " ASC" });
            }
        }
        Some(())
    }

    pub fn finish(self, kind: Kind, output: Option<usize>) -> Option<Arc<Expression>> {
        supported(kind).then(|| {
            Arc::new(Expression {
                sql: self.sql,
                resolved: self.resolved,
                params: self.params,
                groups: self.groups,
                kind: Some(kind),
                field: None,
                output,
                paths: self.paths,
                nodes: self.nodes,
                filters: self.filters,
                function: true,
                level: self.level,
            })
        })
    }
}

/// A key of ORDER BY. A key without a direction has no keyword.
pub(super) type Key = (Arc<Expression>, Option<bool>);

/// The options of STRING_AGG and ARRAY_AGG.
pub(in crate::orm) struct ListOptions {
    delimiter: Option<Arc<Expression>>,
    keys: Vec<Key>,
}

impl ListOptions {
    /// Read the options that _orm_lists.describe() returned.
    pub fn parse<'py>(
        options: &Bound<'py, PyAny>,
        function: Function,
        read: impl Fn(&Bound<'py, PyTuple>) -> Option<Arc<Expression>>,
    ) -> Option<Option<Self>> {
        if options.is_none() {
            return (!function.is_list()).then_some(None);
        }
        let (delimiter, items) = options
            .extract::<(Option<Bound<'_, PyTuple>>, Bound<'_, PyTuple>)>()
            .ok()?;
        if !function.is_list() || delimiter.is_some() != (function == Function::StringList) {
            return None;
        }
        let delimiter = match &delimiter {
            Some(tree) => Some(read(tree)?),
            None => None,
        };
        let mut keys = Vec::with_capacity(items.len());
        for item in items {
            let (tree, descending) = item.extract::<(Bound<'_, PyTuple>, Option<bool>)>().ok()?;
            keys.push((read(&tree)?, descending));
        }
        Some(Some(Self { delimiter, keys }))
    }
}

impl Expression {
    /// Write the delimiter and the ORDER BY after the operand of a list.
    pub fn with_options(&self, options: &ListOptions, schema: &Schema) -> Option<Arc<Self>> {
        let mut parts = Parts::new("");
        parts.source(self);
        parts.track(self)?;
        if let Some(delimiter) = &options.delimiter {
            parts.text(", ");
            parts.source(delimiter);
        }
        if !options.keys.is_empty() {
            parts.text(" ");
            parts.order(&options.keys)?;
        }
        if options.keys.is_empty() && schema.features.pad_lists {
            parts.text(" ");
        }
        // The caller reads no type from the arguments.
        parts.finish(Kind::Text, None)
    }
}

/// Check the number of arguments and the types that one function accepts.
/// An explicit output field replaces the inferred field.
fn result(
    name: &str,
    args: &[Arc<Expression>],
    explicit: Option<Kind>,
) -> Option<(Kind, Option<usize>)> {
    let first = args.first()?;
    let number = |kind: Kind| kind.is_integer() || matches!(kind, Kind::Float | Kind::Decimal);
    let inferred = match (name, args) {
        ("LOWER" | "UPPER" | "TRIM" | "LTRIM" | "RTRIM", [_]) => {
            let kind = first.kind.filter(|kind| kind.is_text())?;
            Some((kind, first.output))
        }
        ("LENGTH", [_]) => first
            .kind
            .filter(|kind| kind.is_text())
            .map(|_| (Kind::Int4, None)),
        ("ABS" | "CEILING" | "FLOOR", [_]) => {
            Some((first.kind.filter(|&kind| number(kind))?, first.output))
        }
        // PostgreSQL has no ROUND(double precision, integer). Django adds a cast.
        ("ROUND", [_, precision])
            if precision.literal_only() && precision.kind == Some(Kind::Int4) =>
        {
            let kind = first
                .kind
                .filter(|&kind| number(kind) && kind != Kind::Float)?;
            Some((kind, first.output))
        }
        ("CAST", [_]) => Some((explicit?, None)),
        // Django rejects mixed sources only if it must infer the field.
        ("NULLIF", [_, _]) | ("COALESCE" | "GREATEST" | "LEAST", [_, _, ..]) => match explicit {
            Some(kind) => Some((kind, None)),
            None => output(&args.iter().collect::<Vec<_>>()),
        },
        _ => None,
    }?;
    Some(explicit.map_or(inferred, |kind| (kind, None)))
}

impl Expression {
    pub(super) fn call<'py>(
        name: &str,
        item: &Bound<'py, PyTuple>,
        context: &Context<'_, 'py>,
        depth: usize,
    ) -> Option<Arc<Self>> {
        let args = item
            .get_item(1)
            .ok()?
            .cast_exact::<PyTuple>()
            .ok()?
            .iter()
            .map(|arg| Self::node(arg.cast_exact::<PyTuple>().ok()?, context, depth + 1))
            .collect::<Option<Vec<_>>>()?;
        let explicit = output_kind(&item.get_item(2).ok()?)?;
        let (kind, output) = result(name, &args, explicit)?;
        let cast = if name == "CAST" {
            Some(cast_type(kind)?)
        } else {
            None
        };
        let mut parts = Parts::new(if cast.is_some() { "" } else { name });
        parts.groups = groups(args.iter());
        parts.text("(");
        for (i, arg) in args.iter().enumerate() {
            if i != 0 {
                parts.text(", ");
            }
            parts.source(arg);
            parts.track(arg)?;
        }
        parts.text(")");
        if let Some(name) = cast {
            parts.text("::");
            parts.text(name);
        }
        parts.finish(kind, output)
    }

    pub(super) fn case<'py>(
        item: &Bound<'py, PyTuple>,
        context: &Context<'_, 'py>,
        depth: usize,
    ) -> Option<Arc<Self>> {
        let tree = |value: Bound<'py, PyAny>| {
            Self::node(value.cast_exact::<PyTuple>().ok()?, context, depth + 1)
        };
        let mut parts = Parts::new("CASE");
        let mut results = Vec::new();
        // The result of a condition that is always true replaces the default.
        let mut fallback = None;
        let mut rendered = false;
        let mut filters = Vec::new();
        for case in item.get_item(1).ok()?.cast_exact::<PyTuple>().ok()? {
            let case = case.cast_exact::<PyTuple>().ok()?;
            let result = tree(case.get_item(1).ok()?)?;
            let filter = Arc::new(context.condition(&case.get_item(0).ok()?)?);
            if contains_xor(&filter.predicate) {
                return None;
            }
            let aliases = context.aliases(&filter)?;
            let (statement, clause, single) =
                condition(context.schema, &filter.predicate, &aliases.columns)?;
            if let Some(joins) = &context.schema.joins {
                parts.paths |= joins.condition_paths(&filter.predicate)?;
            }
            parts.filters.push(filter.clone());
            parts.track(&result)?;
            match clause {
                _ if fallback.is_some() => {}
                Clause::Terms(_) => {
                    rendered = true;
                    parts.text(" WHEN ");
                    if single {
                        write!(parts.resolved(), "({})", statement.sql).unwrap();
                        parts.sql.push_str(&statement.sql);
                    } else {
                        parts.text(&statement.sql);
                    }
                    parts
                        .params
                        .extend(statement.binds.iter().map(|&(source, index)| {
                            if source == ALIAS {
                                aliases.params[index].clone()
                            } else {
                                Parameter::Filter(filter.clone(), index)
                            }
                        }));
                    parts.text(" THEN ");
                    parts.source(&result);
                }
                Clause::Constant(false) => {}
                Clause::Constant(true) => fallback = Some(result.clone()),
                Clause::Omitted => return None,
            }
            filters.push(filter);
            results.push(result);
        }
        // Django renders only the default here, with a cast in some versions.
        if !rendered {
            return None;
        }
        let default = tree(item.get_item(2).ok()?)?;
        parts.track(&default)?;
        parts.groups = context.case_groups(&filters, &results, &default)?;
        let (kind, field) = match output_kind(&item.get_item(3).ok()?)? {
            Some(kind) => (kind, None),
            None => output(&results.iter().chain([&default]).collect::<Vec<_>>())?,
        };
        parts.text(" ELSE ");
        parts.source(fallback.as_ref().unwrap_or(&default));
        parts.text(" END");
        parts.finish(kind, field)
    }
}

/// The annotations of one condition, with the parameters that they repeat.
struct Aliases {
    columns: Vec<AliasColumn>,
    params: Vec<Parameter>,
}

impl Context<'_, '_> {
    /// Describe the annotations that a condition repeats.
    fn aliases(&self, filter: &Filter) -> Option<Aliases> {
        let mut aliases = Aliases {
            columns: Vec::new(),
            params: Vec::new(),
        };
        let mut fields = filter.alias_fields();
        while fields != 0 {
            let field = ALIAS + fields.trailing_zeros() as usize;
            fields &= fields - 1;
            let expression = self.annotations?.reference(field)?;
            let start = aliases.params.len();
            aliases.params.extend_from_slice(expression.params());
            aliases.columns.push(AliasColumn {
                field,
                sql: expression.resolved_sql().to_owned(),
                params: start..aliases.params.len(),
            });
        }
        Some(aliases)
    }

    /// Group a CASE that contains an aggregate by the operands of its conditions and results.
    fn case_groups(
        &self,
        filters: &[Arc<Filter>],
        results: &[Arc<Expression>],
        default: &Arc<Expression>,
    ) -> Option<Option<Box<[Arc<Expression>]>>> {
        if !default.contains_aggregate()
            && !filters.iter().any(|filter| filter.has_having())
            && !results.iter().any(|result| result.contains_aggregate())
        {
            return Some(None);
        }
        let mut sources = Vec::new();
        for (filter, result) in filters.iter().zip(results) {
            self.operands(&filter.predicate, &mut sources)?;
            sources.push(result.clone());
        }
        sources.push(default.clone());
        Some(groups(sources.iter()))
    }

    fn operands(&self, predicate: &Predicate, sources: &mut Vec<Arc<Expression>>) -> Option<()> {
        let source = |field: usize| {
            if field < ALIAS {
                // Django does not see that a filter on a relation is equal to F().
                let source = self.schema.fields.get(field)?;
                (source.name == source.attname).then(|| Expression::column(self.schema, field))?
            } else {
                self.annotations?.reference(field)
            }
        };
        match predicate {
            Predicate::Test { field, .. } => sources.push(source(*field)?),
            Predicate::Comparison(test) => {
                sources.push(source(test.field)?);
                let Rhs::Expression(expr) = &test.rhs else {
                    return None;
                };
                sources.push(expr.clone());
            }
            Predicate::Group { children, .. } => {
                for child in children {
                    self.operands(child, sources)?;
                }
            }
            Predicate::Exists(_) | Predicate::Subquery(_) => return None,
        }
        Some(())
    }

    /// Copy the values of one Q. An application can change the Q later.
    fn condition(&self, q: &Bound<'_, PyAny>) -> Option<Filter> {
        let q_cls = self.q_cls?;
        if !q.is_exact_instance(q_cls) {
            return None;
        }
        // Django raises the error again if the caller changed the Q to an invalid state.
        Filter::parse_condition(self.schema, self.annotations, q_cls, q).ok()?
    }
}
