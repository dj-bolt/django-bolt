//! A single-column, uncorrelated QuerySet used by an exact or IN lookup.
//! Only a validated plan can construct this operand. Keep its parameter
//! references separate so the execution-time adapters also bind inner values.

use std::sync::Arc;

use pyo3::exceptions::PyIndexError;
use pyo3::prelude::*;
use pyo3::types::PyTuple;

use super::super::plan::Op;
use super::{Query, Step, Terminal, sql};

#[pyclass(frozen, name = "_OrmSubquery", module = "django_bolt._core")]
pub(in crate::orm) struct Subquery {
    filters: Vec<Arc<Step>>,
    snapshot: Py<PyAny>,
    pub(in crate::orm) operator: Op,
    pub(in crate::orm) statement: Arc<sql::Statement>,
}

impl Subquery {
    pub(super) fn new(plan: &Query, snapshot: Py<PyAny>, membership: bool) -> Option<Self> {
        if plan.select.annotations.is_some()
            || plan.select.distinct.is_some()
            || plan.combined().is_some()
        {
            return None;
        }
        let mut select = plan.select.clone();
        let operator = if membership {
            if !select.is_sliced() {
                select.reset_ordering(false);
            }
            Op::In
        } else {
            // A bad limit is a construction-time ValueError in Django.
            if select.high?.checked_sub(select.low)? != 1 {
                return None;
            }
            Op::Eq
        };
        if let Some(projection) = &select.projection {
            if projection.fields.len() != 1 {
                return None;
            }
        } else {
            select.project(&plan.schema, vec!["pk".into()])?;
        }
        let predicates: Vec<_> = plan.filters().map(|filter| &filter.predicate).collect();
        let statement = sql::compile(&plan.schema, &select, &predicates, Terminal::All)?;
        // Statement.binds numbers only filters. Keep direct references so a
        // long chain doesn't need a scan through all steps for each value.
        let filters = plan
            .steps
            .iter()
            .filter(|step| matches!(step.as_ref(), Step::Filter(..)))
            .cloned()
            .collect();
        Some(Self {
            filters,
            snapshot,
            operator,
            statement: Arc::new(statement),
        })
    }

    pub(in crate::orm) fn bind<'py>(
        &self,
        index: usize,
        integers: &Bound<'py, PyTuple>,
    ) -> PyResult<Bound<'py, PyAny>> {
        let &(filter, item) = self
            .statement
            .binds
            .get(index)
            .ok_or_else(|| PyIndexError::new_err("Invalid subquery parameter"))?;
        match self.filters.get(filter).map(Arc::as_ref) {
            Some(Step::Filter(filter, _)) => filter.bind(item, integers),
            _ => Err(PyIndexError::new_err("Invalid subquery filter")),
        }
    }

    pub(in crate::orm) fn replay<'py>(&self, py: Python<'py>) -> PyResult<Bound<'py, PyAny>> {
        // Resolve a fresh clone without touching the original QuerySet.
        self.snapshot.bind(py).call_method0("all")
    }
}
