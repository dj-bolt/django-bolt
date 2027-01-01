//! Render the aliases left live by Django's selection and ordering setup.

use super::*;

/// Offsets into the final statement for application-owned ON predicates.
/// Compute offsets during rendering, then run each callback exactly once,
/// in Django's join order, after all native decline points have passed.
pub(super) struct Restriction<'py> {
    owner: Bound<'py, PyAny>,
    text: usize,
    params: usize,
    has_pairs: bool,
}

impl<'py> Compiler<'py> {
    pub(super) fn append_from(
        &self,
        out: &mut Sql<'py>,
        pending: &mut Vec<Restriction<'py>>,
    ) -> Result<()> {
        let py = self.py;
        let aliases = self
            .query
            .getattr(intern!(py, "alias_map"))?
            .cast_into_exact::<PyDict>()?;
        let refs = self
            .query
            .getattr(intern!(py, "alias_refcount"))?
            .cast_into_exact::<PyDict>()?;
        let start = out.text.len();
        // Match get_from_clause()'s insertion-ordered snapshot. Preparing an
        // ON expression may enter Python while we're rendering this list.
        let entries: Vec<_> = aliases.iter().collect();
        for (key, node) in entries {
            if !refs
                .get_item(&key)?
                .ok_or(Error::Unsupported)?
                .is_truthy()?
            {
                continue;
            }
            let joined = match self.kind(&node)?.as_str() {
                "BaseTable" => false,
                "Join" => true,
                _ => return Err(Error::Unsupported),
            };
            out.text.push_str(if out.text.len() == start {
                " FROM "
            } else {
                " "
            });
            if joined {
                let join_type = node.getattr(intern!(py, "join_type"))?;
                match join_type.cast_exact::<PyString>()?.to_str()? {
                    "LEFT OUTER JOIN" => out.text.push_str("LEFT OUTER JOIN "),
                    "INNER JOIN" => out.text.push_str("INNER JOIN "),
                    _ => return Err(Error::Unsupported),
                }
            }
            let table = node.getattr(intern!(py, "table_name"))?;
            let table = table.cast_exact::<PyString>()?.to_str()?;
            let alias = node.getattr(intern!(py, "table_alias"))?;
            let name = alias.cast_exact::<PyString>()?.to_str()?;
            self.alias_into(&mut out.text, table)?;
            if name != table {
                out.text.push(' ');
                if self.version >= (6, 1) {
                    Self::quote_into(&mut out.text, name);
                } else if name.chars().all(|c| c.is_alphanumeric() || c == '_') {
                    // Django 5.2 and 6.0 leave generated table aliases bare.
                    out.text.push_str(name);
                } else {
                    // The JOIN's column references can reject a legacy
                    // alias before Django formats the bare declaration.
                    if joined && name.contains('$') {
                        self.join_on(&node, &alias, out, pending)?;
                    }
                    return Err(Error::Unsupported);
                }
            }
            if joined {
                self.join_on(&node, &alias, out, pending)?;
            }
        }
        let extras = self
            .query
            .getattr(intern!(py, "extra_tables"))?
            .cast_into_exact::<PyTuple>()?;
        if !extras.is_empty()
            && self
                .query
                .getattr(intern!(py, "__dict__"))?
                .contains(intern!(py, "table_alias"))?
        {
            return Err(Error::Unsupported);
        }
        for table in extras.iter() {
            // table_alias() increments the reference count, including for an
            // existing alias Django had trimmed out of the generated joins.
            let entry = self.query.call_method1(
                intern!(py, "table_alias"),
                (table.cast_exact::<PyString>()?,),
            )?;
            let alias = entry.cast_exact::<PyTuple>()?.get_item(0)?;
            if !aliases.contains(&alias)?
                || refs.get_item(&alias)?.ok_or(Error::Unsupported)?.eq(1)?
            {
                let name = alias.cast_exact::<PyString>()?.to_str()?;
                out.text.push_str(if out.text.len() == start {
                    " FROM , "
                } else {
                    " , "
                });
                self.alias_into(&mut out.text, name)?;
            }
        }
        Ok(())
    }

    fn join_on(
        &self,
        node: &Bound<'py, PyAny>,
        alias: &Bound<'py, PyAny>,
        out: &mut Sql<'py>,
        pending: &mut Vec<Restriction<'py>>,
    ) -> Result<()> {
        let py = self.py;
        let relation = node.getattr(intern!(py, "join_field"))?;
        // A stock reverse relation delegates get_extra_restriction() to
        // its field. The guarded ForeignObject implementation returns None.
        let restriction = if self.extensions
            && let Some(owners) = self
                .query
                .getattr_opt(intern!(py, "_bolt_join_restrictions"))?
        {
            let by_alias = owners.cast_exact::<PyDict>()?.get_item(alias)?;
            if by_alias.is_none()
                && let Some(select) = self
                    .query
                    .getattr_opt(intern!(py, "_bolt_related_restriction"))?
            {
                let owner = select.call1((node,))?;
                (!owner.is_none()).then_some(owner)
            } else {
                by_alias
            }
        } else {
            None
        };
        let kind = self
            .kinds
            .get_item(relation.get_type())?
            .map(|s| s.extract::<String>())
            .transpose()?;
        let generic = match kind.as_deref() {
            _ if restriction.is_some() => None,
            Some("ForeignKey" | "OneToOneField" | "ForeignObject") => None,
            Some("ForeignObjectRel" | "ManyToOneRel" | "OneToOneRel") => {
                let field = relation.getattr(intern!(py, "field"))?;
                if !matches!(
                    self.kind(&field)?.as_str(),
                    "ForeignKey" | "OneToOneField" | "ForeignObject"
                ) {
                    return Err(Error::Unsupported);
                }
                None
            }
            None => {
                let info = self
                    .kinds
                    .get_item("generic_join")?
                    .ok_or(Error::Unsupported)?
                    .call1((&relation,))?;
                if info.is_none() {
                    return Err(Error::Unsupported);
                }
                Some(info)
            }
            _ => return Err(Error::Unsupported),
        };
        let parent = node.getattr(intern!(py, "parent_alias"))?;
        let pairs = node
            .getattr(intern!(py, "join_fields"))?
            .cast_into_exact::<PyTuple>()?;
        // PostgreSQL may cast the right column to the left field's type.
        let ops = self.connection.getattr(intern!(py, "ops"))?;
        let prepare_name = intern!(py, "prepare_join_on_clause");
        if ops
            .getattr(intern!(py, "__dict__"))?
            .contains(prepare_name)?
        {
            return Err(Error::Unsupported);
        }
        let prepare = ops.getattr(prepare_name)?;
        out.text.push_str(" ON (");
        for (index, pair) in pairs.iter().enumerate() {
            if index > 0 {
                out.text.push_str(" AND ");
            }
            let fields = pair.cast_exact::<PyTuple>()?;
            if fields.len() != 2 {
                return Err(Error::Unsupported);
            }
            let columns =
                prepare.call1((&parent, fields.get_item(0)?, alias, fields.get_item(1)?))?;
            let columns = columns.cast_exact::<PyTuple>()?;
            if columns.len() != 2 {
                return Err(Error::Unsupported);
            }
            for i in 0..2 {
                if i > 0 {
                    out.text.push_str(" = ");
                }
                let column = self.expr(&columns.get_item(i)?)?;
                // Join.as_sql interpolates these strings as format strings.
                // Standard Col and Cast expressions have no bound operands.
                if !column.params.is_empty() || column.text.contains('%') {
                    return Err(Error::Unsupported);
                }
                out.text.push_str(&column.text);
            }
        }
        let filtered = node.getattr(intern!(py, "filtered_relation"))?;
        let mut has_condition = !pairs.is_empty();
        if let Some(owner) = restriction {
            if !filtered.is_none() {
                return Err(Error::Unsupported);
            }
            pending.push(Restriction {
                owner,
                text: out.text.len(),
                params: out.params.len(),
                has_pairs: has_condition,
            });
            has_condition = true;
        }
        if let Some(info) = generic {
            // GenericRelation points from the object to the polymorphic
            // table. Its reverse query name joins in the opposite direction.
            let (forward, column, pk): (bool, String, Bound<'py, PyAny>) = info.extract()?;
            let table = if forward { alias } else { &parent };
            if has_condition {
                out.text.push_str(" AND ");
            }
            out.text.push('(');
            self.alias_into(&mut out.text, table.cast_exact::<PyString>()?.to_str()?)?;
            out.text.push('.');
            self.alias_into(&mut out.text, &column)?;
            out.text.push_str(" = ");
            out.bind(pk);
            out.text.push(')');
            has_condition = true;
        }
        if !filtered.is_none() {
            if self.kind(&filtered)? != "FilteredRelation" {
                return Err(Error::Unsupported);
            }
            let condition = filtered.getattr(intern!(py, "resolved_condition"))?;
            match self.expr(&condition) {
                Ok(sql) => {
                    if has_condition {
                        out.text.push_str(" AND ");
                    }
                    out.append(sql.wrap());
                    has_condition = true;
                }
                Err(Error::Full) => {}
                Err(err) => return Err(err),
            }
        }
        if !has_condition {
            return Err(Error::Unsupported);
        }
        out.text.push(')');
        Ok(())
    }

    pub(super) fn finish_restrictions(
        &self,
        sql: &mut Sql<'py>,
        pending: Vec<Restriction<'py>>,
    ) -> Result<()> {
        let py = self.py;
        let (mut added_text, mut added_params) = (0, 0);
        for item in pending {
            let resolved = item.owner.call_method0(intern!(py, "resolve"))?;
            if resolved.is_none() {
                continue;
            }
            let (expr, native): (Bound<'py, PyAny>, bool) = resolved.extract()?;
            let clause = match if native {
                self.expr(&expr)
            } else {
                Err(Error::Unsupported)
            } {
                Ok(clause) => clause,
                Err(Error::Unsupported | Error::Full) => {
                    let result = item
                        .owner
                        .call_method1(intern!(py, "render"), (&self.compiler, expr))?;
                    let (text, params) = result.extract()?;
                    Sql { text, params }
                }
                Err(err) => return Err(err),
            };
            let mut clause = clause.wrap();
            if item.has_pairs {
                clause.text.insert_str(0, " AND ");
            }
            sql.text.insert_str(item.text + added_text, &clause.text);
            let index = item.params + added_params;
            added_text += clause.text.len();
            added_params += clause.params.len();
            sql.params.splice(index..index, clause.params);
        }
        Ok(())
    }
}
