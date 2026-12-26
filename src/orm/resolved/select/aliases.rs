//! Query.clone() copies table_map but shares the alias lists inside it.
//! Isolate speculative joins. A successful Django SELECT retains the new
//! aliases for reuse while restoring each alias's previous reference count.

use super::*;

impl<'py> Compiler<'py> {
    pub(in super::super) fn detach_tables(&self, query: &Bound<'py, PyAny>) -> Result<()> {
        // Query.clone() only copies the outer table_map dictionary.
        // change_aliases() and new joins edit its lists in place.
        let tables = query
            .getattr(intern!(self.py, "table_map"))?
            .cast_into_exact::<PyDict>()?;
        for (name, aliases) in tables.iter() {
            let aliases = aliases.cast_exact::<PyList>()?;
            tables.set_item(name, aliases.get_slice(0, aliases.len()))?;
        }
        Ok(())
    }

    pub(in super::super) fn retain_aliases(&self) -> Result<()> {
        let py = self.py;
        let original = self.compiler.getattr(intern!(py, "query"))?;
        if original.is(&self.query) {
            return Ok(());
        }
        let counts = original.getattr(intern!(py, "alias_refcount"))?;
        let counts = counts.cast_exact::<PyDict>()?;
        let updated = self.query.getattr(intern!(py, "alias_refcount"))?;
        let updated = updated.cast_exact::<PyDict>()?;
        if updated.len() > counts.len() {
            for (name, _) in updated.iter() {
                if !counts.contains(&name)? {
                    counts.set_item(name, 0)?;
                }
            }
            for name in [intern!(py, "alias_map"), intern!(py, "table_map")] {
                let target = original.getattr(name)?;
                let source = self.query.getattr(name)?;
                target
                    .cast_exact::<PyDict>()?
                    .update(source.cast_exact::<PyDict>()?.as_mapping())?;
            }
        }
        let attrs = self.query.getattr(intern!(py, "__dict__"))?;
        let attrs = attrs.cast_exact::<PyDict>()?;
        for name in [intern!(py, "base_table"), intern!(py, "_lookup_joins")] {
            if let Some(value) = attrs.get_item(name)? {
                original.setattr(name, value)?;
            }
        }
        Ok(())
    }
}
