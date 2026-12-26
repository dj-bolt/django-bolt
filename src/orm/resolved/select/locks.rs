//! PostgreSQL row locks target selected models, including parent tables.
//! The order in which the models are hydrated determines the visible paths.

use super::*;

struct Target<'py> {
    path: String,
    model: Bound<'py, PyAny>,
    fields: Bound<'py, PyAny>,
    related: Option<Bound<'py, PyAny>>,
}

impl<'py> Target<'py> {
    fn from_info(info: &Bound<'py, PyAny>, path: String) -> Result<Self> {
        let py = info.py();
        Ok(Self {
            path,
            model: info
                .get_item(intern!(py, "model"))?
                .getattr(intern!(py, "_meta"))?
                .getattr(intern!(py, "concrete_model"))?,
            fields: info.get_item(intern!(py, "select_fields"))?,
            related: info
                .cast::<PyDict>()?
                .get_item(intern!(py, "related_klass_infos"))?,
        })
    }

    fn join(&self, field: &Bound<'py, PyAny>) -> Result<String> {
        let name = field
            .getattr(intern!(field.py(), "name"))?
            .extract::<String>()?;
        Ok(if self.path == "self" {
            name
        } else {
            format!("{}__{name}", self.path)
        })
    }

    fn children(&self) -> Result<Vec<Self>> {
        let py = self.model.py();
        let parents = self
            .model
            .getattr(intern!(py, "_meta"))?
            .getattr(intern!(py, "parents"))?;
        let mut children = Vec::new();
        for (parent, field) in parents.cast_exact::<PyDict>()?.iter() {
            // Metadata can change between validation and execution. Only
            // traverse strict ancestors, so a malformed graph cannot cycle.
            let lineage = self.model.getattr(intern!(py, "__mro__"))?;
            if !lineage
                .cast_exact::<PyTuple>()?
                .iter()
                .skip(1)
                .any(|base| base.is(&parent))
            {
                return Err(Error::Unsupported);
            }
            // A parent's columns are a subset of the selected model's
            // fields. Match the concrete model when choosing the lock alias.
            children.push(Self {
                path: self.join(&field)?,
                model: parent,
                fields: self.fields.clone(),
                related: None,
            });
        }
        if let Some(related) = &self.related {
            for info in related.try_iter()? {
                let info = info?;
                let mut field = info.get_item(intern!(py, "field"))?;
                if info.get_item(intern!(py, "reverse"))?.is_truthy()? {
                    field = field.getattr(intern!(py, "remote_field"))?;
                }
                children.push(Self::from_info(&info, self.join(&field)?)?);
            }
        }
        Ok(children)
    }
}

impl<'py> Compiler<'py> {
    fn lock_targets(
        &self,
        layout: &Layout<'py>,
        paths: &Bound<'py, PyAny>,
        use_column: bool,
    ) -> Result<Vec<String>> {
        if layout.info.is_none() || !paths.is_truthy()? {
            return Ok(Vec::new());
        }
        let py = self.py;
        let names = paths.extract::<Vec<String>>()?;
        let mut choices = vec![Target::from_info(&layout.info, "self".to_owned())?];
        if names.iter().any(|name| name != "self") {
            // Django reports parent links before related selections at
            // each breadth-first level. Do not traverse ordinary WHERE joins.
            let mut next = 0;
            while next < choices.len() {
                let children = choices[next].children()?;
                choices.extend(children);
                next += 1;
            }
        }
        let mut targets = Vec::new();
        let mut invalid = Vec::new();
        for name in names {
            let Some(choice) = choices.iter().rev().find(|item| item.path == name) else {
                invalid.push(name);
                continue;
            };
            for index in choice.fields.try_iter()? {
                let expr = &layout
                    .columns
                    .get(index?.extract::<usize>()?)
                    .ok_or(Error::Unsupported)?
                    .expr;
                if self.kind(expr)? != "Col" {
                    return Err(Error::Unsupported);
                }
                if expr
                    .getattr(intern!(py, "target"))?
                    .getattr(intern!(py, "model"))?
                    .is(&choice.model)
                {
                    targets.push(if use_column {
                        self.expr(expr)?.text
                    } else {
                        self.alias(&expr.getattr(intern!(py, "alias"))?.extract::<String>()?)?
                    });
                    break;
                }
            }
        }
        if !invalid.is_empty() {
            let names = choices
                .into_iter()
                .map(|item| item.path)
                .collect::<Vec<_>>();
            return self.django_error(
                "FieldError",
                &format!(
                    "Invalid field name(s) given in select_for_update(of=(...)): {}. \
                 Only relational fields followed in the query are allowed. Choices are: {}.",
                    invalid.join(", "),
                    names.join(", ")
                ),
            );
        }
        Ok(targets)
    }

    pub(super) fn lock(&self, layout: &Layout<'py>) -> Result<(String, bool)> {
        let py = self.py;
        let q = &self.query;
        let features = self.connection.getattr(intern!(py, "features"))?;
        if !features
            .getattr(intern!(py, "has_select_for_update"))?
            .is_truthy()?
        {
            return Ok((String::new(), false));
        }
        if !self.transaction.ok_or(Error::Unsupported)?
            && self
                .connection
                .call_method0(intern!(py, "get_autocommit"))?
                .is_truthy()?
            && features
                .getattr(intern!(py, "supports_transactions"))?
                .is_truthy()?
        {
            return self.django_error(
                "TransactionManagementError",
                "select_for_update cannot be used outside of a transaction.",
            );
        }
        let nowait = q
            .getattr(intern!(py, "select_for_update_nowait"))?
            .extract::<bool>()?;
        let skip = q
            .getattr(intern!(py, "select_for_update_skip_locked"))?
            .extract::<bool>()?;
        let no_key = q
            .getattr(intern!(py, "select_for_no_key_update"))?
            .extract::<bool>()?;
        let paths = q.getattr(intern!(py, "select_for_update_of"))?;
        for (requested, feature, option) in [
            (
                q.getattr(intern!(py, "is_sliced"))?.is_truthy()?,
                "supports_select_for_update_with_limit",
                "LIMIT/OFFSET",
            ),
            (nowait, "has_select_for_update_nowait", "NOWAIT"),
            (skip, "has_select_for_update_skip_locked", "SKIP LOCKED"),
            (
                paths.is_truthy()?,
                "has_select_for_update_of",
                "FOR UPDATE OF",
            ),
            (no_key, "has_select_for_no_key_update", "FOR NO KEY UPDATE"),
        ] {
            if requested && !features.getattr(feature)?.is_truthy()? {
                let suffix = if option == "LIMIT/OFFSET" {
                    " with select_for_update"
                } else {
                    ""
                };
                return self.django_error(
                    "NotSupportedError",
                    &format!("{option} is not supported{suffix} on this database backend."),
                );
            }
        }
        let use_column = features
            .getattr(intern!(py, "select_for_update_of_column"))?
            .is_truthy()?;
        let mut clause = if no_key {
            " FOR NO KEY UPDATE"
        } else {
            " FOR UPDATE"
        }
        .to_owned();
        let targets = self.lock_targets(layout, &paths, use_column)?;
        if !targets.is_empty() {
            clause.push_str(" OF ");
            clause.push_str(&targets.join(", "));
        }
        if nowait {
            clause.push_str(" NOWAIT");
        }
        if skip {
            clause.push_str(" SKIP LOCKED");
        }
        Ok((
            clause,
            features
                .getattr(intern!(py, "for_update_after_from"))?
                .is_truthy()?,
        ))
    }
}
