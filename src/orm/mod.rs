//! Build and evaluate Django ORM queries.

use pyo3::prelude::*;

mod annotated_sql;
mod annotations;
mod expressions;
mod guard;
mod having;
mod joins;
mod operand;
mod plan;
mod predicate;
mod query;
mod resolved;
mod rows;
mod scope;
mod sql;
mod summary;
mod temporal;
mod value;
mod writes;

pub(super) fn register(m: &Bound<'_, PyModule>) -> PyResult<()> {
    m.add_class::<operand::Snapshot>()?;
    guard::register(m)?;
    query::register(m)?;
    resolved::register(m)?;
    rows::register(m)
}
