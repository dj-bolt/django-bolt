//! Resolve model columns and the position maps used by Django's RelatedPopulator.
//! Traverse relations in model order so column positions and join reuse agree
//! with the query's field masks, including multi-table inheritance.

use super::*;
use pyo3::types::{PyCFunction, PyIterator, PySet, PyType};

impl<'py> Compiler<'py> {
    pub(super) fn default_columns(
        &self,
        mask: &Bound<'py, PyAny>,
    ) -> Result<Vec<Bound<'py, PyAny>>> {
        let opts = self.query.call_method0(intern!(self.py, "get_meta"))?;
        if opts.is_none() {
            return Ok(Vec::new());
        }
        let alias = self
            .query
            .call_method0(intern!(self.py, "get_initial_alias"))?;
        self.model_columns(mask, &opts, &alias, None)
    }

    fn model_columns(
        &self,
        mask: &Bound<'py, PyAny>,
        opts: &Bound<'py, PyAny>,
        alias: &Bound<'py, PyAny>,
        from_parent: Option<&Bound<'py, PyAny>>,
    ) -> Result<Vec<Bound<'py, PyAny>>> {
        let py = self.py;
        let fields = opts.getattr(intern!(py, "concrete_fields"))?;
        let selected = if mask.is_truthy()? {
            // A composite primary key in an only() mask selects its components.
            let unnest = self.kinds.get_item("unnest")?.ok_or(Error::Unsupported)?;
            let flat = unnest.call1((mask,))?;
            Some(PySet::new(py, flat.cast::<PyList>()?.iter())?)
        } else {
            None
        };
        let parent = match from_parent {
            Some(model) => Some(
                model
                    .getattr(intern!(py, "_meta"))?
                    .getattr(intern!(py, "concrete_model"))?
                    .cast_into::<PyType>()?,
            ),
            None => None,
        };
        let model = opts.getattr(intern!(py, "model"))?;
        let mut columns = Vec::with_capacity(fields.len()?);
        let mut seen = None;
        for field in fields.try_iter()? {
            let field = field?;
            if let Some(mask) = &selected
                && !mask.contains(&field)?
            {
                continue;
            }
            let owner = field
                .getattr(intern!(py, "model"))?
                .getattr(intern!(py, "_meta"))?
                .getattr(intern!(py, "concrete_model"))?;
            let table = if owner.is(&model) {
                alias.clone()
            } else {
                if let Some(parent) = &parent
                    && parent.is_subclass(&owner)?
                {
                    // A parent-to-child traversal already selected this field.
                    continue;
                }
                if seen.is_none() {
                    let parents = PyDict::new(py);
                    parents.set_item(py.None(), alias)?;
                    seen = Some(parents);
                }
                self.query.call_method1(
                    intern!(py, "join_parent_model"),
                    (opts, &owner, alias, seen.as_ref()),
                )?
            };
            columns.push(field.call_method1(intern!(py, "get_col"), (table,))?);
        }
        Ok(columns)
    }

    pub(super) fn related(
        &self,
        mask: &Bound<'py, PyAny>,
        columns: &mut Vec<(Bound<'py, PyAny>, Option<String>)>,
        info: &Bound<'py, PyDict>,
    ) -> Result<()> {
        let py = self.py;
        let selection = self.query.getattr(intern!(py, "select_related"))?;
        let requested = if selection.is_instance_of::<PyDict>() {
            Some(selection.cast_into::<PyDict>()?)
        } else {
            None
        };
        let mut traversal = Related {
            compiler: self,
            columns,
            max_depth: self.query.getattr(intern!(py, "max_depth"))?.extract()?,
            descend: self
                .kinds
                .get_item("select_related_descend")?
                .ok_or(Error::Unsupported)?,
            noop: PyCFunction::new_closure(py, Some(c"noop"), None, |_, _| ())?.into_any(),
        };
        traversal.walk(Path {
            opts: self.query.call_method0(intern!(py, "get_meta"))?,
            alias: self.query.call_method0(intern!(py, "get_initial_alias"))?,
            requested,
            mask: mask.clone().cast_into::<PyDict>()?,
            info: info.clone(),
            depth: 1,
        })
    }
}

struct Related<'a, 'py> {
    compiler: &'a Compiler<'py>,
    columns: &'a mut Vec<(Bound<'py, PyAny>, Option<String>)>,
    max_depth: usize,
    descend: Bound<'py, PyAny>,
    noop: Bound<'py, PyAny>,
}

struct Path<'py> {
    opts: Bound<'py, PyAny>,
    alias: Bound<'py, PyAny>,
    requested: Option<Bound<'py, PyDict>>,
    mask: Bound<'py, PyDict>,
    info: Bound<'py, PyDict>,
    depth: usize,
}

#[derive(Clone, Copy, PartialEq, Eq)]
enum Direction {
    Forward,
    Reverse,
    Filtered,
}

// Resume the parent's iterator after its child's entire subtree. Resolving
// sibling joins eagerly would change alias numbers, masks, and error order.
struct Frame<'py> {
    path: Path<'py>,
    children: Bound<'py, PyList>,
    pending: Option<Bound<'py, PySet>>,
    direction: Direction,
    items: Bound<'py, PyIterator>,
}

fn submask<'py>(mask: &Bound<'py, PyDict>, key: &Bound<'py, PyAny>) -> Result<Bound<'py, PyDict>> {
    match mask.get_item(key)? {
        Some(value) if !value.is_none() => Ok(value.cast_into::<PyDict>()?),
        _ => Ok(PyDict::new(mask.py())),
    }
}

impl<'py> Related<'_, 'py> {
    fn choices(&self, path: &Path<'py>) -> Result<String> {
        let py = self.compiler.py;
        let mut names = Vec::<String>::new();
        for item in path.opts.getattr(intern!(py, "fields"))?.try_iter()? {
            let field = item?;
            if field.getattr(intern!(py, "is_relation"))?.is_truthy()? {
                names.push(field.getattr(intern!(py, "name"))?.extract()?);
            }
        }
        for item in path
            .opts
            .getattr(intern!(py, "related_objects"))?
            .try_iter()?
        {
            let field = item?.getattr(intern!(py, "field"))?;
            if field.getattr(intern!(py, "unique"))?.is_truthy()? {
                names.push(
                    field
                        .call_method0(intern!(py, "related_query_name"))?
                        .extract()?,
                );
            }
        }
        let filtered = self
            .compiler
            .query
            .getattr(intern!(py, "_filtered_relations"))?;
        for name in filtered.try_iter()? {
            names.push(name?.extract()?);
        }
        Ok(if names.is_empty() {
            "(none)".to_owned()
        } else {
            names.join(", ")
        })
    }

    fn walk(&mut self, root: Path<'py>) -> Result<()> {
        let Some(root) = self.frame(root)? else {
            return Ok(());
        };
        let mut stack = vec![root];
        while let Some(parent) = stack.last_mut() {
            let Some(child) = self.next_child(parent)? else {
                stack.pop();
                continue;
            };
            if let Some(frame) = self.frame(child)? {
                // Only a cycle through the current selection dictionaries is
                // invalid. Self joins and shared sibling masks are legitimate.
                if let Some(requested) = &frame.path.requested
                    && stack.iter().any(|parent| {
                        parent
                            .path
                            .requested
                            .as_ref()
                            .is_some_and(|p| p.is(requested))
                    })
                {
                    return Err(Error::Unsupported);
                }
                stack.push(frame);
            }
        }
        Ok(())
    }

    fn frame(&self, path: Path<'py>) -> Result<Option<Frame<'py>>> {
        let py = self.compiler.py;
        let children = PyList::empty(py);
        path.info
            .set_item(intern!(py, "related_klass_infos"), &children)?;
        if path.requested.is_none() && path.depth > self.max_depth {
            return Ok(None);
        }
        let pending = path
            .requested
            .as_ref()
            .map(|m| PySet::new(py, m.keys().iter()))
            .transpose()?;
        if pending.as_ref().is_some_and(|names| names.is_empty()) {
            return Ok(None);
        }
        let items = path.opts.getattr(intern!(py, "fields"))?.try_iter()?;
        Ok(Some(Frame {
            path,
            children,
            pending,
            direction: Direction::Forward,
            items,
        }))
    }

    fn next_child(&mut self, frame: &mut Frame<'py>) -> Result<Option<Path<'py>>> {
        let py = self.compiler.py;
        let path = &frame.path;
        let children = &frame.children;
        if frame.direction == Direction::Forward {
            let restricted = path.requested.is_some();
            for field in frame.items.by_ref() {
                let field = field?;
                let name = field.getattr(intern!(py, "name"))?;
                if let Some(names) = &frame.pending {
                    if !names.discard(&name)? {
                        continue;
                    }
                    if !field.getattr(intern!(py, "is_relation"))?.is_truthy()? {
                        return self.compiler.django_error(
                            "FieldError",
                            &format!(
                                "Non-relational field given in select_related: '{}'. Choices are: {}",
                                name.extract::<String>()?,
                                self.choices(path)?,
                            ),
                        );
                    }
                }
                if self
                    .descend
                    .call1((&field, restricted, path.requested.as_ref(), &path.mask))?
                    .is_truthy()?
                {
                    return self
                        .append(path, children, &name, &field, Direction::Forward)
                        .map(Some);
                }
            }
            if frame.pending.as_ref().is_none_or(|names| names.is_empty()) {
                return Ok(None);
            }
            frame.direction = Direction::Reverse;
            frame.items = path
                .opts
                .getattr(intern!(py, "related_objects"))?
                .try_iter()?;
        }
        let (Some(requested), Some(pending)) = (&path.requested, &frame.pending) else {
            return Ok(None);
        };
        if frame.direction == Direction::Reverse {
            for relation in frame.items.by_ref() {
                let relation = relation?;
                let field = relation.getattr(intern!(py, "field"))?;
                if !field.getattr(intern!(py, "unique"))?.is_truthy()?
                    || relation.getattr(intern!(py, "many_to_many"))?.is_truthy()?
                    || !self
                        .descend
                        .call1((&relation, true, requested, &path.mask))?
                        .is_truthy()?
                {
                    continue;
                }
                let name = field.call_method0(intern!(py, "related_query_name"))?;
                pending.discard(&name)?;
                return self
                    .append(path, children, &name, &relation, Direction::Reverse)
                    .map(Some);
            }
            if path.depth == 1 && !pending.is_empty() {
                frame.direction = Direction::Filtered;
                frame.items = requested.keys().try_iter()?;
            }
        }
        if frame.direction == Direction::Filtered {
            let filtered = self
                .compiler
                .query
                .getattr(intern!(py, "_filtered_relations"))?;
            for name in frame.items.by_ref() {
                let name = name?;
                if filtered.contains(&name)? {
                    pending.discard(&name)?;
                    return self
                        .append(path, children, &name, &name, Direction::Filtered)
                        .map(Some);
                }
            }
        }
        if !pending.is_empty() {
            let invalid = pending
                .iter()
                .map(|name| Ok(format!("'{}'", name.extract::<String>()?)))
                .collect::<PyResult<Vec<_>>>()?;
            return self.compiler.django_error(
                "FieldError",
                &format!(
                    "Invalid field name(s) given in select_related: {}. Choices are: {}",
                    invalid.join(", "),
                    self.choices(path)?,
                ),
            );
        }
        Ok(None)
    }

    fn append(
        &mut self,
        parent: &Path<'py>,
        children: &Bound<'py, PyList>,
        name: &Bound<'py, PyAny>,
        relation: &Bound<'py, PyAny>,
        direction: Direction,
    ) -> Result<Path<'py>> {
        let py = self.compiler.py;
        let join = self.compiler.query.call_method1(
            intern!(py, "setup_joins"),
            (PyList::new(py, [name])?, &parent.opts, &parent.alias),
        )?;
        let aliases = join.getattr(intern!(py, "joins"))?;
        let alias = aliases.get_item(-1)?;
        let cached = intern!(py, "set_cached_value");
        let (field, model, mask_key, local, remote) = match direction {
            Direction::Forward => {
                let target = relation.getattr(intern!(py, "remote_field"))?;
                let remote = if relation.getattr(intern!(py, "unique"))?.is_truthy()? {
                    target.getattr(cached)?
                } else {
                    self.noop.clone()
                };
                (
                    relation.clone(),
                    target.getattr(intern!(py, "model"))?,
                    relation.clone(),
                    relation.getattr(cached)?,
                    remote,
                )
            }
            Direction::Reverse => {
                let field = relation.getattr(intern!(py, "field"))?;
                let remote = field.getattr(cached)?;
                (
                    field,
                    relation.getattr(intern!(py, "related_model"))?,
                    relation.clone(),
                    relation.getattr(cached)?,
                    remote,
                )
            }
            Direction::Filtered => {
                let field = join.getattr(intern!(py, "final_field"))?;
                let model = join
                    .getattr(intern!(py, "opts"))?
                    .getattr(intern!(py, "model"))?;
                let key = (name, &field).into_pyobject(py)?.into_any();
                let setters = self.filtered_setters(name, &field, aliases.len()? <= 2)?;
                (field, model, key, setters.0, setters.1)
            }
        };
        let mask = submask(&parent.mask, &mask_key)?;
        let opts = model.getattr(intern!(py, "_meta"))?;
        let owner = parent.opts.getattr(intern!(py, "model"))?;
        let reverse = direction != Direction::Forward;
        let from_parent =
            reverse && !model.is(&owner) && model.cast::<PyType>()?.is_subclass(&owner)?;
        let columns =
            self.compiler
                .model_columns(&mask, &opts, &alias, reverse.then_some(&owner))?;
        let positions = PyList::empty(py);
        if from_parent {
            // Inherit all ancestor positions before visiting grandchildren.
            let inherited = parent
                .info
                .get_item("select_fields")?
                .ok_or(Error::Unsupported)?;
            positions.call_method1(intern!(py, "extend"), (inherited,))?;
        }
        for column in columns {
            positions.append(self.columns.len())?;
            self.columns.push((column, None));
        }
        let info = PyDict::new(py);
        info.set_item(intern!(py, "model"), model)?;
        info.set_item(intern!(py, "field"), field)?;
        info.set_item(intern!(py, "reverse"), reverse)?;
        info.set_item(intern!(py, "local_setter"), local)?;
        info.set_item(intern!(py, "remote_setter"), remote)?;
        info.set_item(intern!(py, "from_parent"), from_parent)?;
        info.set_item(intern!(py, "select_fields"), positions)?;
        children.append(&info)?;
        Ok(Path {
            opts,
            alias,
            requested: parent
                .requested
                .as_ref()
                .map(|m| submask(m, name))
                .transpose()?,
            mask,
            info,
            depth: parent.depth + 1,
        })
    }

    fn filtered_setters(
        &self,
        name: &Bound<'py, PyAny>,
        field: &Bound<'py, PyAny>,
        direct: bool,
    ) -> Result<(Bound<'py, PyAny>, Bound<'py, PyAny>)> {
        let py = self.compiler.py;
        let local = if direct {
            let field = field.clone().unbind();
            PyCFunction::new_closure(
                py,
                Some(c"cache_relation"),
                None,
                move |args, _| -> PyResult<()> {
                    let related = args.get_item(1)?;
                    if related.is_truthy()? {
                        field
                            .bind(args.py())
                            .getattr("remote_field")?
                            .call_method1("set_cached_value", (related, args.get_item(0)?))?;
                    }
                    Ok(())
                },
            )?
            .into_any()
        } else {
            self.noop.clone()
        };
        let key = name.clone().cast_into::<PyString>()?.unbind();
        let remote = PyCFunction::new_closure(
            py,
            Some(c"set_relation"),
            None,
            move |args, _| -> PyResult<()> {
                args.get_item(1)?
                    .setattr(key.bind(args.py()), args.get_item(0)?)
            },
        )?;
        Ok((local, remote.into_any()))
    }
}
