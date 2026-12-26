//! Render CASE and the standard database functions from trusted names.
//! Infer the output type with Django's rule for mixed sources.

use super::super::annotations::ALIAS;
use super::super::operand::Rhs;
use super::super::plan::{Function, Kind, Predicate, Schema};
use super::super::predicate::Filter;
use super::super::sql::{AliasColumn, Clause, condition};
use super::super::value::{Scalar, string};
use super::{Context, Expression, FUNCTION, Parameter, Top, Wrapped, groups};
use pyo3::prelude::*;
use pyo3::types::PyTuple;
use std::borrow::Cow;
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

/// Django cannot tell one class from another for a file.
fn supported(kind: Kind) -> bool {
    !matches!(kind, Kind::Other | Kind::File)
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

/// Name the PostgreSQL type of a Cast. `sizes` is a length, or a precision and a scale.
fn cast_type(kind: Kind, sizes: Option<&[u32]>) -> Option<Cow<'static, str>> {
    let name = match (kind, sizes) {
        (Kind::Int2 | Kind::Positive2, None) => "smallint",
        (Kind::Int4 | Kind::Positive4, None) => "integer",
        (Kind::Int8 | Kind::Positive8, None) => "bigint",
        (Kind::Float, None) => "double precision",
        (Kind::Bool, None) => "boolean",
        (Kind::Text, None) => "varchar",
        (Kind::LongText, None) => "text",
        (Kind::Date, None) => "date",
        (Kind::DateTime | Kind::NaiveDateTime, None) => "timestamp with time zone",
        (Kind::Time, None) => "time",
        (Kind::Duration, None) => "interval",
        (Kind::Decimal, Some([])) => "numeric",
        (Kind::Text, Some([length])) => return Some(format!("varchar({length})").into()),
        (Kind::Decimal, Some([digits, places])) => {
            return Some(format!("numeric({digits}, {places})").into());
        }
        _ => return None,
    };
    Some(name.into())
}

pub(super) fn output_kind(item: &Bound<'_, PyAny>) -> Option<Option<Kind>> {
    if item.is_none() {
        return Some(None);
    }
    Kind::parse(string(item)?).map(Some)
}

/// Collect the parts that a parent takes from its sources.
pub(super) struct Parts {
    sql: String,
    resolved: Option<String>,
    pub params: Vec<Parameter>,
    filters: Vec<Arc<Filter>>,
    paths: u64,
    pub nodes: usize,
    pub needs: u8,
    pub top: Top,
    pub wrapped: Option<Wrapped>,
    pub groups: Option<Box<[Arc<Expression>]>>,
    level: Option<usize>,
}

/// A rendered Q, with the parameters of the annotations that it repeats.
struct Condition {
    filter: Arc<Filter>,
    sql: String,
    params: Vec<Parameter>,
    clause: Clause,
    /// Django adds parentheses when it resolves the condition again.
    single: bool,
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
            needs: FUNCTION,
            top: Top::Plain,
            wrapped: None,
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

    /// NULL is an empty string in a concatenation. Django casts the other types to text.
    fn joined(&mut self, item: &Expression) -> Option<()> {
        self.text("COALESCE(");
        if matches!(
            item.kind?,
            Kind::Text | Kind::LongText | Kind::Slug | Kind::Email | Kind::Url
        ) {
            self.source(item);
        } else {
            self.text("(");
            self.source(item);
            self.text(")::text");
        }
        self.text(", %s)");
        let empty = Arc::new(Scalar::Text(String::new()));
        self.params.push(Parameter::Literal(empty, Kind::Text));
        Some(())
    }

    /// Copy and render a Q. Its columns take part even if Django does not render it.
    fn condition(&mut self, context: &Context<'_, '_>, q: &Bound<'_, PyAny>) -> Option<Condition> {
        let filter = Arc::new(context.condition(q)?);
        let aliases = context.aliases(&filter)?;
        let (statement, clause, single) =
            condition(context.schema, &filter.predicate, &aliases.columns)?;
        if let Some(joins) = &context.schema.joins {
            self.paths |= joins.condition_paths(&filter.predicate)?;
        }
        self.needs |= filter.needs();
        self.filters.push(filter.clone());
        let binds = statement.binds.iter().map(|&(source, index)| {
            if source == ALIAS {
                aliases.params[index].clone()
            } else {
                Parameter::Filter(filter.clone(), index)
            }
        });
        Some(Condition {
            params: binds.collect(),
            filter,
            sql: statement.sql,
            clause,
            single,
        })
    }

    fn terms(&mut self, condition: &Condition) {
        if condition.single {
            write!(self.resolved(), "({})", condition.sql).unwrap();
            self.sql.push_str(&condition.sql);
        } else {
            self.text(&condition.sql);
        }
        self.params.extend_from_slice(&condition.params);
    }

    /// Render a Q that depends on the row.
    pub fn predicate(&mut self, context: &Context<'_, '_>, q: &Bound<'_, PyAny>) -> Option<()> {
        let condition = self.condition(context, q)?;
        // Django groups by the annotations that this condition names.
        if !matches!(condition.clause, Clause::Terms(_)) || condition.filter.alias_fields() != 0 {
            return None;
        }
        self.terms(&condition);
        Some(())
    }

    /// Django resolves the names of each source, even if it does not render it.
    pub fn track(&mut self, item: &Expression) -> Option<()> {
        self.filters.extend_from_slice(&item.filters);
        self.paths |= item.paths;
        self.level = self.level.max(item.level);
        self.nodes += item.nodes;
        self.needs |= item.needs;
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
                needs: self.needs,
                top: self.top,
                wrapped: self.wrapped,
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
            parts.operand(", ", delimiter)?;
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
    let numbers = || args.iter().all(|arg| arg.kind.is_some_and(number));
    let inferred = match (name, args) {
        ("LOWER" | "UPPER" | "TRIM" | "LTRIM" | "RTRIM" | "REVERSE", [_]) => {
            let kind = first.kind.filter(|kind| kind.is_text())?;
            Some((kind, first.output))
        }
        ("LENGTH", [_]) => first
            .kind
            .filter(|kind| kind.is_text())
            .map(|_| (Kind::Int4, None)),
        ("ABS" | "CEILING" | "FLOOR" | "SIGN", [_]) => {
            Some((first.kind.filter(|&kind| number(kind))?, first.output))
        }
        ("CHR", [_])
        | ("LEFT" | "RIGHT" | "REPEAT" | "SUBSTRING", [_, _])
        | ("LPAD" | "RPAD" | "SUBSTRING", [_, _, _]) => Some((Kind::Text, None)),
        ("ASCII", [_]) | ("STRPOS", [_, _]) => Some((Kind::Int4, None)),
        ("ROUND", [_, precision])
            if precision.literal_only() && precision.kind == Some(Kind::Int4) =>
        {
            Some((first.kind.filter(|&kind| number(kind))?, first.output))
        }
        ("SQRT" | "EXP" | "LN", [_]) | ("MOD" | "POWER", [_, _]) if numbers() => {
            let decimal = args.iter().any(|arg| arg.kind == Some(Kind::Decimal));
            let kind = if decimal { Kind::Decimal } else { Kind::Float };
            Some((kind, None))
        }
        ("CAST", [_]) => Some((explicit?, None)),
        // Django rejects mixed sources only if it must infer the field.
        ("CONCAT", [_])
        | ("NULLIF" | "CONCATPAIR", [_, _])
        | ("REPLACE", [_, _, _])
        | ("COALESCE" | "GREATEST" | "LEAST", [_, _, ..]) => match explicit {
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
            let sizes = match item.len() {
                5 => Some(item.get_item(3).ok()?.extract::<Vec<u32>>().ok()?),
                _ => None,
            };
            Some(cast_type(kind, sizes.as_deref())?)
        } else {
            None
        };
        // PostgreSQL has no function of these names for a double precision and an integer.
        let numeric = matches!(name, "ROUND" | "MOD");
        // Django joins the text with an operator that it puts in parentheses.
        let pair = name == "CONCATPAIR";
        let mut parts = Parts::new(if cast.is_some() || pair { "" } else { name });
        parts.groups = groups(args.iter());
        if name == "CONCAT" {
            // This function only contains the first pair.
            parts.sql.clear();
            parts.source(&args[0]);
            parts.track(&args[0])?;
            return parts.finish(kind, output);
        }
        parts.text("(");
        for (i, arg) in args.iter().enumerate() {
            if i != 0 {
                parts.text(if pair { " || " } else { ", " });
            }
            if pair {
                parts.joined(arg)?;
            } else if numeric && arg.kind == Some(Kind::Float) {
                parts.text("(");
                parts.source(arg);
                parts.text(")::numeric(1000, 15)");
            } else {
                parts.source(arg);
            }
            parts.track(arg)?;
        }
        parts.text(")");
        if let Some(name) = cast {
            parts.text("::");
            parts.text(&name);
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
            let condition = parts.condition(context, &case.get_item(0).ok()?)?;
            parts.track(&result)?;
            match condition.clause {
                _ if fallback.is_some() => {}
                Clause::Terms(_) => {
                    rendered = true;
                    parts.text(" WHEN ");
                    parts.terms(&condition);
                    parts.text(" THEN ");
                    parts.source(&result);
                }
                Clause::Constant(false) => {}
                Clause::Constant(true) => fallback = Some(result.clone()),
                Clause::Omitted => return None,
            }
            filters.push(condition.filter);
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
        // Django casts a CASE of these types.
        if matches!(kind, Kind::Time | Kind::Uuid) {
            return None;
        }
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
            // Django groups by the part of a date, not by its column.
            Predicate::Test {
                field,
                transform: None,
                ..
            } => sources.push(source(*field)?),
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
            Predicate::Test { .. } | Predicate::Exists(_) | Predicate::Subquery(_) => return None,
        }
        Some(())
    }

    /// Copy the values of one Q. An application can change the Q later.
    pub(super) fn condition(&self, q: &Bound<'_, PyAny>) -> Option<Filter> {
        let q_cls = self.q_cls?;
        if !q.is_exact_instance(q_cls) {
            return None;
        }
        // Django raises the error again if the caller changed the Q to an invalid state.
        Filter::parse_condition(self.schema, self.annotations, q_cls, q).ok()?
    }
}
