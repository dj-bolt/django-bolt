//! PostgreSQL SELECT with annotations. Emit parameters as each clause is
//! rendered. An alias expanded in ORDER BY or HAVING binds its values again.

use super::annotations::{ALIAS, Annotation, Annotations, Comparison, Output, Right};
use super::expressions::{Expression, Wrapped};
use super::joins::Exclusion;
use super::operand::Rhs;
use super::plan::{Order, Predicate, Schema, Select, Terminal, implicit_position};
use super::predicate::Filter;
use super::sql::{
    AliasColumn, Clause, RANDOM, Statement, annotated_conjunction, hide_order_columns, limits,
};
use pyo3::prelude::*;
use pyo3::types::{PyBool, PyTuple};
use std::borrow::Cow;
use std::fmt::Write;

#[derive(Clone, Copy)]
enum GroupKey<'a> {
    Column(usize),
    /// The column of a filter. Django gives it another output field than F().
    Filtered(usize),
    Expression(&'a Expression),
    Exists(&'a Filter, &'a Exclusion),
}

impl PartialEq for GroupKey<'_> {
    fn eq(&self, other: &Self) -> bool {
        match (self, other) {
            (Self::Column(lhs), Self::Column(rhs)) | (Self::Filtered(lhs), Self::Filtered(rhs)) => {
                lhs == rhs
            }
            (Self::Expression(lhs), Self::Expression(rhs)) => lhs == rhs,
            (Self::Exists(_, lhs), Self::Exists(_, rhs)) => std::ptr::eq(*lhs, *rhs),
            _ => false,
        }
    }
}

impl<'a> GroupKey<'a> {
    fn expression(schema: &Schema, expr: &'a Expression) -> Self {
        let Some(field) = expr.field else {
            return Self::Expression(expr);
        };
        Self::column(schema, field)
    }

    /// Django reads the primary key of a forward relation from the local column.
    fn column(schema: &Schema, field: usize) -> Self {
        let first = (field >= schema.width()).then(|| {
            schema
                .columns
                .iter()
                .position(|column| *column == schema.columns[field])
        });
        Self::Column(first.flatten().unwrap_or(field))
    }

    fn filtered(schema: &Schema, field: usize) -> Self {
        let source = &schema.fields[field];
        let aliased = match &schema.joins {
            // Django copies each column when it gives a subquery its aliases.
            _ if schema.is_nested() => false,
            Some(joins) if field >= schema.width() => joins.is_aliased(field),
            _ => !schema.columns[field].starts_with(schema.table.as_str()),
        };
        if aliased || source.name != source.attname {
            Self::Filtered(field)
        } else {
            Self::column(schema, field)
        }
    }

    fn sql(&self, schema: &'a Schema) -> &'a str {
        match *self {
            Self::Column(field) | Self::Filtered(field) => &schema.columns[field],
            Self::Expression(expr) => &expr.sql,
            Self::Exists(..) => "",
        }
    }
}

struct Compiler<'a, 'py> {
    schema: &'a Schema,
    annotations: &'a Annotations,
    columns: Vec<Output<'a>>,
    sql: String,
    params: Vec<Bound<'py, PyAny>>,
    aliases: Vec<AliasColumn>,
    alias_params: Vec<Bound<'py, PyAny>>,
    integers: &'a Bound<'py, PyTuple>,
    /// The unnamed columns get the aliases col1, col2, ...
    named: bool,
}

impl<'a, 'py> Compiler<'a, 'py> {
    fn expression(&mut self, field: usize, selected: bool) -> PyResult<()> {
        // Django resolves each annotation of a subquery again.
        let selected = selected && !self.schema.is_nested();
        if let Some(item) = self.annotations.get(field) {
            item.render(&mut self.sql, self.integers, &mut self.params, selected)?;
        } else {
            self.sql.push_str(&self.schema.columns[field]);
        }
        Ok(())
    }

    fn select(
        &mut self,
        terminal: Terminal,
        subquery: bool,
        related: &str,
        extra: &[usize],
    ) -> PyResult<()> {
        if terminal == Terminal::Count && !subquery {
            self.sql.push_str(r#"COUNT(*) AS "__count""#);
        } else if let Terminal::Summary(summary) = terminal
            && !subquery
        {
            summary.render(&mut self.sql, &mut self.params, self.integers)?;
        } else {
            for i in 0..self.columns.len() {
                if i > 0 {
                    self.sql.push_str(", ");
                }
                self.expression(self.columns[i].field, true)?;
                let column = &self.columns[i];
                if column.aliased {
                    write!(self.sql, r#" AS "{}""#, column.name).unwrap();
                } else if self.named {
                    write!(self.sql, r#" AS "col{}""#, i + 1).unwrap();
                }
            }
            if terminal == Terminal::Exists {
                if !self.columns.is_empty() {
                    self.sql.push_str(", ");
                }
                self.sql.push_str(r#"%s AS "a""#);
                self.params.push(self.integers.get_item(1)?.call1((1,))?);
            }
        }
        self.sql.push_str(related);
        for &field in extra {
            self.sql.push_str(", ");
            self.expression(field, false)?;
        }
        write!(self.sql, " FROM {}", self.schema.source).unwrap();
        Ok(())
    }

    fn comparison(&mut self, test: &Comparison) -> PyResult<()> {
        self.expression(test.field, false)?;
        self.sql.push_str(test.operator);
        match &test.value {
            Right::Scalar(value) => {
                self.sql.push_str("%s");
                self.params.push(value.bind(test.kind, self.integers)?);
            }
            Right::Expression(expr, _) => {
                if expr.wrap_rhs() {
                    write!(self.sql, "({})", expr.sql).unwrap();
                } else {
                    self.sql.push_str(&expr.sql);
                }
                expr.bind(self.integers, &mut self.params)?;
            }
        }
        Ok(())
    }

    /// Expand only the aliases used by the predicate tree. Each occurrence
    /// can then refer back to the same parameter slice, in clause order.
    fn filter_aliases(&mut self, mut fields: u64) -> PyResult<()> {
        while fields != 0 {
            let index = fields.trailing_zeros() as usize;
            fields &= fields - 1;
            let start = self.alias_params.len();
            let mut sql = String::new();
            self.annotations.items[index].render(
                &mut sql,
                self.integers,
                &mut self.alias_params,
                false,
            )?;
            // Lookup.process_lhs() puts parentheses around another lookup.
            if self.annotations.items[index].lookup.is_some() {
                sql.insert(0, '(');
                sql.push(')');
            }
            self.aliases.push(AliasColumn {
                field: ALIAS + index,
                sql,
                params: start..self.alias_params.len(),
            });
        }
        Ok(())
    }

    fn conditions(
        &mut self,
        filters: &[&Filter],
        comparisons: &[&Comparison],
        having: bool,
    ) -> PyResult<Option<Clause>> {
        let prefix = if having { " HAVING " } else { " WHERE " };
        let start = self.sql.len() + prefix.len();
        let mut cursor = 0;
        let mut terms = 0;
        // A comparison can sit between two regular filters. Keep Django's
        // conjunction order even when the right hand side adds its own binds.
        for test in comparisons
            .iter()
            .copied()
            .filter(|test| test.having == having)
            .map(Some)
            .chain(std::iter::once(None))
        {
            let end = test.map_or(filters.len(), |item| item.after);
            if end > cursor {
                let mut chunk = Statement::default();
                let predicates = filters[cursor..end]
                    .iter()
                    .map(|filter| filter.clause(having));
                match annotated_conjunction(
                    self.schema,
                    predicates,
                    &mut chunk,
                    true,
                    &self.aliases,
                ) {
                    None => return Ok(None),
                    Some(Clause::Constant(false)) => return Ok(Some(Clause::Constant(false))),
                    Some(Clause::Terms(n)) => {
                        self.sql.push_str(if terms == 0 { prefix } else { " AND " });
                        self.sql.push_str(&chunk.sql);
                        for (filter, value) in chunk.binds {
                            self.params.push(if filter == ALIAS {
                                self.alias_params[value].clone()
                            } else {
                                filters[cursor + filter].bind(value, self.integers)?
                            });
                        }
                        terms += n;
                    }
                    _ => (),
                }
                cursor = end;
            }
            if let Some(test) = test {
                self.sql.push_str(if terms == 0 { prefix } else { " AND " });
                self.comparison(test)?;
                terms += 1;
            }
        }
        if terms > 1 {
            self.sql.insert(start, '(');
            self.sql.push(')');
        }
        Ok(Some(Clause::Terms(terms)))
    }

    /// Django groups by the operand of an ExpressionWrapper, unless values() names the wrapper.
    fn unwraps(&self, field: usize) -> bool {
        let source = self.annotations.get(field).and_then(|a| a.source.as_ref());
        source.is_some_and(|source| source.wrapped.is_some())
            && !self.annotations.group_reference(field)
    }

    /// The key of a column or of an annotation that has no aggregate.
    fn group_key(&self, field: usize) -> Option<GroupKey<'a>> {
        match self.annotations.get(field) {
            None => Some(GroupKey::column(self.schema, field)),
            Some(a) if a.group_key() && !a.has_operand_keys() => {
                let source = a.source.as_ref()?;
                Some(match source.wrapped.filter(|_| self.unwraps(field)) {
                    Some(Wrapped::Column(column)) => GroupKey::column(self.schema, column),
                    _ => GroupKey::expression(self.schema, source),
                })
            }
            _ => None,
        }
    }

    fn group_keys(&self, field: usize) -> impl Iterator<Item = GroupKey<'a>> + use<'a, 'py> {
        let columns = self.annotations.get(field).into_iter();
        let columns = columns.flat_map(Annotation::group_columns);
        self.group_key(field)
            .into_iter()
            .chain(columns.map(|field| GroupKey::column(self.schema, field)))
    }

    fn tested_keys(&self, field: usize) -> Vec<GroupKey<'a>> {
        if field < ALIAS {
            vec![GroupKey::filtered(self.schema, field)]
        } else {
            self.group_keys(field).collect()
        }
    }

    fn filter_keys<'b>(
        &self,
        filter: &'b Filter,
        predicate: &'b Predicate,
        keys: &mut Vec<GroupKey<'b>>,
    ) where
        'a: 'b,
    {
        match predicate {
            Predicate::Test { field, .. } => keys.extend(self.tested_keys(*field)),
            Predicate::Comparison(test) => {
                keys.extend(self.tested_keys(test.field));
                if let Rhs::Expression(expr) = &test.rhs {
                    keys.extend(
                        expr.group_keys()
                            .iter()
                            .map(|e| GroupKey::expression(self.schema, e)),
                    );
                }
            }
            Predicate::Exists(exclusion) => {
                if exclusion.group_by_exists {
                    keys.push(GroupKey::Exists(filter, exclusion));
                } else {
                    keys.push(GroupKey::Column(exclusion.outer));
                }
                keys.extend(exclusion.nullable.map(GroupKey::Column));
            }
            // Filter::parse() rejects a subquery in HAVING.
            Predicate::Subquery(_) => {}
            Predicate::Group { children, .. } => {
                for child in children {
                    self.filter_keys(filter, child, keys);
                }
            }
        }
    }

    fn having_keys<'b>(
        &self,
        filters: &[&'b Filter],
        comparisons: &[&'b Comparison],
    ) -> Vec<GroupKey<'b>>
    where
        'a: 'b,
    {
        let mut keys = Vec::new();
        let mut cursor = 0;
        // Collect the nonaggregate operands of HAVING in expression order.
        for comparison in comparisons
            .iter()
            .copied()
            .filter(|c| c.having)
            .map(Some)
            .chain(std::iter::once(None))
        {
            let end = comparison.map_or(filters.len(), |c| c.after);
            for filter in &filters[cursor..end] {
                self.filter_keys(filter, filter.clause(true), &mut keys);
            }
            if let Some(test) = comparison {
                keys.extend(self.group_keys(test.field));
                if let Right::Expression(expr, _) = &test.value {
                    keys.extend(
                        expr.group_keys()
                            .iter()
                            .map(|e| GroupKey::expression(self.schema, e)),
                    );
                }
            }
            cursor = end;
        }
        keys
    }

    /// Tell if another annotation has an equal function that is not the same object.
    fn ambiguous(&self, key: &GroupKey<'_>) -> bool {
        let GroupKey::Expression(expr) = key else {
            return false;
        };
        expr.is_function()
            && self.annotations.items.iter().any(|item| {
                item.source
                    .as_deref()
                    .is_some_and(|source| !std::ptr::eq(source, *expr) && !source.differs(expr))
            })
    }

    fn group_by(
        &mut self,
        select: &Select,
        order: &[Order],
        having: &[GroupKey<'_>],
        subquery: bool,
    ) -> PyResult<bool> {
        let Some(minimal) = &self.annotations.groups else {
            return Ok(true);
        };
        // get_aggregation() replaces a model's default columns with the
        // primary key before computing the inner query's grouping.
        let minimal = if subquery && select.projection.is_none() && select.distinct.is_none() {
            std::slice::from_ref(&self.schema.pk_order.field)
        } else {
            minimal.as_slice()
        };
        if having.contains(&GroupKey::Filtered(self.schema.pk_order.field)) {
            return Ok(false);
        }
        let mut groups = Vec::new();
        let pk = GroupKey::Column(self.schema.pk_order.field);
        let model_group = minimal.contains(&self.schema.pk_order.field);
        // Keep HAVING references when the primary key determines the other
        // columns. Skip redundant model columns before allocating the list.
        let retained = |key: &GroupKey<'_>| {
            *key == pk
                || having.contains(key)
                || !matches!(key, GroupKey::Column(field) if *field < self.schema.width())
        };
        // Django starts with the retained grouping and adds selected and
        // explicitly ordered expressions, even when the latter are hidden.
        let fields = minimal
            .iter()
            .copied()
            .chain(self.columns.iter().map(|c| c.field))
            .chain(order.iter().map(|key| key.field));
        let typed = |expr: &Expression| expr.wrapped == Some(Wrapped::Typed);
        if having
            .iter()
            .any(|key| matches!(key, GroupKey::Expression(expr) if typed(expr)))
            || fields.clone().any(|field| {
                let source = self.annotations.get(field).and_then(|a| a.source.as_ref());
                source.is_some_and(|source| typed(source)) && self.unwraps(field)
            })
        {
            return Ok(false);
        }
        for key in fields
            .flat_map(|field| self.group_keys(field))
            .chain(having.iter().copied())
        {
            if (!model_group || retained(&key)) && !groups.contains(&key) {
                groups.push(key);
            }
        }
        if !model_group && groups.contains(&pk) {
            groups.retain(retained);
        }
        // A primary key also determines the other columns of a joined table.
        if let Some(joins) = self.schema.joins.as_ref().filter(|_| groups.len() > 1) {
            let sql = |key: &GroupKey<'_>| match key {
                GroupKey::Column(field) | GroupKey::Filtered(field) => {
                    self.schema.columns[*field].as_str()
                }
                _ => "",
            };
            for (pk, prefix) in joins.primary_keys() {
                if groups.iter().any(|key| sql(key) == pk) {
                    groups.retain(|key| {
                        let sql = sql(key);
                        sql == pk || !sql.starts_with(&prefix) || having.contains(key)
                    });
                }
            }
        }
        // Django compares the constructor arguments of two expressions, not
        // their SQL. Lower("name") and Lower(F("name")) are different keys.
        if groups.iter().any(|key| self.ambiguous(key)) {
            return Ok(false);
        }
        // A wrapper can have the same SQL as another key. Django renders it once.
        if groups.iter().enumerate().any(|(i, key)| {
            matches!(key, GroupKey::Expression(expr) if expr.wrapped.is_some())
                && groups[..i]
                    .iter()
                    .chain(&groups[i + 1..])
                    .any(|other| other.sql(self.schema) == key.sql(self.schema))
        }) {
            return Ok(false);
        }
        let mut written = Vec::new();
        for (i, key) in groups.into_iter().enumerate() {
            let position = self.columns.iter().rposition(|c| {
                (c.aliased || self.named)
                    && !self.unwraps(c.field)
                    && self.group_key(c.field) == Some(key)
            });
            // Django writes equal SQL only one time.
            if let (None, GroupKey::Column(field) | GroupKey::Filtered(field)) = (position, key) {
                let column = &self.schema.columns[field];
                if written.contains(&column) {
                    continue;
                }
                written.push(column);
            }
            self.sql.push_str(if i == 0 { " GROUP BY " } else { ", " });
            if let Some(position) = position {
                write!(self.sql, "{}", position + 1).unwrap();
            } else {
                match key {
                    GroupKey::Column(field) | GroupKey::Filtered(field) => {
                        self.sql.push_str(&self.schema.columns[field])
                    }
                    // A key from ORDER BY has the resolved text. Django does not
                    // see that it is equal to the same key from values().
                    GroupKey::Expression(expr)
                        if expr.changes_when_resolved()
                            && (having.contains(&key)
                                || order.iter().any(|o| self.group_key(o.field) == Some(key))) =>
                    {
                        return Ok(false);
                    }
                    GroupKey::Expression(expr) => {
                        // Django does not resolve a key of a subquery again.
                        self.sql.push_str(&expr.sql);
                        expr.bind(self.integers, &mut self.params)?;
                    }
                    GroupKey::Exists(filter, exclusion) => {
                        let Some(joins) = &self.schema.joins else {
                            return Ok(false);
                        };
                        let mut group = Statement::default();
                        match joins.render_exists(self.schema, &mut group, 0, exclusion, true) {
                            Some(Clause::Terms(_)) => {
                                self.sql.push_str(&group.sql);
                                for (_, bind) in group.binds {
                                    self.params.push(filter.bind(bind, self.integers)?);
                                }
                            }
                            Some(Clause::Constant(value)) => {
                                self.sql.push_str("%s");
                                self.params.push(
                                    PyBool::new(self.integers.py(), value).to_owned().into_any(),
                                );
                            }
                            _ => return Ok(false),
                        }
                    }
                }
            }
        }
        Ok(true)
    }

    /// The SQL of a key that has no parameters.
    fn fixed_sql(&self, field: usize) -> Option<&'a str> {
        let Some(item) = self.annotations.get(field) else {
            return Some(&self.schema.columns[field]);
        };
        let source = item.source.as_ref().filter(|_| item.function.is_none())?;
        (source.parameters() == 0).then(|| source.resolved_sql())
    }

    fn ordering(
        &mut self,
        select: &Select,
        order: &[Order],
        reverse: bool,
        subquery: bool,
    ) -> PyResult<bool> {
        let mut seen: Vec<(usize, Option<usize>)> = Vec::new();
        let mut texts: Vec<&str> = Vec::new();
        let mut first = true;
        for key in order {
            let position = self
                .columns
                .iter()
                .position(|col| col.aliased && Some(col.name) == key.name.as_deref())
                .or_else(|| {
                    // Django gives the names col1, col2 and so on to the other columns.
                    let name = key.name.as_deref().filter(|_| select.operand || subquery)?;
                    let index = implicit_position(name, self.columns.len())?;
                    let mut unnamed = self.columns.iter().enumerate().filter(|(_, c)| !c.aliased);
                    Some(unnamed.nth(index)?.0)
                })
                .map(|index| select.order_position(self.schema, key, index));
            if seen.contains(&(key.field, position)) {
                continue;
            }
            if !key.has_field() {
                // Django compares this expression with the selected ones, and
                // removes a second key that has the same SQL.
                let sql = key.expression().map_or(RANDOM, |expr| expr.sql.as_str());
                let selected = self
                    .annotations
                    .items
                    .iter()
                    .filter_map(|a| a.source.as_ref());
                if texts.contains(&sql) || selected.into_iter().any(|source| source.sql == sql) {
                    return Ok(false);
                }
                self.sql.push_str(if first { " ORDER BY " } else { ", " });
                first = false;
                texts.push(sql);
                self.sql.push_str(sql);
                if let Some(expr) = key.expression() {
                    expr.bind(self.integers, &mut self.params)?;
                }
                key.direction(reverse, &mut self.sql);
                continue;
            }
            // Django removes a second key that has the same SQL.
            if position.is_none()
                && let Some(sql) = self.fixed_sql(key.field)
                && seen.iter().any(|&(field, position)| {
                    position.is_none() && self.fixed_sql(field) == Some(sql)
                })
            {
                continue;
            }
            let function = |field| {
                let source = self.annotations.get(field)?.source.as_ref()?;
                source.is_function().then_some(source)
            };
            if position.is_none()
                && let Some(expr) = function(key.field)
                && seen.iter().any(|&(field, position)| {
                    position.is_none() && function(field).is_some_and(|other| !other.differs(expr))
                })
            {
                return Ok(false);
            }
            self.sql.push_str(if first { " ORDER BY " } else { ", " });
            first = false;
            seen.push((key.field, position));
            if let Some(position) = position {
                write!(self.sql, "{}", position + 1).unwrap();
            } else {
                self.expression(key.field, !key.is_name())?;
            }
            key.direction(reverse, &mut self.sql);
        }
        Ok(true)
    }
}

pub(super) fn compile<'py>(
    schema: &Schema,
    select: &Select,
    annotations: &Annotations,
    filters: &[&Filter],
    comparisons: &[&Comparison],
    terminal: Terminal<'_>,
    integers: &Bound<'py, PyTuple>,
) -> PyResult<Option<(String, Bound<'py, PyTuple>)>> {
    if annotations.groups.as_ref().is_some_and(|g| g.is_empty())
        && select
            .orders(schema, terminal)
            .is_some_and(|order| !order.is_empty())
        && !select.explicit_ordering()
    {
        return Ok(None);
    }
    if (select.distinct_on() || select.loaded.is_some()) && annotations.groups.is_some() {
        return Ok(None);
    }
    let Some(order) = select.orders(schema, terminal) else {
        return Ok(None);
    };
    // SQLCompiler resolves a grouped query's default ordering before it
    // suppresses the clause. The joins stay, and so do the hidden columns of
    // DISTINCT, which affect the group keys.
    let suppressed = annotations.groups.is_some()
        && !select.explicit_ordering()
        && (terminal == Terminal::All
            || (select.is_sliced()
                && matches!(
                    terminal,
                    Terminal::Count | Terminal::Get | Terminal::Summary(_)
                )));
    let implicit_order = suppressed && select.distinct.is_some();
    let expand = |order| {
        let joins = schema.joins.as_ref()?;
        joins.expand_order(select, order)
    };
    let default = &schema.ordering[..];
    let expanded_default = suppressed.then(|| expand(default)).flatten();
    let default = expanded_default.as_deref().unwrap_or(default);
    let expanded = expand(order);
    let order = if implicit_order {
        default
    } else {
        expanded.as_deref().unwrap_or(order)
    };
    if select.is_empty() && !select.keep_empty {
        return Ok(Some((String::new(), PyTuple::empty(integers.py()))));
    }

    let summary = match terminal {
        Terminal::Summary(summary) => Some(summary),
        _ => None,
    };
    let subquery = summary.is_some_and(|s| s.nested)
        || terminal == Terminal::Count
            && (annotations.groups.is_some() || select.is_sliced() || select.distinct.is_some());
    let mut columns = annotations.output(schema, select);
    if terminal == Terminal::Exists {
        if select.keep_columns(terminal) {
            // Query.exists() replaces any existing projection named "a".
            columns.retain(|c| !c.aliased || c.name != "a");
        } else {
            columns.clear();
        }
    } else if subquery && select.distinct.is_none() {
        let used = |field| {
            annotations.get(field).is_some_and(Annotation::group_key)
                || summary.is_some_and(|s| s.refers_to(field))
        };
        let selected_expression = summary.is_some_and(|s| !s.columns.is_empty())
            || columns.iter().any(|column| used(column.field));
        columns.retain(|column| {
            if column.field >= ALIAS {
                return used(column.field);
            }
            select.projection.is_some()
                || (!selected_expression && column.field == schema.pk_order.field)
        });
    }
    if let Some(summary) = summary.filter(|s| s.nested) {
        if columns.is_empty() && select.projection.is_some() && !summary.columns.is_empty() {
            // Django loses the operands of a values() list that selects no other column.
            return Ok(None);
        }
        columns.extend(summary.columns.iter().map(|(name, field)| Output {
            field: *field,
            name,
            aliased: true,
        }));
    }
    if select.distinct.as_ref().is_some_and(|fields| {
        fields.iter().any(|&field| {
            annotations.get(field).is_some() && !columns.iter().any(|c| c.field == field)
        })
    }) {
        // values() and exists() can hide a referenced annotation. Let Django
        // handle its field-resolution error before sending a statement.
        return Ok(None);
    }
    if order.iter().any(|key| {
        annotations.get(key.field).is_some_and(|a| {
            a.function.is_none() && a.source.as_ref().is_some_and(|s| s.literal_only())
        }) && !columns.iter().any(|c| Some(c.name) == key.name.as_deref())
    }) {
        // Django adds an explicit type cast to an unselected ordered Value.
        return Ok(None);
    }

    let mut compiler = Compiler {
        schema,
        annotations,
        columns,
        integers,
        named: subquery || select.operand,
        sql: String::with_capacity(schema.all.len() + 128),
        params: Vec::new(),
        aliases: Vec::new(),
        alias_params: Vec::new(),
    };
    if subquery {
        compiler.sql.push_str("SELECT ");
        match summary {
            Some(summary) => summary.render(&mut compiler.sql, &mut compiler.params, integers)?,
            None => compiler.sql.push_str("COUNT(*)"),
        }
        compiler.sql.push_str(" FROM (");
    }
    let start = compiler.sql.len();
    let related = schema
        .joins
        .as_deref()
        .filter(|_| select.projection.is_none() && select.keep_columns(terminal));
    let extra = select.extra_order_columns(schema, terminal, order, |field| {
        compiler.columns.iter().any(|column| column.field == field)
    });
    select.select_prefix(schema, &mut compiler.sql);
    compiler.select(
        terminal,
        subquery,
        &related.map_or(Cow::default(), |joins| {
            if select.operand {
                joins.named_related_columns(schema.width()).into()
            } else {
                select.related_columns(joins).into()
            }
        }),
        &extra,
    )?;
    if let Some(joins) = &schema.joins {
        let predicates: Vec<_> = filters.iter().map(|f| &f.predicate).collect();
        if joins
            .append(
                &mut compiler.sql,
                select,
                &predicates,
                if suppressed { default } else { order },
                terminal,
            )
            .is_none()
        {
            return Ok(None);
        }
    }
    let aliases = filters
        .iter()
        .fold(0, |fields, filter| fields | filter.alias_fields());
    compiler.filter_aliases(aliases)?;
    let (end, binds) = (compiler.sql.len(), compiler.params.len());
    let clause = if select.is_empty() {
        Some(Clause::Constant(false))
    } else {
        compiler.conditions(filters, comparisons, false)?
    };
    match clause {
        None => return Ok(None),
        Some(Clause::Constant(false)) => {
            compiler.sql.truncate(end);
            compiler.params.truncate(binds);
            if !select.no_rows(&mut compiler.sql) {
                return Ok(Some((String::new(), PyTuple::empty(integers.py()))));
            }
        }
        _ => (),
    }
    let has_having = annotations.groups.is_some()
        && (comparisons.iter().any(|test| test.having)
            || filters.iter().any(|filter| filter.has_having()));
    let having = if has_having {
        compiler.having_keys(filters, comparisons)
    } else {
        Vec::new()
    };
    if !compiler.group_by(select, order, &having, subquery)? {
        return Ok(None);
    }
    if let Some(joins) = related
        && annotations.groups.is_some()
    {
        compiler.sql.push_str(&joins.related_groups);
    }
    if has_having {
        match compiler.conditions(filters, comparisons, true)? {
            None => return Ok(None),
            Some(Clause::Constant(false)) => {
                return Ok(Some((String::new(), PyTuple::empty(integers.py()))));
            }
            _ => (),
        }
    }
    if !implicit_order
        && !compiler.ordering(
            select,
            order,
            select.reversed ^ (terminal == Terminal::Last),
            subquery,
        )?
    {
        return Ok(None);
    }
    limits(select, terminal, &mut compiler.sql);
    if subquery {
        if !extra.is_empty() {
            let names = compiler.columns.iter().map(|c| c.aliased.then_some(c.name));
            hide_order_columns(&mut compiler.sql, start, names);
        }
        compiler.sql.push_str(") subquery");
    }
    Ok(Some((
        compiler.sql,
        PyTuple::new(integers.py(), compiler.params)?,
    )))
}
