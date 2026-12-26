//! PostgreSQL set operators. A combined plan keeps the input queries intact:
//! the outer ORDER BY and limits are independent of each operand's slice.

use std::borrow::Cow;
use std::sync::Arc;

use pyo3::prelude::*;
use pyo3::types::{PyAny, PyList, PyTuple, PyType};

use super::super::annotations::ALIAS;
use super::super::plan::Order;
use super::{Query, Step, Terminal, sql};

#[derive(Clone, Copy, PartialEq, Eq)]
enum Operator {
    Union,
    Intersection,
    Difference,
}

#[derive(Clone)]
pub(super) struct Combined {
    operator: Operator,
    all: bool,
    /// Django already cleared the ordering of the operands of a live query.
    resolved: bool,
    parts: Vec<Query>,
    // Bound the total statement size, even for q.union(q).union(...).
    leaves: usize,
}

/// An output column of the first operand. ORDER BY can only refer to these.
struct Column<'a> {
    alias: Cow<'a, str>,
    sql: Option<&'a str>,
    annotation: bool,
}

struct Ordering {
    sql: String,
    /// The fields that Django adds to each operand, as F(name), and their aliases.
    hidden: Vec<(String, String)>,
}

impl Query {
    pub(super) fn combined(&self) -> Option<&Combined> {
        match self.steps.first().map(Arc::as_ref) {
            Some(Step::Combine(combined)) => Some(combined),
            _ => None,
        }
    }

    /// The caller of a `resolved` combination applies the live ordering of the result.
    pub(super) fn combine(
        &self,
        py: Python<'_>,
        operation: &str,
        others: Vec<Py<Query>>,
        all: bool,
        resolved: bool,
    ) -> Option<Self> {
        let operator = match operation {
            "union" => Operator::Union,
            "intersection" if !all => Operator::Intersection,
            "difference" if !all => Operator::Difference,
            _ => return None,
        };
        if others.is_empty() || others.len() >= 64 {
            return None;
        }
        let propagate = self.schema.features.propagate_combined_ordering;
        let mut parts = Vec::with_capacity(others.len() + 1);
        let mut leaves = 0;
        for part in std::iter::once(self).chain(others.iter().map(|q| q.bind(py).get())) {
            // Django reads these keys against the columns of each operand.
            let select = &part.select;
            if !select.orders_by_name()
                || select.related.is_some()
                || (select.loaded.is_some() && select.annotations.is_some())
            {
                return None;
            }
            leaves += part.combined().map_or(1, |combined| combined.leaves);
            if leaves > 64 {
                return None;
            }
            // Django 6.1 clears explicit ordering on unsliced right operands.
            parts.push(if propagate && !resolved && !parts.is_empty() {
                part.unordered(py, true)
            } else {
                part.clone()
            });
        }
        let mut select = self.select.clone();
        select.low = 0;
        select.high = None;
        select.empty = false;
        select.reversed &= !resolved;
        select.reset_ordering(resolved || propagate);
        Some(Self {
            schema: self.schema.clone(),
            select,
            steps: vec![Arc::new(Step::Combine(Combined {
                operator,
                all,
                resolved,
                parts,
                leaves,
            }))],
        })
    }

    /// `Query.clear_ordering(force=False)` of Django 6.1. It also clears the operands.
    pub(super) fn unordered(&self, py: Python<'_>, keep_default: bool) -> Self {
        let mut query = self.clone();
        if query.select.is_sliced() || query.select.distinct_on() {
            return query;
        }
        let keep_default = keep_default
            && !query
                .steps
                .iter()
                .any(|s| matches!(&**s, Step::Order(keys, _) if keys.bind(py).is_empty()));
        query.select.reset_ordering(keep_default);
        query.clear_operands(py, keep_default);
        query
    }

    fn clear_operands(&mut self, py: Python<'_>, keep_default: bool) {
        if self.schema.features.propagate_combined_ordering
            && let Some(combined) = self.combined()
        {
            let mut combined = combined.clone();
            for part in &mut combined.parts {
                *part = part.unordered(py, keep_default);
            }
            self.steps[0] = Arc::new(Step::Combine(combined));
        }
    }

    /// A string key of a combined query refers to F(name) in each operand,
    /// not to the ordering of a related model.
    pub(super) fn order_combined(
        &self,
        keys: &Bound<'_, PyTuple>,
        names: Vec<String>,
    ) -> Option<Self> {
        if self.select.is_sliced() {
            return None;
        }
        let order = names
            .into_iter()
            .map(|key| {
                let descending = key.starts_with('-');
                let name = key.strip_prefix('-').unwrap_or(&key);
                let annotations = self.select.annotations.as_deref();
                let field = self.schema.find(name).or_else(|| annotations?.find(name))?;
                // A bare reverse relation has its own rules for the target column.
                if self
                    .schema
                    .joins
                    .as_ref()
                    .is_some_and(|joins| joins.lookup(name).is_some())
                {
                    return None;
                }
                Some(Order::new(Some(name.into()), field, descending))
            })
            .collect::<Option<Vec<_>>>()?;
        let mut select = self.select.clone();
        select.set_ordering(order);
        let mut query = self.push(select, Step::Order(keys.clone().unbind(), None))?;
        if !self.combined()?.resolved {
            query.clear_operands(keys.py(), true);
        }
        Some(query)
    }

    /// Give each operand the columns of a new path of the result.
    pub(super) fn join_combined(&self, expanded: &Self) -> Option<Self> {
        let mut combined = self.combined()?.clone();
        for part in &mut combined.parts {
            // The new graph does not select the columns of select_related().
            if part
                .schema
                .joins
                .as_ref()
                .is_some_and(|joins| joins.related_fields().next().is_some())
            {
                return None;
            }
            *part = part.with_joins(expanded)?;
        }
        let mut query = self.clone();
        query.schema = super::Schema::extend_joins(&self.schema, &expanded.schema)?;
        query.steps[0] = Arc::new(Step::Combine(combined));
        Some(query)
    }

    fn explicit_columns(&self) -> bool {
        self.select
            .projection
            .as_ref()
            .is_some_and(|p| !p.fields.is_empty())
    }

    fn grouped(&self) -> bool {
        self.select
            .annotations
            .as_ref()
            .is_some_and(|a| a.groups.is_some())
    }

    fn sorts_hidden_columns(&self) -> bool {
        let (Some(_), Some(p)) = (&self.select.distinct, &self.select.projection) else {
            return false;
        };
        !p.fields.is_empty()
            && self
                .select
                .orders(&self.schema, Terminal::All)
                .is_none_or(|order| order.iter().any(|key| !p.fields.contains(&key.field)))
    }

    fn output_width(&self) -> usize {
        if let Some(p) = &self.select.projection
            && !p.fields.is_empty()
        {
            return p.fields.len();
        }
        let base = self
            .select
            .loaded
            .as_ref()
            .map_or_else(|| self.schema.width(), |fields| fields.len());
        let related = self
            .schema
            .joins
            .as_ref()
            .filter(|_| self.select.projection.is_none())
            .map_or(0, |joins| joins.related_fields().count());
        base + self.select.annotations.as_ref().map_or(0, |a| a.width()) + related
    }

    /// `Query.set_values()` on a copy of an operand, after `add_annotation()`.
    fn with_columns(&self, names: Option<&[String]>, hidden: &[(String, String)]) -> Option<Self> {
        let mut part = self.clone();
        if !hidden.is_empty() && part.select.loaded.is_some() {
            return None;
        }
        for (name, alias) in hidden {
            let field = part.schema.find(name)?;
            if let Some(joins) = &part.schema.joins {
                let filters = part.filters().map(|filter| &filter.predicate);
                if !joins.can_append(&part.select, filters, field) {
                    return None;
                }
            }
            let annotations = part.select.annotations.get_or_insert_with(Arc::default);
            Arc::make_mut(annotations).add_column(&part.schema, field, alias)?;
        }
        if let Some(names) = names {
            part.select.project(&part.schema, names.to_vec())?;
            // set_values() also removes the deferred columns.
            part.select.loaded = None;
        }
        Some(part)
    }
}

type Rendered<'py> = Option<(String, Vec<Bound<'py, PyAny>>)>;

impl Combined {
    pub(super) fn parts(&self) -> &[Query] {
        &self.parts
    }

    /// Give each operand the aliases of a subquery.
    pub(super) fn aliased(
        &self,
        query: &Query,
        q_cls: &Bound<'_, PyType>,
        level: usize,
    ) -> PyResult<Option<Query>> {
        let mut combined = self.clone();
        for part in &mut combined.parts {
            let Some(aliased) = part.aliased_copy(q_cls, level)? else {
                return Ok(None);
            };
            *part = aliased;
        }
        let mut query = query.clone();
        let Some(schema) = query.schema.scoped(level) else {
            return Ok(None);
        };
        query.schema = schema;
        // The result reads the columns of its first operand.
        if query.select.annotations.is_some() {
            query.select.annotations = combined.parts[0].select.annotations.clone();
        }
        query.steps[0] = Arc::new(Step::Combine(combined));
        Ok(Some(query))
    }

    pub(super) fn first(&self) -> &Query {
        &self.parts[0]
    }

    pub(super) fn replay(&self, ops: &Bound<'_, PyList>) -> PyResult<()> {
        let operation = match self.operator {
            Operator::Union => "union",
            Operator::Intersection => "intersection",
            Operator::Difference => "difference",
        };
        ops.append(("combine", (operation, self.all, self.parts.clone()), ()))
    }

    fn connector(&self) -> &'static str {
        match self.operator {
            Operator::Union if self.all => " UNION ALL ",
            Operator::Union => " UNION ",
            Operator::Intersection => " INTERSECT ",
            Operator::Difference => " EXCEPT ",
        }
    }

    /// The SELECT of the result, with the aliases of `get_select(with_col_aliases=True)`.
    fn columns<'a>(query: &'a Query, count: bool) -> Vec<Column<'a>> {
        let (schema, select) = (&query.schema, &query.select);
        let annotations = select.annotations.as_deref();
        let sql = |field: usize| {
            if let Some(item) = annotations.and_then(|a| a.get(field)) {
                return item.column(schema);
            }
            schema.columns.get(field).map(String::as_str)
        };
        if let Some(p) = &select.projection
            && !p.fields.is_empty()
        {
            return p
                .names
                .iter()
                .zip(&p.fields)
                .map(|(name, &field)| Column {
                    alias: name.into(),
                    sql: sql(field),
                    annotation: field >= ALIAS,
                })
                .collect();
        }
        let visible: Vec<_> = annotations.map_or(Vec::new(), |a| a.visible_columns());
        let mut fields: Vec<_> = match &select.loaded {
            // Query.get_aggregation() drops the columns of a model.
            _ if count && select.projection.is_none() && select.distinct.is_none() => {
                if visible.is_empty() {
                    vec![schema.pk_order.field]
                } else {
                    Vec::new()
                }
            }
            Some(fields) => fields.to_vec(),
            None => (0..schema.width()).collect(),
        };
        let base = fields.len();
        fields.extend(visible.iter().map(|&(field, _)| field));
        if !count
            && select.projection.is_none()
            && let Some(joins) = &schema.joins
        {
            fields.extend(joins.related_fields());
        }
        let mut unnamed = 0;
        fields
            .into_iter()
            .enumerate()
            .map(|(i, field)| {
                let name = i.checked_sub(base).and_then(|i| visible.get(i));
                Column {
                    alias: if let Some(&(_, name)) = name {
                        name.into()
                    } else {
                        unnamed += 1;
                        format!("col{unnamed}").into()
                    },
                    sql: sql(field),
                    annotation: name.is_some(),
                }
            })
            .collect()
    }

    fn ordering(&self, query: &Query, terminal: Terminal) -> Option<Ordering> {
        let select = &query.select;
        let order = select.orders(&query.schema, terminal)?;
        let mut result = Ordering {
            sql: String::new(),
            hidden: Vec::new(),
        };
        // Django applies the default ordering to a combination of groups,
        // but it does not treat that combination as ordered.
        if !select.explicit_ordering()
            && query.grouped()
            && !query.schema.ordering.is_empty()
            && terminal != Terminal::Exists
        {
            return None;
        }
        if order.is_empty() {
            return Some(result);
        }
        // Hidden columns can require one more subquery.
        if terminal == Terminal::Count && select.distinct.is_some() {
            return None;
        }
        let columns = Self::columns(query, terminal == Terminal::Count);
        let explicit = query.explicit_columns();
        let mut index = match &select.projection {
            Some(p) if p.fields.is_empty() => query.schema.width(),
            Some(p) => p.fields.iter().filter(|&&field| field < ALIAS).count(),
            None => {
                usize::from(terminal == Terminal::Count && !columns.iter().any(|c| c.annotation))
            }
        };
        let reverse = select.reversed ^ (terminal == Terminal::Last);
        let mut seen: Vec<String> = Vec::new();
        for key in order {
            let name = key.name.as_deref()?;
            let position = columns.iter().rposition(|c| c.alias == name);
            let source = query.schema.columns.get(key.field);
            let reference = if let Some(i) = position {
                (select.order_position(&query.schema, key, i) + 1).to_string()
            } else if let Some(column) = columns.iter().find(|c| {
                // values() requires the exact name of an annotation.
                c.sql == source.map(String::as_str) && !(explicit && c.annotation)
            }) {
                format!(r#""{}""#, column.alias)
            } else {
                // Each operand must select this column. Django raises if an
                // operand has its own projection.
                source?;
                if (!explicit && !query.schema.features.propagate_combined_ordering)
                    || select.distinct.is_some()
                    || self.parts.iter().any(|part| {
                        part.explicit_columns()
                            || part.combined().is_some()
                            || part.grouped()
                            || part.select.distinct.is_some()
                    })
                {
                    return None;
                }
                index += 1;
                let alias = format!("__orderbycol{index}");
                let reference = format!(r#""{alias}""#);
                result.hidden.push((name.into(), alias));
                reference
            };
            if seen.contains(&reference) {
                continue;
            }
            result
                .sql
                .push_str(if seen.is_empty() { " ORDER BY " } else { ", " });
            result.sql.push_str(&reference);
            result.sql.push_str(if key.descending ^ reverse {
                " DESC"
            } else {
                " ASC"
            });
            seen.push(reference);
        }
        Some(result)
    }

    pub(super) fn statement<'py>(
        &self,
        query: &Query,
        terminal: Terminal<'_>,
        integers: &Bound<'py, PyTuple>,
    ) -> PyResult<Option<(String, Bound<'py, PyTuple>)>> {
        if matches!(terminal, Terminal::Summary(_)) {
            return Ok(None);
        }
        let py = integers.py();
        // Django 6.1 clears the operands when the terminal clears or replaces
        // the ordering of the result.
        let select = &query.select;
        let ordered = |terminal| {
            select
                .orders(&query.schema, terminal)
                .is_some_and(|order| !order.is_empty())
        };
        let free = !select.is_sliced() && !select.distinct_on();
        let clear = match terminal {
            Terminal::First | Terminal::Last if !select.first_from_cache(&query.schema) => {
                Some(true)
            }
            Terminal::Get if free => Some(true),
            Terminal::Count if free && !ordered(terminal) => Some(false),
            Terminal::Exists if self.operator != Operator::Union => Some(false),
            _ => None,
        };
        let cleared;
        let mut query = query;
        if let Some(keep_default) = clear {
            let mut copy = query.clone();
            copy.clear_operands(py, keep_default);
            cleared = copy;
            query = &cleared;
        }
        let Some((mut sql, params)) = query
            .combined()
            .expect("a combined plan")
            .render(query, terminal, integers, true)?
        else {
            return Ok(None);
        };
        if terminal == Terminal::Count && !sql.is_empty() {
            sql = format!("SELECT COUNT(*) FROM ({sql}) subquery");
        }
        Ok(Some((sql, PyTuple::new(py, params)?)))
    }

    /// Return an empty statement if Django raises EmptyResultSet.
    fn render<'py>(
        &self,
        query: &Query,
        terminal: Terminal<'_>,
        integers: &Bound<'py, PyTuple>,
        elide: bool,
    ) -> PyResult<Rendered<'py>> {
        let select = &query.select;
        let empty = Ok(Some((String::new(), Vec::new())));
        let exists = terminal == Terminal::Exists;
        // Query.exists() keeps the columns of a slice of distinct rows.
        if exists && select.distinct.is_some() && select.is_sliced() {
            return Ok(None);
        }
        let Some(order) = self.ordering(query, terminal) else {
            return Ok(None);
        };
        // Django adds the columns of a nested ordering to the outer selection too.
        if select.operand && !order.hidden.is_empty() {
            return Ok(None);
        }
        // Django resolves the ordering before it finds that there are no rows.
        // The ordering of a nested combination can also be invalid.
        if select.is_empty() {
            let nested = self.parts.iter().any(|part| part.combined().is_some());
            return if elide && !nested { empty } else { Ok(None) };
        }
        // values() on the result applies to operands without their own
        // projection. exists() clears the outer selection first.
        let mut names = select
            .projection
            .as_ref()
            .filter(|p| !p.fields.is_empty() && !exists)
            .map(|p| p.names.clone());
        if let Some(names) = &mut names {
            names.extend(order.hidden.iter().map(|(_, alias)| alias.clone()));
        }
        // Query.exists(limit=False) recurses only into UNION operands.
        // INTERSECT and EXCEPT still compare their original columns.
        let project_one = exists && self.operator == Operator::Union;
        let mut width = None;
        let mut parts = Vec::with_capacity(self.parts.len());
        for part in &self.parts {
            let names = names.as_deref().filter(|_| !part.explicit_columns());
            let part = if names.is_some() || !order.hidden.is_empty() {
                let Some(part) = part.with_columns(names, &order.hidden) else {
                    return Ok(None);
                };
                Cow::Owned(part)
            } else {
                Cow::Borrowed(part)
            };
            // PostgreSQL rejects different widths, but not if Django drops an empty operand.
            // DISTINCT also selects the other columns of ORDER BY.
            if part.sorts_hidden_columns() {
                return Ok(None);
            }
            if !project_one
                && *width.get_or_insert_with(|| part.output_width()) != part.output_width()
            {
                return Ok(None);
            }
            parts.push(part);
        }
        let mut sql = String::new();
        let mut params = Vec::new();
        let mut count = 0;
        let mut last_empty = None;
        let mut append = |statement: String, binds: Vec<_>| {
            if count != 0 {
                sql.push_str(self.connector());
            }
            sql.push('(');
            sql.push_str(&statement);
            sql.push(')');
            params.extend(binds);
            count += 1;
            count
        };
        let mut rendered = 0;
        for part in &parts {
            let Some((statement, binds)) = part.operand(project_one, integers, elide)? else {
                return Ok(None);
            };
            if statement.is_empty() {
                // An empty first operand is decisive for EXCEPT. Any empty
                // operand makes an intersection empty.
                if self.operator == Operator::Intersection
                    || self.operator == Operator::Difference && rendered == 0
                {
                    return empty;
                }
                last_empty = Some(part);
                continue;
            }
            rendered = append(statement, binds);
        }
        if rendered == 0 {
            return empty;
        }
        let limited = select.is_sliced()
            || !select.operand && !matches!(terminal, Terminal::All | Terminal::Count);
        if rendered == 1
            && self.operator == Operator::Union
            && limited
            && let Some(part) = last_empty
        {
            // Django keeps one empty operand, so that the limits of the result
            // cannot collide with those of a single operand.
            let Some((statement, binds)) = part.operand(project_one, integers, false)? else {
                return Ok(None);
            };
            append(statement, binds);
        }
        sql.push_str(&order.sql);
        sql::limits(select, terminal, &mut sql);
        Ok(Some((sql, params)))
    }
}

impl Query {
    /// Render an operand with an alias for each column.
    fn operand<'py>(
        &self,
        project_one: bool,
        integers: &Bound<'py, PyTuple>,
        elide: bool,
    ) -> PyResult<Rendered<'py>> {
        let terminal = if project_one {
            Terminal::Exists
        } else {
            Terminal::All
        };
        let mut part = self.clone();
        part.select.operand = true;
        part.select.keep_empty = !elide;
        if let Some(combined) = self.combined() {
            if project_one && combined.operator != Operator::Union {
                part.clear_operands(integers.py(), false);
            }
            let combined = part.combined().expect("a combined plan");
            return combined.render(&part, terminal, integers, elide);
        }
        Ok(part
            .statement(terminal, integers)?
            .map(|(sql, params)| (sql, params.iter().collect())))
    }
}
