//! PostgreSQL predicates over a resolved WHERE tree. Django has already
//! normalized filter arguments. Keep its field-specific database adapters,
//! but do not call a SQL compiler or an expression's rendering methods.

use super::*;
use pyo3::exceptions::{PyTypeError, PyValueError};
use pyo3::types::{PyBool, PyInt, PySet, list::BoundListIterator};

mod json;
mod tuples;

fn unaccent(mut sql: Sql<'_>, depth: usize) -> Sql<'_> {
    sql.text.insert_str(0, &"UNACCENT(".repeat(depth));
    sql.text.push_str(&")".repeat(depth));
    sql
}

fn constant(value: bool) -> Error {
    if value { Error::Full } else { Error::Empty }
}

fn is_null_rhs(rhs: &Bound<'_, PyAny>) -> Result<bool> {
    let value = rhs.cast_exact::<PyBool>().map_err(|_| {
        PyValueError::new_err("The QuerySet value for an isnull lookup must be True or False.")
    })?;
    Ok(value.is_true())
}

fn comparison(name: &str) -> Result<&'static str> {
    Ok(match name {
        "exact" | "iexact" => " = ",
        "lt" => " < ",
        "lte" => " <= ",
        "gt" => " > ",
        "gte" => " >= ",
        "in" => " IN ",
        "regex" => " ~ ",
        "iregex" => " ~* ",
        _ => return Err(Error::Unsupported),
    })
}

enum Connector<'py> {
    And,
    Or,
    // PostgreSQL expands XOR to (a OR b ...) AND 1 = (CASE ... + CASE ...).
    // The same operands must be rendered independently in the two passes:
    // they may contain volatile SQL or a worker lookup with an as_sql hook.
    XorOr(Bound<'py, PyList>),
    XorCases { arity: usize, has_or: bool },
}

/// A suspended WHERE group. Iterate children lazily so a decisive constant
/// skips both SQL generation and any application hooks in the remaining terms.
struct Group<'py> {
    node: Bound<'py, PyAny>,
    children: BoundListIterator<'py>,
    connector: Connector<'py>,
    invert: bool,
    terms: usize,
    sql: Sql<'py>,
}

impl<'py> Group<'py> {
    fn open(node: Bound<'py, PyAny>) -> Result<Self> {
        let py = node.py();
        let name = node.getattr(intern!(py, "connector"))?;
        let invert = node.getattr(intern!(py, "negated"))?.extract::<bool>()?;
        let children = node.getattr(intern!(py, "children"))?;
        let children = children.cast_into_exact::<PyList>()?;
        let connector = match name.cast_exact::<PyString>()?.to_str()? {
            "AND" => Connector::And,
            "OR" => Connector::Or,
            "XOR" if children.is_empty() => {
                return Err(PyTypeError::new_err(
                    "reduce() of empty iterable with no initial value",
                )
                .into());
            }
            // Like WhereNode and the generated When nodes, retain a snapshot
            // of the child references before entering any lookup hooks.
            "XOR" => Connector::XorOr(children.get_slice(0, children.len())),
            _ => return Err(Error::Unsupported),
        };
        if children.is_empty() {
            return Err(Error::Full);
        }
        let children = match &connector {
            Connector::XorOr(frozen) => frozen.iter(),
            _ => children.iter(),
        };
        Ok(Self {
            node,
            children,
            connector,
            invert,
            terms: 0,
            sql: Sql::default(),
        })
    }

    fn integer(&mut self, compiler: &Compiler<'py>, n: i32) -> Result<()> {
        // Value uses the connection's integer adapter (e.g. psycopg Int4).
        self.sql
            .append(compiler.constant(n.into_pyobject(compiler.py)?.as_any())?);
        Ok(())
    }

    fn start_cases(&mut self, compiler: &Compiler<'py>) -> Result<()> {
        let Connector::XorOr(frozen) = &self.connector else {
            return Err(Error::Unsupported);
        };
        let arity = frozen.len();
        self.children = frozen.iter();
        self.connector = Connector::XorCases {
            arity,
            has_or: self.terms > 0,
        };
        if self.terms > 1 {
            self.sql = std::mem::take(&mut self.sql).wrap();
        }
        if self.terms > 0 {
            self.sql.text.push_str(" AND ");
        }
        self.terms = 0;
        self.integer(compiler, 1)?;
        self.sql.text.push_str(" = ");
        if arity > 2 {
            self.sql.text.push_str("(MOD(");
        }
        // Addition is left-associative. Open all sums up front and close
        // each as its right operand arrives, keeping a wide XOR linear.
        self.sql.text.extend(std::iter::repeat_n('(', arity - 1));
        Ok(())
    }

    fn push_case(
        &mut self,
        compiler: &Compiler<'py>,
        child: Result<Sql<'py>>,
        arity: usize,
    ) -> Result<()> {
        if self.terms > 0 {
            self.sql.text.push_str(" + ");
        }
        match child {
            Ok(part) => {
                if arity == 1 {
                    self.sql.text.push('(');
                }
                self.sql.text.push_str("CASE WHEN ");
                self.sql.append(part);
                self.sql.text.push_str(" THEN ");
                self.integer(compiler, 1)?;
                self.sql.text.push_str(" ELSE ");
                self.integer(compiler, 0)?;
                self.sql.text.push_str(" END");
                if arity == 1 {
                    self.sql.text.push(')');
                }
            }
            Err(err @ (Error::Empty | Error::Full)) => {
                // Case with no surviving When becomes its default. Django
                // 6+ casts a constant default to the inferred output type.
                let cast = compiler.version >= (6, 0);
                if cast || arity == 1 {
                    self.sql.text.push('(');
                }
                self.integer(compiler, i32::from(matches!(err, Error::Full)))?;
                if cast {
                    self.sql.text.push_str(")::integer");
                } else if arity == 1 {
                    self.sql.text.push(')');
                }
            }
            Err(err) => return Err(err),
        }
        if self.terms > 0 {
            self.sql.text.push(')');
        }
        self.terms += 1;
        if self.terms == arity && arity > 2 {
            self.sql.text.push_str(", ");
            self.integer(compiler, 2)?;
            self.sql.text.push_str("))");
        }
        Ok(())
    }

    fn push(&mut self, compiler: &Compiler<'py>, child: Result<Sql<'py>>) -> Result<()> {
        if let Connector::XorCases { arity, .. } = self.connector {
            return self.push_case(compiler, child, arity);
        }
        let part = match child {
            Ok(part) if !part.text.is_empty() => part,
            Err(Error::Empty) if matches!(self.connector, Connector::And) => {
                return Err(constant(self.invert));
            }
            Err(Error::Empty) => return Ok(()),
            Ok(_) | Err(Error::Full) => match self.connector {
                Connector::Or => return Err(constant(!self.invert)),
                Connector::XorOr(_) => {
                    // A tautology discards the entire OR and its bindings,
                    // but every child is still present in the CASE sum.
                    self.terms = 0;
                    self.sql = Sql::default();
                    return self.start_cases(compiler);
                }
                _ => return Ok(()),
            },
            Err(err) => return Err(err),
        };
        if self.terms == 0 {
            // Reuse the child's SQL and parameter buffers along the left spine.
            self.sql = part;
        } else {
            self.sql.text.push_str(
                if matches!(self.connector, Connector::Or | Connector::XorOr(_)) {
                    " OR "
                } else {
                    " AND "
                },
            );
            self.sql.append(part);
        }
        self.terms += 1;
        Ok(())
    }

    fn finish(mut self, resolving_lhs: bool) -> Result<Sql<'py>> {
        if self.terms == 0 {
            return Err(constant(
                self.invert ^ matches!(self.connector, Connector::And),
            ));
        }
        if self.invert {
            self.sql = self.sql.wrap();
            self.sql.text.insert_str(0, "NOT ");
        } else if match self.connector {
            // Django builds a fresh, unresolved AND around the OR and Exact.
            Connector::XorCases { has_or, .. } => has_or,
            _ => {
                self.terms > 1
                    || resolving_lhs
                    || self
                        .node
                        .getattr(intern!(self.node.py(), "resolved"))?
                        .is_truthy()?
            }
        } {
            self.sql = self.sql.wrap();
        }
        Ok(self.sql)
    }
}

impl<'py> Compiler<'py> {
    pub(super) fn predicate(&self, node: &Bound<'py, PyAny>, kind: &str) -> Result<Sql<'py>> {
        if kind != "WhereNode" {
            return self.predicate_leaf(node, kind);
        }
        // Keep the active group inline. Flat predicates never allocate a stack.
        let mut group = Group::open(node.clone())?;
        let mut parents = Vec::<Group>::new();
        let mut completed = None;
        loop {
            if completed.is_none()
                && let Some(child) = group.children.next()
            {
                let kind = self.kind(&child)?;
                completed = Some(if kind.as_str() == "WhereNode" {
                    // Only ancestors are forbidden. Django may reuse a subtree
                    // in multiple branches, each with its own parameter slots.
                    if group.node.is(&child) || parents.iter().any(|p| p.node.is(&child)) {
                        return Err(Error::Unsupported);
                    }
                    match Group::open(child) {
                        Ok(nested) => {
                            parents.push(group);
                            group = nested;
                            continue;
                        }
                        Err(err) => Err(err),
                    }
                } else {
                    self.predicate_leaf(&child, kind.as_str())
                });
            }
            let result = match completed.take() {
                Some(child) => match group.push(self, child) {
                    Ok(()) => continue,
                    Err(err) => Err(err),
                },
                None if matches!(group.connector, Connector::XorOr(_)) && group.terms > 0 => {
                    group.start_cases(self)?;
                    continue;
                }
                None => group.finish(parents.is_empty() && self.resolving_lhs),
            };
            let Some(parent) = parents.pop() else {
                return result;
            };
            group = parent;
            completed = Some(result);
        }
    }

    fn predicate_leaf(&self, node: &Bound<'py, PyAny>, kind: &str) -> Result<Sql<'py>> {
        match kind {
            "UserPredicate" if self.extensions => {
                let result = node.call_method1(intern!(self.py, "render"), (&self.compiler,))?;
                if let Ok(value) = result.cast_exact::<PyBool>() {
                    return Err(constant(value.is_true()));
                }
                let (text, params) = result.extract()?;
                Ok(Sql { text, params })
            }
            "lookup" => self.lookup(node, false),
            "json_lookup" => self.lookup(node, true),
            "NothingNode" => Err(Error::Empty),
            _ => self.expr(node),
        }
    }

    pub(super) fn guard_lookup(&self, node: &Bound<'py, PyAny>, extra: Option<&str>) -> Result<()> {
        let py = self.py;
        let guards = self
            .kinds
            .get_item(intern!(py, "lookup_guards"))?
            .ok_or(Error::Unsupported)?;
        let guard = guards
            .cast_exact::<PyDict>()?
            .get_item(node.get_type())?
            .ok_or(Error::Unsupported)?;
        if guard.is_none() || !guard.call_method0(intern!(py, "unchanged"))?.is_truthy()? {
            return Err(Error::Unsupported);
        }
        let data = node.getattr(intern!(py, "__dict__"))?;
        let data = data.cast_exact::<PyDict>()?;
        // A stock class can still have its behavior changed per instance.
        for key in data.keys() {
            let key = key.cast_exact::<PyString>()?.to_str()?;
            if Some(key) != extra
                && !matches!(
                    key,
                    "_constructor_args"
                        | "lhs"
                        | "rhs"
                        | "bilateral_transforms"
                        | "contains_aggregate"
                        | "contains_over_clause"
                        | "contains_subquery"
                        | "contains_column_references"
                        | "is_summary"
                        | "output_field"
                        | "identity"
                        | "convert_value"
                        | "_output_field_or_none"
                )
            {
                return Err(Error::Unsupported);
            }
        }
        Ok(())
    }

    fn lookup(&self, node: &Bound<'py, PyAny>, json: bool) -> Result<Sql<'py>> {
        let py = self.py;
        self.guard_lookup(node, None)?;
        let transforms = node
            .getattr(intern!(py, "bilateral_transforms"))?
            .cast_exact::<PyList>()?
            .len();
        let lhs = node.getattr(intern!(py, "lhs"))?;
        let rhs = node.getattr(intern!(py, "rhs"))?;
        let name = node
            .getattr(intern!(py, "lookup_name"))?
            .extract::<PyBackedStr>()?;
        let name = name.as_str();
        let kind = self.kind(&lhs)?;
        if json && let Some(sql) = self.json_lookup(node, &lhs, &rhs, &kind, name)? {
            return Ok(sql);
        }
        if matches!(kind.as_str(), "ColPairs" | "Tuple") {
            return self.tuple_lookup(node, &rhs, name);
        }
        if name == "isnull" {
            let is_null = is_null_rhs(&rhs)?;
            if matches!(kind.as_str(), "Value" | "JSONNull") {
                return Err(constant(
                    is_null == lhs.getattr(intern!(py, "value"))?.is_none(),
                ));
            }
            let mut test = self.lookup_lhs(&lhs, &kind)?;
            test.text
                .push_str(if is_null { " IS NULL" } else { " IS NOT NULL" });
            return Ok(test);
        }
        let direct = node
            .call_method0(intern!(py, "rhs_is_direct_value"))?
            .is_truthy()?;
        if direct && node.hasattr(intern!(py, "year_lookup_bounds"))? {
            return self.year_test(node, &lhs, &rhs, name);
        }
        let mut test = self.lookup_lhs(&lhs, &kind)?;
        if name == "exact"
            && let Ok(b) = rhs.cast_exact::<PyBool>()
            && lhs.getattr(intern!(py, "conditional"))?.is_truthy()?
            && self
                .connection
                .getattr(intern!(py, "ops"))?
                .call_method1(
                    intern!(py, "conditional_expression_supported_in_where_clause"),
                    (&lhs,),
                )?
                .is_truthy()?
        {
            if !b.is_true() {
                test.text.insert_str(0, "NOT ");
            }
            return Ok(test);
        }
        if rhs.is_exact_instance_of::<PyInt>()
            && node.hasattr(intern!(py, "underflow_exception"))?
        {
            self.check_range(&lhs, &rhs, name)?;
        }
        let pattern = matches!(
            name,
            "contains" | "icontains" | "startswith" | "istartswith" | "endswith" | "iendswith"
        );
        let insensitive = name == "iexact" || (pattern && name.starts_with('i'));
        if pattern || matches!(name, "iexact" | "regex" | "iregex") {
            let field = lhs.getattr(intern!(py, "output_field"))?;
            let ty = field
                .call_method0(intern!(py, "get_internal_type"))?
                .extract::<PyBackedStr>()?;
            if matches!(ty.as_str(), "IPAddressField" | "GenericIPAddressField") {
                test.text = format!("HOST({})", test.text);
            } else {
                test.text.push_str("::text");
            }
            if insensitive {
                test.text = format!("UPPER({})", test.text);
            }
        }
        if matches!(name, "in" | "range") {
            if direct {
                return self.batch_lookup(node, &rhs, name, test);
            }
            if self.kind(&rhs)? == "ExpressionList" {
                let values = rhs.getattr(intern!(py, "source_expressions"))?;
                return self.batch_lookup(node, &values, name, test);
            }
            if name == "range" {
                return Err(Error::Unsupported);
            }
            self.in_database(&rhs)?;
        }
        let mut right = if self.version < (6, 0) && name == "iexact" && !direct && transforms == 0 {
            // A bilateral transform renders a new Func with a mutable list.
            self.expression_rhs(&rhs, Self::iexact_expr)?
        } else {
            self.transformed_rhs(node, &lhs, &rhs, direct, transforms)?
        };
        if pattern {
            self.pattern(name, direct && transforms == 0, &mut right)?;
            test.text.push_str(" LIKE ");
        } else {
            test.text.push_str(comparison(name)?);
            if insensitive {
                right.text = format!("UPPER({})", right.text);
            }
        }
        test.append(right);
        Ok(test)
    }

    pub(super) fn lookup_lhs(&self, lhs: &Bound<'py, PyAny>, kind: &str) -> Result<Sql<'py>> {
        let sql = self.resolved_lhs(lhs, kind)?;
        let nested = matches!(kind, "lookup" | "json_lookup")
            || (kind.starts_with("Postgres")
                && lhs.is_instance(
                    &self
                        .kinds
                        .get_item(intern!(self.py, "Lookup"))?
                        .ok_or(Error::Unsupported)?,
                )?);
        Ok(if nested { sql.wrap() } else { sql })
    }

    pub(super) fn transformed_rhs(
        &self,
        node: &Bound<'py, PyAny>,
        lhs: &Bound<'py, PyAny>,
        rhs: &Bound<'py, PyAny>,
        direct: bool,
        transforms: usize,
    ) -> Result<Sql<'py>> {
        if transforms == 0 {
            return self.lookup_rhs(node, rhs, direct);
        }
        // Eligibility admits only Django's unmodified Unaccent chain. As in
        // Lookup.process_rhs(), wrap literals in the LHS field before applying
        // the transforms, then let each operator handle its own escaping.
        let value = if direct {
            self.field_value(
                rhs.clone(),
                &lhs.getattr(intern!(self.py, "output_field"))?,
                false,
            )?
        } else {
            // Applying a bilateral transform resolves its source again,
            // just like the LHS. This matters for nested CASE conditions.
            self.resolved_lhs(rhs, &self.kind(rhs)?)?
        };
        Ok(unaccent(value, transforms).wrap())
    }

    pub(super) fn lookup_rhs(
        &self,
        node: &Bound<'py, PyAny>,
        rhs: &Bound<'py, PyAny>,
        direct: bool,
    ) -> Result<Sql<'py>> {
        Ok(if direct {
            let params = self.prepared(node, rhs)?;
            if params.len() != 1 {
                return Err(Error::Unsupported);
            }
            Sql {
                text: "%s".to_owned(),
                params,
            }
        } else {
            self.expression_rhs(rhs, Self::expr)?
        })
    }

    fn expression_rhs(
        &self,
        rhs: &Bound<'py, PyAny>,
        render: impl FnOnce(&Self, &Bound<'py, PyAny>) -> Result<Sql<'py>>,
    ) -> Result<Sql<'py>> {
        let kind = self.kind(rhs)?;
        if kind == "ColPairs" {
            return Err(PyValueError::new_err(
                "CompositePrimaryKey cannot be used as a lookup value.",
            )
            .into());
        }
        let sql = render(self, rhs)?;
        Ok(
            if !matches!(kind.as_str(), "Value" | "JSONNull") && !sql.text.starts_with('(') {
                sql.wrap()
            } else {
                sql
            },
        )
    }

    fn iexact_expr(&self, node: &Bound<'py, PyAny>) -> Result<Sql<'py>> {
        let mut forwarded = None;
        let sql = self.expr_forwarding(node, Some(&mut forwarded))?;
        // Django 5.2 IExact.process_rhs() writes to params[0]. Only
        // a nonempty immutable container fails this assignment.
        if !sql.params.is_empty() {
            let tuple = match forwarded {
                Some(tuple) => tuple,
                None => self.tuple_parameters(node, &sql)?,
            };
            if tuple {
                return Err(PyTypeError::new_err(
                    "'tuple' object does not support item assignment",
                )
                .into());
            }
        }
        Ok(sql)
    }

    pub(super) fn prepared(
        &self,
        node: &Bound<'py, PyAny>,
        rhs: &Bound<'py, PyAny>,
    ) -> Result<Vec<Bound<'py, PyAny>>> {
        let response = node.call_method1(
            intern!(self.py, "get_db_prep_lookup"),
            (rhs, &self.connection),
        )?;
        let response = response.cast_exact::<PyTuple>()?;
        if response.len() != 2 || !response.get_item(0)?.eq(intern!(self.py, "%s"))? {
            return Err(Error::Unsupported);
        }
        Ok(response.get_item(1)?.extract()?)
    }

    pub(super) fn in_database(&self, rhs: &Bound<'py, PyAny>) -> Result<()> {
        let py = self.py;
        if let Some(alias) = rhs.getattr_opt(intern!(py, "_db"))?
            && !alias.is_none()
            && !alias.eq(self.connection.getattr(intern!(py, "alias"))?)?
        {
            return Err(PyValueError::new_err(
                "Subqueries aren't allowed across different databases. Force the inner query to be evaluated using `list(inner_query)`.",
            ).into());
        }
        Ok(())
    }

    pub(super) fn batch_lookup(
        &self,
        node: &Bound<'py, PyAny>,
        rhs: &Bound<'py, PyAny>,
        name: &str,
        mut sql: Sql<'py>,
    ) -> Result<Sql<'py>> {
        let py = self.py;
        let mut values = rhs.extract::<Vec<Bound<'py, PyAny>>>()?;
        if name == "in" {
            values.retain(|value| !value.is_none());
            if values.is_empty() {
                return Err(Error::Empty);
            }
            // Keep the first occurrence and its original type. As in
            // Django, an unhashable value disables all deduplication.
            let seen = PySet::empty(py)?;
            let mut unique = Vec::new();
            for v in &values {
                match seen.add(v) {
                    Ok(()) if seen.len() != unique.len() => unique.push(v.clone()),
                    Ok(()) => (),
                    Err(err) if err.is_instance_of::<PyTypeError>(py) => {
                        unique = values;
                        break;
                    }
                    Err(err) => return Err(err.into()),
                }
            }
            values = unique;
            sql.text.push_str(" IN (");
        } else if values.len() == 2 {
            sql.text.push_str(" BETWEEN ");
        } else {
            // Range unpacks the two bounds during SQL generation.
            let size = values.len();
            let message = if size < 2 {
                format!("not enough values to unpack (expected 2, got {size})")
            } else if py.version_info().minor >= 14 {
                format!("too many values to unpack (expected 2, got {size})")
            } else {
                "too many values to unpack (expected 2)".into()
            };
            return Err(PyValueError::new_err(message).into());
        }
        let transforms = node.getattr(intern!(py, "bilateral_transforms"))?.len()?;
        let prepared = if transforms == 0 {
            self.prepared(node, PyList::new(py, values)?.as_any())?
        } else {
            values
        };
        for (i, value) in prepared.into_iter().enumerate() {
            if i > 0 {
                sql.text.push_str(if name == "in" { ", " } else { " AND " });
            }
            if transforms > 0 {
                let field = node
                    .getattr(intern!(py, "lhs"))?
                    .getattr(intern!(py, "output_field"))?;
                let value = self.field_value(value, &field, false)?;
                sql.append(unaccent(value, transforms));
            } else if value.hasattr(intern!(py, "as_sql"))? {
                sql.append(self.expr(&value)?);
            } else {
                sql.bind(value);
            }
        }
        if name == "in" {
            sql.text.push(')');
        }
        Ok(sql)
    }

    fn check_range(
        &self,
        lhs: &Bound<'py, PyAny>,
        rhs: &Bound<'py, PyAny>,
        name: &str,
    ) -> Result<()> {
        let py = self.py;
        let field = lhs.getattr(intern!(py, "output_field"))?;
        let ty = field.call_method0(intern!(py, "get_internal_type"))?;
        let range = self
            .connection
            .getattr(intern!(py, "ops"))?
            .call_method1(intern!(py, "integer_field_range"), (ty,))?;
        let lo = range.get_item(0)?;
        let hi = range.get_item(1)?;
        if !lo.is_none() && rhs.lt(lo)? {
            Err(constant(matches!(name, "gt" | "gte")))
        } else if !hi.is_none() && rhs.gt(hi)? {
            Err(constant(matches!(name, "lt" | "lte")))
        } else {
            Ok(())
        }
    }

    fn year_test(
        &self,
        node: &Bound<'py, PyAny>,
        lhs: &Bound<'py, PyAny>,
        rhs: &Bound<'py, PyAny>,
        name: &str,
    ) -> Result<Sql<'py>> {
        let py = self.py;
        if !matches!(self.kind(lhs)?.as_str(), "ExtractYear" | "ExtractIsoYear")
            || !rhs.is_exact_instance_of::<PyInt>()
        {
            return Err(Error::Unsupported);
        }
        // Compare the source against calendar boundaries to retain index use.
        let source = self
            .kinds
            .get_item(intern!(py, "year_source"))?
            .ok_or(Error::Unsupported)?
            .call1((lhs,))?;
        let mut sql = self.resolved_lhs(&source, &self.kind(&source)?)?;
        let bounds =
            node.call_method1(intern!(py, "year_lookup_bounds"), (&self.connection, rhs))?;
        if name == "exact" {
            sql.text.push_str(" BETWEEN %s AND %s");
            sql.params
                .extend([bounds.get_item(0)?, bounds.get_item(1)?]);
        } else {
            sql.text.push_str(comparison(name)?);
            sql.bind(bounds.get_item(usize::from(matches!(name, "gt" | "lte")))?);
        }
        Ok(sql)
    }

    fn pattern(&self, name: &str, direct: bool, rhs: &mut Sql<'py>) -> Result<()> {
        let py = self.py;
        let left = !name.ends_with("startswith");
        let right = !name.ends_with("endswith");
        if direct {
            let value = self
                .connection
                .getattr(intern!(py, "ops"))?
                .call_method1(intern!(py, "prep_for_like_query"), (&rhs.params[0],))?;
            let mut value = value.extract::<String>()?;
            if left {
                value.insert(0, '%');
            }
            if right {
                value.push('%');
            }
            rhs.params[0] = PyString::new(py, &value).into_any();
        } else {
            rhs.text = format!(
                r"REPLACE(REPLACE(REPLACE({}, E'\\', E'\\\\'), E'%%', E'\\%%'), E'_', E'\\_')",
                rhs.text
            );
        }
        if name.starts_with('i') {
            rhs.text = format!("UPPER({})", rhs.text);
        }
        if !direct {
            if left {
                rhs.text.insert_str(0, "'%%' || ");
            }
            if right {
                rhs.text.push_str(" || '%%'");
            }
        }
        Ok(())
    }
}
