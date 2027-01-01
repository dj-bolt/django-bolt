//! PostgreSQL compilation for a resolved Django Query. This is the entry
//! point for queries constructed before the async operation (e.g. inside
//! sync_to_async). It shares Django's field adapters and row metadata, but
//! renders SQL directly, without materializing a second QuerySet.

use pyo3::prelude::*;
use pyo3::pybacked::PyBackedStr;
use pyo3::types::{PyDict, PyList, PyString, PyTuple};
use pyo3::{CastError, CastIntoError, intern};
use std::cell::Cell;
use std::fmt::Write;

mod arrays;
mod combinators;
mod expressions;
mod extensions;
mod functions;
mod grouping;
mod joins;
mod ordering;
mod postgres;
mod predicates;
mod qualify;
mod related;
mod select;
mod templates;
mod temporal;
mod writes;

#[derive(Debug)]
enum Error {
    Unsupported,
    Empty,
    Full,
    Python(PyErr),
}

impl From<PyErr> for Error {
    fn from(err: PyErr) -> Self {
        Self::Python(err)
    }
}

impl From<CastError<'_, '_>> for Error {
    fn from(_: CastError<'_, '_>) -> Self {
        Self::Unsupported
    }
}

impl From<CastIntoError<'_>> for Error {
    fn from(_: CastIntoError<'_>) -> Self {
        Self::Unsupported
    }
}

impl From<std::convert::Infallible> for Error {
    fn from(err: std::convert::Infallible) -> Self {
        match err {}
    }
}

type Result<T> = std::result::Result<T, Error>;

#[derive(Default, Clone)]
struct Sql<'py> {
    text: String,
    params: Vec<Bound<'py, PyAny>>,
}

impl<'py> Sql<'py> {
    fn new(text: impl Into<String>) -> Self {
        Self {
            text: text.into(),
            params: Vec::new(),
        }
    }

    fn append(&mut self, other: Self) {
        self.text.push_str(&other.text);
        // A parameterless projection can take the WHERE bindings directly.
        if self.params.is_empty() {
            self.params = other.params;
        } else {
            self.params.extend(other.params);
        }
    }

    // Selected columns retain their SQL for compiler.select and grouping.
    // Copy their bytes directly into the final statement, skipping the
    // temporary String and Vec that cloning the whole fragment would need.
    fn append_ref(&mut self, other: &Self) {
        self.text.push_str(&other.text);
        self.params.extend_from_slice(&other.params);
    }

    fn wrap(mut self) -> Self {
        self.text.insert(0, '(');
        self.text.push(')');
        self
    }

    fn parameter(value: Bound<'py, PyAny>) -> Self {
        Self {
            text: "%s".to_owned(),
            params: vec![value],
        }
    }

    fn bind(&mut self, value: Bound<'py, PyAny>) {
        self.text.push_str("%s");
        self.params.push(value);
    }

    fn pair(&self, py: Python<'py>) -> PyResult<Bound<'py, PyTuple>> {
        (&self.text, PyTuple::new(py, &self.params)?).into_pyobject(py)
    }
}

// SQL expressions and nested SELECTs can alternate. Count both on one
// budget, including previews, before entering another recursive renderer.
// Never switch the C stack underneath CPython or migrate a connection.
struct RenderFrame<'a>(&'a Cell<usize>);

impl Drop for RenderFrame<'_> {
    fn drop(&mut self) {
        self.0.set(self.0.get() - 1);
    }
}

#[derive(Clone)]
struct Compiler<'py> {
    py: Python<'py>,
    compiler: Bound<'py, PyAny>,
    connection: Bound<'py, PyAny>,
    query: Bound<'py, PyAny>,
    kinds: Bound<'py, PyDict>,
    version: (u8, u8),
    // Only top-level statements install metadata on the execution compiler.
    depth: usize,
    frames: &'py Cell<usize>,
    elide_empty: bool,
    // None forbids row locks on a borrowed wrapper. A loop lease has
    // already run BEGIN. Otherwise ask the real Django connection.
    transaction: Option<bool>,
    resolving_lhs: bool,
    // An extension query runs on the worker holding the real Django compiler.
    extensions: bool,
    // Kept off the live Django Query so concurrent readers never see
    // another compiler's worker-only expression metadata.
    projections: Option<Bound<'py, PyAny>>,
    // SELECT previews mask application expressions. Keep caller-provided
    // templates off those previews. Writes recheck the concrete assignments.
    literal_templates: bool,
    // During worker write preflight keep Value parameters opaque. Only the
    // live pass may normalize dates, evaluate lazy text or run a field codec.
    preview_values: bool,
    // Shared across subqueries. Emit deprecation warnings only once the
    // complete statement is accepted, never on a pre-execution decline.
    json_none_warnings: &'py std::cell::Cell<usize>,
}

impl<'py> Compiler<'py> {
    fn enter(&self) -> Result<RenderFrame<'_>> {
        // Leave space for Python field methods and error propagation. On
        // targets without stack bounds use a conservative recursion budget.
        const RESERVE: usize = if cfg!(debug_assertions) {
            384 * 1024
        } else {
            64 * 1024
        };
        let depth = self.frames.get();
        if depth > 1 && stacker::remaining_stack().map_or(depth >= 64, |n| n < RESERVE) {
            return Err(Error::Unsupported);
        }
        self.frames.set(depth + 1);
        Ok(RenderFrame(self.frames))
    }

    fn django_error<T>(&self, class: &str, message: &str) -> Result<T> {
        let exception = self.kinds.get_item(class)?.ok_or(Error::Unsupported)?;
        Err(PyErr::from_value(exception.call1((message,))?).into())
    }

    // Node kinds are stable Python strings. Borrow their UTF-8 buffers
    // instead of allocating a String on every expression tree visit.
    fn kind(&self, node: &Bound<'py, PyAny>) -> Result<PyBackedStr> {
        if let Some(name) = self.kinds.get_item(node.get_type())? {
            return Ok(name.extract()?);
        }
        // Importing optional PostgreSQL types registers Django lookups.
        // Resolve the exact export lazily, after the Python eligibility walk.
        let name = self
            .kinds
            .get_item(intern!(self.py, "contrib"))?
            .ok_or(Error::Unsupported)?
            .call1((node,))?;
        Ok(name.cast_exact::<PyString>()?.extract()?)
    }

    fn quote_into(out: &mut String, name: &str) {
        if name.starts_with('"') && name.ends_with('"') {
            out.push_str(name);
        } else {
            out.push('"');
            out.push_str(name);
            out.push('"');
        }
    }

    fn quote(&self, name: &str) -> String {
        let mut out = String::with_capacity(name.len() + 2);
        Self::quote_into(&mut out, name);
        out
    }

    fn alias(&self, name: &str) -> Result<String> {
        let mut out = String::with_capacity(name.len() + 2);
        self.alias_into(&mut out, name)?;
        Ok(out)
    }

    fn alias_into(&self, out: &mut String, name: &str) -> Result<()> {
        // Prior to 6.1, PostgreSQL folds unquoted T2 to t2. A correlated
        // subquery must use that spelling even when T2 exists only outside.
        if self.version < (6, 1) {
            let py = self.py;
            // The PostgreSQL SELECT override validates every identifier
            // passed to quote_name_unless_alias(), before the alias lookup.
            // A nested SELECT uses that compiler even inside a write.
            if name.contains('$')
                && (self.depth != 0 || self.kind(&self.compiler)? == "SQLCompiler")
                && self
                    .kinds
                    .get_item(intern!(py, "pg_alias_check"))?
                    .ok_or(Error::Unsupported)?
                    .is_truthy()?
            {
                return Err(pyo3::exceptions::PyValueError::new_err(
                    "Dollar signs are not permitted in column aliases on PostgreSQL.",
                )
                .into());
            }
            let q = &self.query;
            let external = q.getattr(intern!(py, "external_aliases"))?;
            // Reuse one exact str and its hash across the alias dictionaries.
            // A str subclass may supply its own hashing or equality.
            let key = PyString::new(py, name);
            let bare = q.getattr(intern!(py, "extra_select"))?.contains(&key)?
                || (!q.getattr(intern!(py, "table_map"))?.contains(&key)?
                    && (q.getattr(intern!(py, "alias_map"))?.contains(&key)?
                        || external
                            .cast::<PyDict>()?
                            .get_item(&key)?
                            .map(|value| value.is_truthy())
                            .transpose()?
                            .unwrap_or(false)));
            if bare {
                if name.is_empty() || !name.chars().all(|ch| ch.is_alphanumeric() || ch == '_') {
                    return Err(Error::Unsupported);
                }
                out.push_str(name);
                return Ok(());
            }
        }
        Self::quote_into(out, name);
        Ok(())
    }

    fn constant(&self, value: &Bound<'py, PyAny>) -> Result<Sql<'py>> {
        let class = self
            .kinds
            .get_item(intern!(self.py, "Value"))?
            .ok_or(Error::Unsupported)?;
        self.expr(&class.call1((value,))?)
    }

    fn clone_query(&self, query: &Bound<'py, PyAny>) -> Result<Bound<'py, PyAny>> {
        let py = self.py;
        if query
            .getattr(intern!(py, "select_related"))?
            .is_exact_instance_of::<PyDict>()
        {
            let clone = self
                .kinds
                .get_item(intern!(py, "clone_related"))?
                .ok_or(Error::Unsupported)?;
            let private = clone.call1((query, self.extensions))?;
            if private.is_none() {
                return Err(Error::Unsupported);
            }
            return Ok(private);
        }
        Ok(query.call_method0(intern!(py, "clone"))?)
    }

    fn nested(&self, query: &Bound<'py, PyAny>) -> Result<Self> {
        self.child(query, false)
    }

    fn child(&self, query: &Bound<'py, PyAny>, private: bool) -> Result<Self> {
        if self.kind(query)? != "Query" {
            return Err(Error::Unsupported);
        }
        Ok(Self {
            resolving_lhs: false,
            extensions: false,
            projections: None,
            literal_templates: self.literal_templates,
            preview_values: self.preview_values,
            json_none_warnings: self.json_none_warnings,
            py: self.py,
            compiler: self.compiler.clone(),
            connection: self.connection.clone(),
            query: if private {
                query.clone()
            } else {
                self.clone_query(query)?
            },
            frames: self.frames,
            kinds: self.kinds.clone(),
            version: self.version,
            depth: self.depth + 1,
            transaction: self.transaction,
            elide_empty: self.elide_empty,
        })
    }

    fn compile(mut self) -> Result<Bound<'py, PyAny>> {
        let kind = self.kind(&self.compiler)?;
        // SELECT can allocate joins while resolving paths. Joined writes
        // relabel a private key subquery. Single-table writes only inspect
        // the existing tree and can avoid the second Query.clone().
        if matches!(kind.as_str(), "SQLCompiler" | "SQLAggregateCompiler")
            || (matches!(kind.as_str(), "SQLDeleteCompiler" | "SQLUpdateCompiler")
                && self.query.getattr(intern!(self.py, "alias_map"))?.len()? > 1)
        {
            self.query = self.clone_query(&self.query)?;
        }
        // Worker assignments use verified stock expressions for the preview
        // and recheck any expression supplied by a field before rendering.
        if matches!(kind.as_str(), "SQLInsertCompiler" | "SQLUpdateCompiler") {
            self.literal_templates = true;
        }
        let sql = match kind.as_str() {
            "SQLCompiler" | "SQLAggregateCompiler" if self.extensions => {
                self.worker_select(false)?
            }
            "SQLCompiler" => self.select_at(false, true)?,
            "SQLAggregateCompiler" => self.summary()?,
            "SQLUpdateCompiler" => self.update()?,
            "SQLDeleteCompiler" => self.delete()?,
            "SQLInsertCompiler" => {
                let output = PyList::empty(self.py);
                for sql in self.insert()? {
                    output.append(sql.pair(self.py)?)?;
                }
                return Ok(output.into_any());
            }
            _ => return Err(Error::Unsupported),
        };
        Ok(sql.pair(self.py)?.into_any())
    }
}

/// None is a pre-execution decline. A Python error from a field adapter
/// must reach the caller rather than evaluating that adapter a second time.
#[pyfunction(signature = (compiler, kinds, version, empty, source=None, transaction=None))]
fn _orm_compile_resolved<'py>(
    compiler: &Bound<'py, PyAny>,
    kinds: &Bound<'py, PyDict>,
    version: (u8, u8),
    empty: &Bound<'py, PyAny>,
    source: Option<&Bound<'py, PyAny>>,
    transaction: Option<bool>,
) -> PyResult<Option<Py<PyAny>>> {
    let py = compiler.py();
    let query = match source {
        Some(query) => query.clone(),
        None => compiler.getattr(intern!(py, "query"))?,
    };
    let json_none_warnings = Cell::new(0);
    let frames = Cell::new(0);
    let renderer = Compiler {
        resolving_lhs: false,
        extensions: source.is_some(),
        projections: None,
        literal_templates: source.is_none(),
        preview_values: false,
        json_none_warnings: &json_none_warnings,
        py,
        compiler: compiler.clone(),
        kinds: kinds.clone(),
        query,
        version,
        depth: 0,
        frames: &frames,
        transaction,
        elide_empty: compiler.getattr(intern!(py, "elide_empty"))?.is_truthy()?,
        connection: compiler.getattr(intern!(py, "connection"))?,
    };
    let result = renderer.compile();
    if json_none_warnings.get() != 0 && !matches!(result, Err(Error::Unsupported | Error::Full)) {
        let Some(warn) = kinds.get_item(intern!(py, "warn_json_none"))? else {
            return Ok(None);
        };
        for _ in 0..json_none_warnings.get() {
            warn.call0()?;
        }
    }
    match result {
        Ok(output) => Ok(Some(output.unbind())),
        Err(Error::Unsupported | Error::Full) => Ok(None),
        Err(Error::Empty) => Err(PyErr::from_value(empty.call0()?)),
        Err(Error::Python(err)) => Err(err),
    }
}

pub(super) fn register(m: &Bound<'_, PyModule>) -> PyResult<()> {
    m.add_function(wrap_pyfunction!(_orm_compile_resolved, m)?)
}
