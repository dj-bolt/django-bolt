//! PostgreSQL SELECT with annotations. Emit parameters as each clause is
//! rendered. An alias expanded in ORDER BY or HAVING binds its values again.

use super::annotations::{Annotations, Comparison, Output, Right};
use super::plan::{Order, Predicate, Schema, Select, Terminal};
use super::predicate::Filter;
use super::sql::{Clause, Statement, conjunction, limits};
use pyo3::prelude::*;
use pyo3::types::PyTuple;
use std::fmt::Write;

struct Compiler<'a, 'py> {
    schema: &'a Schema,
    annotations: &'a Annotations,
    columns: Vec<Output<'a>>,
    sql: String,
    params: Vec<Bound<'py, PyAny>>,
    integers: &'a Bound<'py, PyTuple>,
}

impl<'a, 'py> Compiler<'a, 'py> {
    fn expression(&mut self, field: usize, selected: bool) -> PyResult<()> {
        if let Some(item) = self.annotations.get(field) {
            item.render(&mut self.sql, self.integers, &mut self.params, selected)?;
        } else {
            self.sql.push_str(&self.schema.columns[field]);
        }
        Ok(())
    }

    fn select(&mut self, terminal: Terminal, subquery: bool, related: &str) -> PyResult<()> {
        self.sql.push_str("SELECT ");
        match terminal {
            Terminal::Exists => {
                self.sql.push_str(r#"%s AS "a""#);
                self.params.push(self.integers.get_item(1)?.call1((1,))?);
            }
            Terminal::Count if !subquery => self.sql.push_str(r#"COUNT(*) AS "__count""#),
            _ => {
                for i in 0..self.columns.len() {
                    if i > 0 {
                        self.sql.push_str(", ");
                    }
                    self.expression(self.columns[i].field, true)?;
                    let column = &self.columns[i];
                    if column.aliased {
                        write!(self.sql, r#" AS "{}""#, column.name).unwrap();
                    } else if subquery {
                        write!(self.sql, r#" AS "col{}""#, i + 1).unwrap();
                    }
                }
            }
        }
        self.sql.push_str(related);
        write!(self.sql, " FROM {}", self.schema.table).unwrap();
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
                if expr.field.is_some() {
                    write!(self.sql, "({})", expr.sql).unwrap();
                } else {
                    self.sql.push_str(&expr.sql);
                }
                expr.bind(self.integers, &mut self.params)?;
            }
        }
        Ok(())
    }

    fn conditions(
        &mut self,
        filters: &[&Filter],
        predicates: &[&Predicate],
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
            let end = if having {
                0
            } else {
                test.map_or(filters.len(), |item| item.after)
            };
            if end > cursor {
                let mut chunk = Statement::default();
                match conjunction(self.schema, &predicates[cursor..end], &mut chunk, true) {
                    None => return Ok(None),
                    Some(Clause::Constant(false)) => return Ok(Some(Clause::Constant(false))),
                    Some(Clause::Terms(n)) => {
                        self.sql.push_str(if terms == 0 { prefix } else { " AND " });
                        self.sql.push_str(&chunk.sql);
                        for (filter, value) in chunk.binds {
                            self.params
                                .push(filters[cursor + filter].bind(value, self.integers)?);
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

    fn group_key(&self, field: usize) -> Option<usize> {
        match self.annotations.get(field) {
            None => Some(field),
            Some(a) if a.group_key() => Some(a.source.as_ref()?.field.unwrap_or(field)),
            _ => None,
        }
    }

    fn group_by(&mut self, order: &[Order]) -> PyResult<()> {
        let Some(minimal) = &self.annotations.groups else {
            return Ok(());
        };
        let mut groups = Vec::new();
        // Django starts with the retained grouping and adds selected and
        // explicitly ordered expressions, even when the latter are hidden.
        for field in minimal
            .iter()
            .copied()
            .chain(self.columns.iter().map(|c| c.field))
            .chain(order.iter().map(|key| key.field))
        {
            if let Some(key) = self.group_key(field)
                && !groups.contains(&key)
            {
                groups.push(key);
            }
        }
        // A managed table's primary key determines its other columns.
        let pk = self.schema.pk_order.field;
        if groups.contains(&pk) {
            groups.retain(|&field| field == pk || field >= self.schema.width());
        }
        for (i, key) in groups.into_iter().enumerate() {
            self.sql.push_str(if i == 0 { " GROUP BY " } else { ", " });
            let position = self
                .columns
                .iter()
                .rposition(|c| c.aliased && self.group_key(c.field) == Some(key));
            if let Some(position) = position {
                write!(self.sql, "{}", position + 1).unwrap();
            } else {
                self.expression(key, false)?;
            }
        }
        Ok(())
    }

    fn ordering(&mut self, order: &[Order], reverse: bool) -> PyResult<()> {
        let mut seen = Vec::new();
        for key in order {
            let position = self
                .columns
                .iter()
                .position(|col| col.aliased && col.name == key.name);
            if seen.contains(&(key.field, position)) {
                continue;
            }
            self.sql
                .push_str(if seen.is_empty() { " ORDER BY " } else { ", " });
            seen.push((key.field, position));
            if let Some(position) = position {
                write!(self.sql, "{}", position + 1).unwrap();
            } else {
                self.expression(key.field, false)?;
            }
            self.sql.push_str(if key.descending ^ reverse {
                " DESC"
            } else {
                " ASC"
            });
        }
        Ok(())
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
        && (terminal == Terminal::Count
            || select
                .orders(schema, Terminal::All)
                .is_some_and(|order| !order.is_empty())
                && !select.explicit_ordering())
    {
        return Ok(None);
    }
    if matches!(terminal, Terminal::Summary(_)) {
        return Ok(None);
    }
    let Some(order) = select.orders(schema, terminal) else {
        return Ok(None);
    };
    let expanded = schema
        .joins
        .as_ref()
        .and_then(|joins| joins.expand_order(select, order));
    let order = expanded.as_deref().unwrap_or(order);
    let predicates: Vec<_> = filters.iter().map(|f| &f.predicate).collect();
    if select.high == Some(select.low) {
        return Ok(Some((String::new(), PyTuple::empty(integers.py()))));
    }

    let subquery =
        terminal == Terminal::Count && (annotations.groups.is_some() || select.is_sliced());
    let mut columns = annotations.output(schema, select.projection.as_deref());
    if terminal == Terminal::Exists {
        columns.clear();
    } else if subquery {
        let selected_expression = columns.iter().any(|column| {
            annotations
                .get(column.field)
                .is_some_and(|a| a.function.is_none())
        });
        columns.retain(|column| {
            if let Some(item) = annotations.get(column.field) {
                return item.function.is_none();
            }
            select.projection.is_some()
                || (!selected_expression && column.field == schema.pk_order.field)
        });
    }
    if order.iter().any(|key| {
        annotations.get(key.field).is_some_and(|a| {
            a.function.is_none() && a.source.as_ref().is_some_and(|s| s.literal_only())
        }) && !columns.iter().any(|c| c.name == key.name)
    }) {
        // Django adds an explicit type cast to an unselected ordered Value.
        return Ok(None);
    }

    let mut compiler = Compiler {
        schema,
        annotations,
        columns,
        integers,
        sql: String::with_capacity(schema.all.len() + 128),
        params: Vec::new(),
    };
    if subquery {
        compiler.sql.push_str("SELECT COUNT(*) FROM (");
    }
    let related = schema.joins.as_deref().filter(|_| {
        select.projection.is_none() && !matches!(terminal, Terminal::Count | Terminal::Exists)
    });
    compiler.select(
        terminal,
        subquery,
        related.map_or("", |j| &j.related_columns),
    )?;
    if let Some(joins) = &schema.joins
        && joins
            .append(&mut compiler.sql, select, &predicates, order, terminal)
            .is_none()
    {
        return Ok(None);
    }
    match compiler.conditions(filters, &predicates, comparisons, false)? {
        None => return Ok(None),
        Some(Clause::Constant(false)) => {
            return Ok(Some((String::new(), PyTuple::empty(integers.py()))));
        }
        _ => (),
    }
    compiler.group_by(order)?;
    if let Some(joins) = related
        && annotations.groups.is_some()
    {
        compiler.sql.push_str(&joins.related_groups);
    }
    compiler.conditions(&[], &[], comparisons, true)?;
    compiler.ordering(order, select.reversed ^ (terminal == Terminal::Last))?;
    limits(select, terminal, &mut compiler.sql);
    if subquery {
        compiler.sql.push_str(") subquery");
    }
    Ok(Some((
        compiler.sql,
        PyTuple::new(integers.py(), compiler.params)?,
    )))
}
