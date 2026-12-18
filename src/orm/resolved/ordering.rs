//! Resolve ORDER BY before FROM so paths requested solely by ordering
//! participate in the join map. PostgreSQL accepts projection ordinals.

use super::select::Column;
use super::*;

mod relation;

pub(super) struct Order<'py> {
    pub value: Sql<'py>,
    pub suffix: &'static str,
    pub reference: bool,
    pub expr: Option<Bound<'py, PyAny>>,
}

#[derive(Default)]
pub(super) struct Ordering<'py> {
    pub implicit: bool,
    pub keys: Vec<Order<'py>>,
    unique: Option<Bound<'py, PyAny>>,
}

impl<'py> Sql<'py> {
    pub(super) fn listed<'a>(&self, items: impl IntoIterator<Item = &'a Self>) -> Result<bool>
    where
        'py: 'a,
    {
        'item: for other in items {
            if self.text != other.text || self.params.len() != other.params.len() {
                continue;
            }
            for (previous, current) in other.params.iter().zip(&self.params) {
                if !previous.is(current) && !previous.eq(current)? {
                    continue 'item;
                }
            }
            return Ok(true);
        }
        Ok(false)
    }

    // Only worker extensions can supply arbitrary parameters. Preserve
    // Django's set membership and exception order for those expressions.
    pub(super) fn unique<'a>(
        &self,
        worker: Option<&Bound<'py, PyAny>>,
        previous: impl IntoIterator<Item = &'a Self>,
    ) -> Result<bool>
    where
        'py: 'a,
    {
        if let Some(test) = worker {
            let values = PyTuple::new(test.py(), &self.params)?;
            return Ok(test.call1((&self.text, values))?.is_truthy()?);
        }
        Ok(!self.listed(previous)?)
    }
}

impl<'py> Ordering<'py> {
    fn push(&mut self, key: Order<'py>) -> Result<()> {
        if key.value.unique(
            self.unique.as_ref(),
            self.keys.iter().map(|item| &item.value),
        )? {
            self.keys.push(key);
        }
        Ok(())
    }

    fn position(&mut self, index: usize, suffix: &'static str) -> Result<()> {
        self.push(Order {
            value: Sql::new((index + 1).to_string()),
            suffix,
            reference: true,
            expr: None,
        })
    }
}

impl<'py> Compiler<'py> {
    pub(super) fn worker_keys(&self) -> Result<Option<Bound<'py, PyAny>>> {
        self.projections
            .as_ref()
            .map(|plan| plan.call_method0(intern!(self.py, "unique_key")))
            .transpose()
            .map_err(Error::from)
    }

    fn order_value(&self, expr: &Bound<'py, PyAny>) -> Result<Bound<'py, PyAny>> {
        // Preserve the Cast node itself. Window and compound queries can
        // move the ordering expression into a derived table's SELECT.
        let cast = self.kinds.get_item("Cast")?.ok_or(Error::Unsupported)?;
        Ok(cast.call1((expr, expr.getattr(intern!(self.py, "output_field"))?))?)
    }

    // Whether a composite key comes from a string path or an F reference,
    // each component needs its own direction and nulls modifier.
    fn order_expression(
        &self,
        output: &mut Ordering<'py>,
        expr: Bound<'py, PyAny>,
        suffix: &'static str,
    ) -> Result<()> {
        let mut push = |expr| {
            let value = self.expr(&expr)?;
            output.push(Order {
                value,
                suffix,
                reference: false,
                expr: Some(expr),
            })
        };
        if self.kind(&expr)? == "ColPairs" {
            for col in expr
                .call_method0(intern!(self.py, "get_cols"))?
                .try_iter()?
            {
                push(col?)?;
            }
            Ok(())
        } else {
            push(expr)
        }
    }

    /// Worker expressions can implement __hash__ and __eq__, including
    /// through a lazy parameter in Expression.identity. Use Django's
    /// dictionary semantics on the real pass, after compiling the SELECT.
    /// Do not touch those hooks in a speculative preview.
    fn worker_positions(
        &self,
        columns: &[Column<'py>],
        distinct_on: bool,
        annotations: &Bound<'py, PyAny>,
    ) -> Result<Option<Bound<'py, PyDict>>> {
        if self.projections.is_none() {
            return Ok(None);
        }
        let py = self.py;
        let positions = PyDict::new(py);
        let first = distinct_on.then(|| PyDict::new(py));
        for (index, column) in columns.iter().enumerate() {
            let position = if let Some(first) = &first
                && self.kind(&column.expr)? != "RawSQL"
            {
                first
                    .call_method1(intern!(py, "setdefault"), (&column.expr, index))?
                    .extract::<usize>()?
            } else {
                index
            };
            if let Some(alias) = column.alias.as_deref().filter(|a| !a.is_empty()) {
                let own = position != index && annotations.contains(alias)?;
                positions.set_item(alias, if own { index } else { position })?;
            }
            positions.set_item(&column.expr, position)?;
        }
        Ok(Some(positions))
    }

    pub(super) fn ordering(&self, columns: &[Column<'py>]) -> Result<Ordering<'py>> {
        let py = self.py;
        let q = &self.query;
        let mut result = Ordering::default();
        let mut keys = q.getattr(intern!(py, "extra_order_by"))?;
        let extra = keys.is_truthy()?;
        if !extra {
            keys = q.getattr(intern!(py, "order_by"))?;
            if !keys.is_truthy()? && q.getattr(intern!(py, "default_ordering"))?.is_truthy()? {
                let meta = q.call_method0(intern!(py, "get_meta"))?;
                if !meta.is_none() {
                    keys = meta.getattr(intern!(py, "ordering"))?;
                    result.implicit = true;
                }
            }
        }
        if !keys.is_truthy()? {
            return Ok(result);
        }
        result.unique = self.worker_keys()?;
        let reversed = !q.getattr(intern!(py, "standard_ordering"))?.is_truthy()?;
        let combined = q.getattr(intern!(py, "combinator"))?.is_truthy()?;
        let mut hidden_ordering = 0;
        let distinct_on =
            self.version >= (6, 1) && q.getattr(intern!(py, "distinct_fields"))?.is_truthy()?;
        let annotation_select = q.getattr(intern!(py, "annotation_select"))?;
        let positions = self.worker_positions(columns, distinct_on, &annotation_select)?;
        let selected = |name: &str| -> Result<Option<usize>> {
            if let Some(map) = &positions {
                return Ok(map
                    .get_item(name)?
                    .map(|v| v.extract::<usize>())
                    .transpose()?);
            }
            if name.is_empty() {
                return Ok(None);
            }
            // Django assigns each alias in SELECT order. A later explicit
            // alias can shadow a generated one in a compound statement.
            let Some(pos) = columns
                .iter()
                .rposition(|c| c.alias.as_deref() == Some(name))
            else {
                return Ok(None);
            };
            // PostgreSQL binds an expression to the first matching
            // selection, but an annotation alias to its own position.
            if distinct_on
                && !annotation_select.contains(name)?
                && self.kind(&columns[pos].expr)? != "RawSQL"
            {
                for (index, column) in columns[..pos].iter().enumerate() {
                    if column.expr.eq(&columns[pos].expr)? {
                        return Ok(Some(index));
                    }
                }
            }
            Ok(Some(pos))
        };
        for key in keys.try_iter()? {
            let mut key = key?;
            let suffix;
            let expr;
            if key.is_exact_instance_of::<PyString>() {
                let name = key.extract::<String>()?;
                if name.is_empty() {
                    // get_order_dir() reads the first character of a string
                    // key. An explicit F("") bypasses that parsing.
                    return Err(pyo3::exceptions::PyIndexError::new_err(
                        "string index out of range",
                    )
                    .into());
                }
                // Only the exact string "?" means random order. F("?") and
                // "-?" can refer to a selected annotation of that name.
                if name == "?" {
                    let random = self
                        .kinds
                        .get_item(intern!(py, "Random"))?
                        .ok_or(Error::Unsupported)?
                        .call0()?;
                    let value = if combined {
                        self.combined_order(columns, &random, &random, &mut hidden_ordering)?
                    } else {
                        Sql::new("RANDOM()")
                    };
                    result.push(Order {
                        value,
                        suffix: " ASC",
                        reference: false,
                        expr: (!combined).then_some(random),
                    })?;
                    continue;
                }
                let desc = name.starts_with('-') ^ reversed;
                let name = name.strip_prefix('-').unwrap_or(&name);
                suffix = if desc { " DESC" } else { " ASC" };
                if let Some(index) = selected(name)? {
                    result.position(index, suffix)?;
                    continue;
                }
                if combined && let Some(source) = self.combined_source(name)? {
                    let value =
                        self.combined_order(columns, &source, &source, &mut hidden_ordering)?;
                    result.push(Order {
                        value,
                        suffix,
                        reference: false,
                        expr: None,
                    })?;
                    continue;
                }
                // A masked extra selection is ordered by its expression.
                // A qualified extra ordering quotes only the table, as in
                // Django. The eligibility guard checks both identifiers.
                let raw = || {
                    self.kinds
                        .get_item(intern!(py, "RawSQL"))?
                        .ok_or(Error::Unsupported)
                };
                if extra && let Some((table, column)) = name.split_once('.') {
                    let source = raw()?.call1((
                        format!("{}.{column}", self.alias(table)?),
                        PyList::empty(py),
                    ))?;
                    if combined {
                        let value =
                            self.combined_order(columns, &source, &source, &mut hidden_ordering)?;
                        result.push(Order {
                            value,
                            suffix,
                            reference: false,
                            expr: None,
                        })?;
                        continue;
                    }
                    expr = source;
                } else if let Some(args) = q
                    .getattr(intern!(py, "extra"))?
                    .cast::<PyDict>()?
                    .get_item(name)?
                {
                    expr = raw()?.call1(args.cast::<PyTuple>()?)?;
                } else {
                    if !combined && self.path_order(name, desc, &mut result)? {
                        continue;
                    }
                    let target = q.call_method1(intern!(py, "resolve_ref"), (name,))?;
                    // A string names the annotation itself. Django wraps it
                    // in OrderBy and resolves it again, including conditions in
                    // CASE and FILTER. A direct F reference resolves only once.
                    // This also affects which columns DISTINCT must select.
                    expr = if combined
                        || matches!(
                            self.kind(&target)?.as_str(),
                            "Col" | "ColPairs" | "Value" | "RawSQL" | "Ref"
                        ) {
                        target
                    } else {
                        target.call_method1(intern!(py, "resolve_expression"), (q,))?
                    };
                }
            } else {
                let kind = self.kind(&key)?;
                if kind == "Value" {
                    key = self.order_value(&key)?;
                }
                let source = if kind == "OrderBy" {
                    suffix = self.order_suffix(&key, reversed)?;
                    key.getattr(intern!(py, "expression"))?
                } else {
                    suffix = if reversed { " DESC" } else { " ASC" };
                    key.clone()
                };
                if let Some(map) = &positions
                    && let Some(index) = map.get_item(&source)?
                {
                    result.position(index.extract()?, suffix)?;
                    continue;
                }
                if self.kind(&source)? == "F" {
                    let name = source.getattr(intern!(py, "name"))?.extract::<String>()?;
                    if let Some(index) = selected(&name)? {
                        result.position(index, suffix)?;
                        continue;
                    }
                } else if positions.is_none() {
                    let forward = distinct_on && self.kind(&source)? != "RawSQL";
                    let mut index = None;
                    for offset in 0..columns.len() {
                        let i = if forward {
                            offset
                        } else {
                            columns.len() - 1 - offset
                        };
                        let item = &columns[i].expr;
                        if item.is(&source) || item.eq(&source)? {
                            index = Some(i);
                            break;
                        }
                    }
                    if let Some(index) = index {
                        result.position(index, suffix)?;
                        continue;
                    }
                }
                expr = source.call_method1(intern!(py, "resolve_expression"), (q,))?;
            }
            if combined {
                let value = self.combined_order(columns, &key, &expr, &mut hidden_ordering)?;
                result.push(Order {
                    value,
                    suffix,
                    reference: false,
                    expr: None,
                })?;
            } else {
                let expr = if key.is_exact_instance_of::<PyString>() && self.kind(&expr)? == "Value"
                {
                    self.order_value(&expr)?
                } else {
                    expr
                };
                self.order_expression(&mut result, expr, suffix)?;
            }
        }
        Ok(result)
    }
}
