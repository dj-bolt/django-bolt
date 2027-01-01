//! SELECT expressions owned by the application are worker-only. A preview
//! without those nodes proves we can emit the surrounding SQL before entering
//! any application hook. No preview metadata or warning escapes.

use super::*;
use pyo3::types::PyBool;

impl<'py> Compiler<'py> {
    pub(super) fn worker_select(&self, with_aliases: bool) -> Result<Sql<'py>> {
        let py = self.py;
        let Some(plan) = self.query.getattr_opt(intern!(py, "_bolt_projections"))? else {
            return self.select_at(with_aliases, true);
        };
        let preview = Self {
            // Validate the *whole* statement even with an empty WHERE or
            // HAVING. Only the real pass may elide the statement after
            // evaluating the application's SELECT expressions.
            elide_empty: false,
            extensions: false,
            depth: 1,
            query: self.clone_query(&plan.getattr(intern!(py, "preview"))?)?,
            ..self.clone()
        };
        let aggregate = self.kind(&self.compiler)? == "SQLAggregateCompiler";
        let warnings = self.json_none_warnings.get();
        let checked = if aggregate {
            preview.summary()
        } else {
            preview.select_at(with_aliases, true)
        };
        self.json_none_warnings.set(warnings);
        // Placeholder values can make an expression empty or invalid. They
        // cannot determine which hook or error should be observed first.
        if checked.is_err() {
            return Err(Error::Unsupported);
        }
        let worker = self.with_expressions(&plan)?;
        let result = if aggregate {
            worker.summary()
        } else {
            worker.render_select(with_aliases)
        };
        self.worker_result(&plan, result)
    }

    fn worker_result(
        &self,
        plan: &Bound<'py, PyAny>,
        result: Result<Sql<'py>>,
    ) -> Result<Sql<'py>> {
        // A decline runs the original compiler. Never do that after an
        // application callback, which can issue SQL or mutate the query.
        if matches!(result, Err(Error::Unsupported | Error::Full))
            && plan.getattr(intern!(self.py, "entered"))?.is_truthy()?
        {
            if matches!(result, Err(Error::Full)) {
                let class = self
                    .kinds
                    .get_item("FullResultSet")?
                    .ok_or(Error::Unsupported)?;
                return Err(PyErr::from_value(class.call0()?).into());
            }
            return self.django_error(
                "NotSupportedError",
                "A SELECT hook introduced an unsupported SQL expression. Repeating the hook is unsafe.",
            );
        }
        result
    }

    fn with_expressions(&self, plan: &Bound<'py, PyAny>) -> Result<Self> {
        // Only this compilation sees the application's expression classes.
        let kinds = self.kinds.copy()?;
        plan.call_method1(intern!(self.py, "register"), (&kinds,))?;
        Ok(Self {
            kinds,
            projections: Some(plan.clone()),
            ..self.clone()
        })
    }

    fn render_select(mut self, with_aliases: bool) -> Result<Sql<'py>> {
        let py = self.py;
        let plan = self.projections.as_ref().ok_or(Error::Unsupported)?;
        if !plan.getattr(intern!(py, "kinds"))?.is_truthy()? {
            return self.select_at(with_aliases, true);
        }
        // Django runs SELECT hooks before resolving ORDER BY, joins, WHERE
        // and limits. A hook may change any of them on compiler.query. Use
        // the live query only after preflight, restoring its counts on both
        // success and error, as SQLCompiler.as_sql does.
        self.query = self.compiler.getattr(intern!(py, "query"))?;
        let counts = self.query.getattr(intern!(py, "alias_refcount"))?;
        let before = counts.cast_exact::<PyDict>()?.copy()?;
        let result = self.select_at(with_aliases, true);
        self.query
            .call_method1(intern!(py, "reset_refcounts"), (before,))?;
        // The caller chose the execution connection and transaction mode
        // before rendering. A late lock cannot run on a borrowed wrapper.
        if result.is_ok()
            && (!self.query.is(&self.compiler.getattr(intern!(py, "query"))?)
                || self
                    .query
                    .getattr(intern!(py, "select_for_update"))?
                    .is_truthy()?
                || self.query.getattr(intern!(py, "combinator"))?.is_truthy()?)
        {
            return Err(Error::Unsupported);
        }
        result
    }

    pub(super) fn worker_inner(&self, child: Self, plan: &Bound<'py, PyAny>) -> Result<Sql<'py>> {
        // Summary preflight already checked this inner SELECT. Its hooks see
        // their own compiler and selection metadata, separate from the outer
        // aggregate's column count.
        let mut inner = child.with_expressions(plan)?;
        inner.extensions = true;
        inner.depth = 0;
        inner.compiler =
            plan.call_method1(intern!(self.py, "inner_compiler"), (&self.compiler,))?;
        self.worker_result(plan, inner.render_select(true))
    }

    pub(super) fn user_expression(&self, expr: &Bound<'py, PyAny>) -> Result<Sql<'py>> {
        let py = self.py;
        let plan = self.projections.as_ref().ok_or(Error::Unsupported)?;
        let result = plan.call_method1(intern!(py, "render"), (&self.compiler, expr))?;
        if let Ok(value) = result.cast_exact::<PyBool>() {
            return Err(if value.is_true() {
                Error::Full
            } else {
                Error::Empty
            });
        }
        let (text, params) = result.extract()?;
        Ok(Sql { text, params })
    }

    pub(super) fn user_format(&self, expr: &Bound<'py, PyAny>) -> Result<Sql<'py>> {
        let py = self.py;
        let plan = self.projections.as_ref().ok_or(Error::Unsupported)?;
        let (text, params) = plan
            .call_method1(intern!(py, "select"), (&self.compiler, expr))?
            .extract()?;
        Ok(Sql { text, params })
    }
}
