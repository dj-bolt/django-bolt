//! PostgreSQL set operators. A combined plan keeps the input queries intact:
//! the outer ORDER BY and limits are independent of each operand's slice.

use std::fmt::Write;
use std::sync::Arc;

use pyo3::prelude::*;
use pyo3::types::{PyList, PyTuple};

use super::{Query, Select, Step, Terminal, sql};

#[derive(Clone, Copy, PartialEq, Eq)]
enum Operator {
    Union,
    Intersection,
    Difference,
}

pub(super) struct Combined {
    operator: Operator,
    all: bool,
    parts: Vec<Query>,
    // Bound the total statement size, even for q.union(q).union(...).
    leaves: usize,
}

impl Query {
    pub(super) fn combined(&self) -> Option<&Combined> {
        match self.steps.first().map(Arc::as_ref) {
            Some(Step::Combine(combined)) => Some(combined),
            _ => None,
        }
    }

    pub(super) fn combine(
        &self,
        py: Python<'_>,
        operation: &str,
        others: Vec<Py<Query>>,
        all: bool,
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
        let mut parts = Vec::with_capacity(others.len() + 1);
        let mut leaves = 0;
        for part in std::iter::once(self).chain(others.iter().map(|q| q.bind(py).get())) {
            if !Arc::ptr_eq(&self.schema, &part.schema)
                || part.select.annotations.is_some()
                || part.select.distinct.is_some()
                || part.select.loaded.is_some()
                || part
                    .steps
                    .iter()
                    .any(|step| matches!(&**step, Step::Related(_)))
            {
                return None;
            }
            leaves += part.combined().map_or(1, |combined| combined.leaves);
            if leaves > 64 {
                return None;
            }
            parts.push(part.clone());
        }
        let mut select = self.select.clone();
        select.low = 0;
        select.high = None;
        select.reset_ordering(self.schema.features.propagate_combined_ordering);
        Some(Self {
            schema: self.schema.clone(),
            select,
            steps: vec![Arc::new(Step::Combine(Combined {
                operator,
                all,
                parts,
                leaves,
            }))],
        })
    }
}

impl Combined {
    pub(super) fn replay(&self, ops: &Bound<'_, PyList>) -> PyResult<()> {
        let operation = match self.operator {
            Operator::Union => "union",
            Operator::Intersection => "intersection",
            Operator::Difference => "difference",
        };
        ops.append(("combine", (operation, self.all, self.parts.clone()), ()))
    }

    pub(super) fn lookups(&self, dest: &mut Vec<(usize, &'static str)>) {
        for part in &self.parts {
            if let Some(combined) = part.combined() {
                combined.lookups(dest);
            } else {
                for filter in part.filters() {
                    dest.extend_from_slice(filter.lookups());
                }
            }
        }
    }

    fn connector(&self) -> &'static str {
        match self.operator {
            Operator::Union if self.all => " UNION ALL ",
            Operator::Union => " UNION ",
            Operator::Intersection => " INTERSECT ",
            Operator::Difference => " EXCEPT ",
        }
    }

    fn ordering(&self, query: &Query, select: &mut Select, terminal: Terminal) -> Option<String> {
        let order = query.select.orders(&query.schema, terminal)?;
        let reverse = select.reversed ^ (terminal == Terminal::Last);
        let mut sql = String::new();
        let mut seen = Vec::new();
        for key in order {
            // On 5.2 and 6.0 a sliced count projects only the primary key.
            // Let Django report an ordering it cannot add to that projection.
            if terminal == Terminal::Count
                && !query.schema.features.propagate_combined_ordering
                && select.projection.is_none()
                && key.field != query.schema.pk_order.field
            {
                return None;
            }
            // PostgreSQL only accepts output columns after a set operator.
            // Django adds hidden ORDER BY columns to every operand unless
            // one already has its own projection (then Django raises).
            let position =
                if let Some(projection) = &mut select.projection
                    && !projection.fields.is_empty()
                {
                    if let Some(i) = projection
                        .fields
                        .iter()
                        .position(|&field| field == key.field)
                    {
                        i
                    } else {
                        if self.parts.iter().any(|part| {
                            part.select.projection.is_some() || part.combined().is_some()
                        }) {
                            return None;
                        }
                        let p = Arc::make_mut(projection);
                        let i = p.fields.len();
                        p.fields.push(key.field);
                        p.names.push(format!("__orderbycol{}", i + 1));
                        i
                    }
                } else if key.field < query.schema.width() {
                    key.field
                } else {
                    return None;
                };
            if seen.contains(&position) {
                continue;
            }
            sql.push_str(if seen.is_empty() { " ORDER BY " } else { ", " });
            let direction = if key.descending ^ reverse {
                "DESC"
            } else {
                "ASC"
            };
            write!(sql, "{} {direction}", position + 1).unwrap();
            seen.push(position);
        }
        Some(sql)
    }

    pub(super) fn statement<'py>(
        &self,
        query: &Query,
        terminal: Terminal<'_>,
        integers: &Bound<'py, PyTuple>,
    ) -> PyResult<Option<(String, Bound<'py, PyTuple>)>> {
        self.render(query, terminal, integers, terminal == Terminal::Exists)
    }

    fn render<'py>(
        &self,
        query: &Query,
        terminal: Terminal<'_>,
        integers: &Bound<'py, PyTuple>,
        exists: bool,
    ) -> PyResult<Option<(String, Bound<'py, PyTuple>)>> {
        if matches!(terminal, Terminal::Summary(_)) {
            return Ok(None);
        }
        let py = integers.py();
        let mut select = query.select.clone();
        let empty = || Ok(Some((String::new(), PyTuple::empty(py))));
        if select.high == Some(select.low) {
            return empty();
        }
        let ordering = if exists { Terminal::Exists } else { terminal };
        let Some(order) = self.ordering(query, &mut select, ordering) else {
            return Ok(None);
        };
        let mut sql = String::new();
        let mut params = Vec::new();
        let mut count = 0;
        let width = |s: &Select| s.projection.as_ref().map_or(0, |p| p.fields.len());
        // Query.exists(limit=False) recurses only into UNION operands.
        // INTERSECT and EXCEPT still compare their original columns.
        let project_one = exists && self.operator == Operator::Union;
        for (i, part) in self.parts.iter().enumerate() {
            let mut part = part.clone();
            if project_one {
                // Each arm clears even a sliced ORDER BY. Keeping it would
                // introduce joins that can multiply rows before an OFFSET.
                part.select.reset_ordering(false);
            } else if query.schema.features.propagate_combined_ordering && !part.select.is_sliced()
            {
                // Django 6.1 clears explicit ordering on unsliced right operands.
                // A later order_by() on the result also clears the left operand.
                let clear_default = exists
                    || !select.is_sliced() && matches!(terminal, Terminal::Count | Terminal::Get);
                if i > 0 || select.explicit_ordering() || clear_default {
                    let keep_default = !clear_default
                        && !part
                            .steps
                            .iter()
                            .any(|s| matches!(&**s, Step::Order(keys) if keys.bind(py).is_empty()));
                    part.select.reset_ordering(keep_default);
                }
            }
            // Django applies values() to operands without their own projection.
            // exists() clears the outer selection before compiling the parts.
            if !exists {
                if part.select.projection.is_none() {
                    part.select.projection.clone_from(&select.projection);
                } else if width(&part.select) != width(&select) {
                    return Ok(None);
                }
            }
            let body = if project_one && let Some(nested) = part.combined() {
                nested.render(&part, Terminal::All, integers, true)?
            } else {
                part.statement(Terminal::All, integers)?
            };
            let Some((statement, binds)) = body else {
                return Ok(None);
            };
            if statement.is_empty() {
                // An empty first operand is decisive for EXCEPT. Any empty
                // operand makes an intersection empty.
                if self.operator == Operator::Intersection
                    || self.operator == Operator::Difference && i == 0
                {
                    return empty();
                }
                continue;
            }
            if count != 0 {
                sql.push_str(self.connector());
            }
            sql.push('(');
            if project_one && part.combined().is_none() {
                // Query.exists() projects a constant in each UNION operand.
                // This changes the cardinality before applying an OFFSET.
                write!(sql, "SELECT 1 FROM ({statement}) occupied").unwrap();
            } else {
                sql.push_str(&statement);
            }
            sql.push(')');
            count += 1;
            params.extend(binds.iter());
        }
        if count == 0 {
            return empty();
        }
        if count == 1
            && self.operator == Operator::Union
            && (select.is_sliced()
                || matches!(
                    terminal,
                    Terminal::First | Terminal::Last | Terminal::Get | Terminal::Exists
                ))
        {
            // Only a sliced UNION retains a second empty operand in Django.
            // For other operators leave the single component untouched,
            // including PostgreSQL's validation of conflicting inner limits.
            let modifier = if self.all { "" } else { "DISTINCT " };
            sql = format!("SELECT {modifier}* FROM {sql} remaining");
        }
        sql.push_str(&order);
        sql::limits(&select, terminal, &mut sql);
        if terminal == Terminal::Count {
            sql = format!("SELECT COUNT(*) FROM ({sql}) subquery");
        }
        Ok(Some((sql, PyTuple::new(py, params)?)))
    }
}
