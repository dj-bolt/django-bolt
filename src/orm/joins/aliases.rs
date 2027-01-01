//! Each filter() gets its own scope for reverse and many-to-many joins.
//! Compile the common case against the shared graph. Only clone the graph
//! if a later filter needs a second physical alias for a used relationship.

use super::{Joins, Predicate, Schema, Select};
use std::sync::Arc;

#[derive(Debug)]
pub(super) struct Aliases {
    // The externally visible schema remains the one guarded by Python.
    logical: Arc<Schema>,
    // Physical table / field number -> logical number, including the root.
    tables: Vec<usize>,
    fields: Vec<usize>,
}

impl Schema {
    pub fn extend_joins(current: &Arc<Self>, expanded: &Arc<Self>) -> Option<Arc<Self>> {
        let joins = expanded.joins.as_ref()?;
        let Some(aliases) = current.joins.as_ref().and_then(|j| j.aliases.as_deref()) else {
            return joins.extends(current).then(|| expanded.clone());
        };
        if !joins.extends(&aliases.logical) {
            return None;
        }
        // Keep all old physical indices stable. New paths attach to the
        // most recent physical alias for their logical parent.
        let mut tables = aliases.tables.clone();
        let old = aliases.logical.joins.as_ref()?.tables.len();
        tables.extend(old + 1..=joins.tables.len());
        Self::with_aliases(expanded, tables)
    }

    fn with_aliases(logical: &Arc<Self>, tables: Vec<usize>) -> Option<Arc<Self>> {
        let joins = logical.joins.as_ref()?;
        if tables.len() > u64::BITS as usize + 1 {
            return None;
        }
        let mut latest = vec![0; joins.tables.len() + 1];
        let mut links = Vec::with_capacity(tables.len() - 1);
        let mut fields: Vec<_> = (0..joins.root.fields.len()).collect();
        for (table, &source) in tables.iter().enumerate().skip(1) {
            let original = &joins.tables[source - 1];
            let mut link = original.link.clone();
            link.parent = latest[link.parent];
            latest[source] = table;
            fields.extend(original.offset..original.offset + link.child.fields.len());
            links.push(link);
        }
        let selected = joins.selected.iter().map(|&index| latest[index]).collect();
        let aliases = Aliases {
            logical: logical.clone(),
            tables,
            fields,
        };
        let mut schema =
            Self::from_links(&joins.root, links, selected, None, Some(Box::new(aliases)))?;
        schema.ordering.clone_from(&logical.ordering);
        for order in &mut schema.ordering {
            order.field = *schema.names.get(order.name.as_ref()?)?;
        }
        Some(Arc::new(schema))
    }

    pub fn lookup_field(&self, field: usize) -> usize {
        self.joins
            .as_ref()
            .and_then(|j| j.aliases.as_ref())
            .and_then(|a| a.fields.get(field))
            .copied()
            .unwrap_or(field)
    }
}

impl Joins {
    pub(super) fn trimmed_target(&self, field: usize) -> Option<&str> {
        let (graph, field) = match &self.aliases {
            Some(aliases) => (
                aliases.logical.joins.as_deref()?,
                *aliases.fields.get(field)?,
            ),
            None => (self, field),
        };
        graph
            .trimmed
            .iter()
            .find_map(|(index, target)| (*index == field).then_some(target.as_str()))
    }

    pub fn filter_paths(&self, predicate: &Predicate) -> Option<u64> {
        if self.many == 0 {
            return Some(0);
        }
        Some(self.requirements(predicate, false)?.0)
    }

    /// Return the subset of many-valued edges already in an older scope.
    pub fn repeated<'a>(
        &self,
        select: &Select,
        prior: impl Iterator<Item = &'a Predicate>,
        used: u64,
    ) -> Option<u64> {
        let many = used & self.many;
        if many == 0 {
            return Some(0);
        }
        let mut earlier = self.projection(select) | self.annotations(select);
        for predicate in prior {
            earlier |= self.requirements(predicate, false)?.0;
        }
        Some(earlier & many)
    }

    /// Tell if a filter joined a table again.
    pub fn repeats(&self) -> bool {
        self.aliases.is_some()
    }

    /// Return the same column on the newest alias of its table.
    pub fn newest(&self, field: usize, expanded: &Self) -> Option<usize> {
        let logical = match &self.aliases {
            Some(aliases) => *aliases.fields.get(field)?,
            None => field,
        };
        let fields = &expanded.aliases.as_ref()?.fields;
        fields.iter().rposition(|&source| source == logical)
    }

    pub fn duplicate(&self, schema: &Arc<Schema>, mut repeated: u64) -> Option<Arc<Schema>> {
        let (logical, mut tables) = match self.aliases.as_deref() {
            None => (schema, (0..=self.tables.len()).collect()),
            Some(aliases) => (&aliases.logical, aliases.tables.clone()),
        };
        let mut copy = 0u64;
        while repeated != 0 {
            let i = repeated.trailing_zeros() as usize;
            repeated &= repeated - 1;
            copy |= 1 << (tables[i + 1] - 1);
        }
        // Duplicate the suffix as a unit, including through-table joins.
        // An unused child still costs no SQL, but a later values() or
        // order_by() must follow the newest alias when resolving that path.
        for (i, table) in logical.joins.as_ref()?.tables.iter().enumerate() {
            if copy & (1 << i) != 0 {
                copy |= table.children;
                tables.push(i + 1);
            }
        }
        Schema::with_aliases(logical, tables)
    }
}
