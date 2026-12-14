//! Build and evaluate Django ORM reads.

use pyo3::prelude::*;

mod annotated_sql;
mod annotations;
mod expressions;
mod guard;
mod joins;
mod plan;
mod predicate;
mod query;
mod rows;
mod sql;
mod value;

pub(super) fn register(m: &Bound<'_, PyModule>) -> PyResult<()> {
    guard::register(m)?;
    query::register(m)?;
    rows::register(m)
}
