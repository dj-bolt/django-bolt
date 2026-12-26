//! Literal Django SQL templates. Interpolation uses Python's percent rules.
//! The SQL fragments are inserted as text and carry their own bindings.

use super::*;
use pyo3::types::{PyBool, PyFloat, PyInt};

pub(super) struct Template<'py> {
    text: Bound<'py, PyString>,
    pub(super) data: Bound<'py, PyDict>,
}

impl Template<'_> {
    pub(super) fn render(self) -> Result<String> {
        Ok(self.text.rem(self.data)?.extract()?)
    }
}

impl<'py> Compiler<'py> {
    pub(super) fn check_literal_context(&self, extra: &Bound<'py, PyDict>) -> Result<()> {
        if !self.literal_templates
            || extra.iter().any(|(key, value)| {
                !key.is_exact_instance_of::<PyString>()
                    || !(value.is_none()
                        || value.is_exact_instance_of::<PyString>()
                        || value.is_exact_instance_of::<PyInt>()
                        || value.is_exact_instance_of::<PyBool>()
                        || value.is_exact_instance_of::<PyFloat>())
            })
        {
            return Err(Error::Unsupported);
        }
        Ok(())
    }

    pub(super) fn expression_template(
        &self,
        node: &Bound<'py, PyAny>,
        standard: &str,
    ) -> Result<Option<Template<'py>>> {
        let py = self.py;
        let extra = node
            .getattr(intern!(py, "extra"))?
            .cast_into_exact::<PyDict>()?;
        if !extra.is_empty() {
            self.check_literal_context(&extra)?;
        }
        // Subquery kept the constructor template in extra until Django 6.0.
        // Newer versions move it onto each instance. Case still uses extra.
        let name = intern!(py, "template");
        let text = match extra.get_item(name)? {
            Some(value) => value,
            None => node.getattr(name)?,
        }
        .cast_into_exact::<PyString>()?;
        if text.to_str()? == standard && extra.is_empty() {
            return Ok(None);
        }
        if !self.literal_templates {
            return Err(Error::Unsupported);
        }
        Ok(Some(Template {
            text,
            data: extra.copy()?,
        }))
    }
}
