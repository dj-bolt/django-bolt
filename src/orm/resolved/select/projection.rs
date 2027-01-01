//! A DISTINCT subquery must present only its public columns to the outer
//! expression. Extra ORDER BY columns remain visible to the inner SELECT.

use super::*;

impl<'py> Compiler<'py> {
    pub(super) fn visible_subquery(
        &self,
        layout: &Layout<'py>,
        body: Sql<'py>,
    ) -> Result<Sql<'py>> {
        let py = self.py;
        let mut sql = Sql::new("SELECT ");
        for (i, col) in layout.columns.iter().enumerate() {
            if i != 0 {
                sql.text.push_str(", ");
            }
            if let Some(alias) = &col.alias
                && !alias.is_empty()
            {
                sql.text.push_str("\"subquery\".");
                Self::quote_into(&mut sql.text, alias);
            } else {
                // Unaliased columns can belong to a joined table or expand a
                // composite key. Keep the original field metadata and only
                // replace the table qualifier on a private expression.
                if !matches!(self.kind(&col.expr)?.as_str(), "Col" | "ColPairs") {
                    return Err(Error::Unsupported);
                }
                let aliases = PyDict::new(py);
                aliases.set_item(
                    col.expr.getattr(intern!(py, "alias"))?,
                    intern!(py, "subquery"),
                )?;
                let expr = col
                    .expr
                    .call_method1(intern!(py, "relabeled_clone"), (aliases,))?;
                sql.append(self.expr(&expr)?);
            }
        }
        sql.text.push_str(" FROM (");
        sql.append(body);
        sql.text.push_str(") subquery");
        Ok(sql)
    }
}
