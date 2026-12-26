//! Compile relation paths once per schema. Each query references a subset
//! of that graph. Its predicates determine which joins can discard NULLs.

mod aliases;
mod exclude;
use aliases::Aliases;
pub(super) use exclude::Exclusion;

use std::collections::HashMap;
use std::fmt::Write;
use std::sync::Arc;

use super::annotations::{ALIAS, Comparison, Condition};
use super::plan::{Connector, Field, Op, Order, Predicate, Schema, Select, Source, Terminal};

/// Builder operations that resolve aliases before SQL compilation.
/// Ordering and select_related are deferred until the compiler runs.
pub(super) enum JoinStep<'a> {
    Filter(&'a Predicate),
    Project(&'a [usize]),
    Annotate(&'a std::ops::Range<usize>),
    Compare(&'a Comparison),
}

/// A Django relationship. Field numbers are local to their respective tables.
/// Empty paths are the intermediate tables of many-to-many relationships.
#[derive(Clone, Debug)]
pub(super) struct Link {
    pub path: String,
    pub parent: usize,
    pub left: usize,
    pub right: usize,
    pub reverse: bool,
    pub many: bool,
    pub child: Arc<Schema>,
    pub ordering: Vec<String>,
}

#[derive(Debug)]
struct Table {
    link: Link,
    alias: String,
    offset: usize,
    sql: String,
    nullable: bool,
    children: u64,
}

impl Connector {
    /// Return the masks Django's JoinPromoter demotes to INNER and
    /// promotes to OUTER. Positive XOR leaves all child decisions in place.
    fn join_votes(self, negated: bool, any: u64, all: u64) -> (u64, u64) {
        match (self, negated) {
            (Self::And, false) | (Self::Or | Self::Xor, true) => (any, 0),
            (Self::Or, false) | (Self::And, true) => (any & all, any & !all),
            (Self::Xor, false) => (0, 0),
        }
    }
}

#[derive(Default)]
struct JoinState {
    seen: u64,
    outer: u64,
}

#[derive(Debug)]
pub(super) struct Joins {
    root: Arc<Schema>,
    aliases: Option<Box<Aliases>>,
    pub(super) trimmed: Vec<(usize, String)>,
    selected: Vec<usize>,
    tables: Vec<Table>,
    /// Bit i represents the i-th join. Each column depends on the entire
    /// path to its table except where a forward key can use its local column.
    paths: Vec<u64>,
    /// Query.build_filter() votes before it trims forward joins.
    votes: Vec<u64>,
    /// Nullability of the actual column without its joins.
    nullable: Vec<bool>,
    /// A bare reverse relation or M2M resolves to the target PK for SQL
    /// but obtains its RelatedLookup classes from the connecting FK.
    lookups: HashMap<String, usize>,
    /// The related model's Meta.ordering applies to bare relation names.
    /// A missing entry inside the map denotes unsupported ordering.
    orderings: HashMap<String, Option<Vec<Order>>>,
    many: u64,
    related: u64,
    pub related_columns: String,
    pub related_groups: String,
}

impl Schema {
    pub fn width(&self) -> usize {
        self.joins
            .as_ref()
            .map_or(self.fields.len(), |j| j.root.fields.len())
    }

    pub fn join_graph(
        root: &Arc<Self>,
        links: Vec<Link>,
        selected: Vec<usize>,
        ordering: Option<Vec<String>>,
    ) -> Option<Self> {
        Self::from_links(root, links, selected, ordering, None)
    }

    /// Rebuild the graph on the aliased root of a subquery.
    pub(super) fn rename_joins(&self, prefix: char, start: usize) -> Option<Arc<Self>> {
        let joins = self.joins.as_ref()?;
        // Django numbers the aliases of a repeated join in filter order.
        if joins.aliases.is_some() || !joins.selected.is_empty() {
            return None;
        }
        let root = if start == 0 {
            joins
                .root
                .scoped(super::scope::level(&prefix.to_string())?)?
        } else {
            joins.root.renamed(prefix, start)?
        };
        let links = joins.tables.iter().map(|table| table.link.clone());
        let mut schema = Self::from_links(&root, links.collect(), vec![], None, None)?;
        schema.ordering.clone_from(&self.ordering);
        Some(Arc::new(schema))
    }

    fn from_links(
        root: &Arc<Self>,
        links: Vec<Link>,
        selected: Vec<usize>,
        ordering: Option<Vec<String>>,
        aliases: Option<Box<Aliases>>,
    ) -> Option<Self> {
        if root.joins.is_some() || links.len() > u64::BITS as usize {
            return None;
        }
        let mut schema = (**root).clone();
        let mut joins = Joins {
            root: root.clone(),
            aliases,
            trimmed: Vec::new(),
            selected,
            tables: Vec::with_capacity(links.len()),
            paths: vec![0; root.fields.len()],
            votes: vec![0; root.fields.len()],
            nullable: root.fields.iter().map(|field| field.nullable).collect(),
            lookups: HashMap::new(),
            orderings: HashMap::new(),
            many: 0,
            related: 0,
            related_columns: String::new(),
            related_groups: String::new(),
        };
        let mut aliases = vec![root.table.clone()];
        let mut paths = vec![0u64];
        let mut nullable = vec![false];
        let mut offsets = vec![0];
        for (i, link) in links.into_iter().enumerate() {
            let parent = if link.parent == 0 {
                root
            } else {
                &joins.tables.get(link.parent - 1)?.link.child
            };
            let child = &link.child;
            let left = parent.fields.get(link.left)?;
            let right = child.fields.get(link.right)?;
            if child.joins.is_some()
                || left.kind != right.kind
                || (!link.path.is_empty()
                    && !link.path.split("__").all(|s| {
                        !s.is_empty() && s.chars().all(|c| c.is_alphanumeric() || c == '_')
                    }))
            {
                return None;
            }
            let bit = 1u64 << i;
            if link.many {
                joins.many |= bit;
            }
            let path = paths[link.parent] | bit;
            if !link.reverse {
                joins.votes[offsets[link.parent] + link.left] = path;
            }
            let optional = link.reverse || left.nullable;
            let path_nullable = optional || nullable[link.parent];
            let mut sql = child.table.clone();
            let alias = if let Some((prefix, start)) = root.prefix {
                // Query.bump_prefix() numbers all aliases of a subquery.
                let name = root.features.alias(prefix, start + i + 1);
                write!(sql, " {name}").unwrap();
                name
            } else if aliases.contains(&child.table) {
                let name = if root.features.quote_join_aliases {
                    format!(r#""T{}""#, i + 2)
                } else {
                    format!("T{}", i + 2)
                };
                if aliases.contains(&name) || aliases.contains(&format!(r#""t{}""#, i + 2)) {
                    return None;
                }
                write!(sql, " {name}").unwrap();
                name
            } else {
                child.table.clone()
            };
            let source = format!(r#"{}."{}""#, aliases[link.parent], left.column);
            write!(sql, r#" ON ({source} = {alias}."{}")"#, right.column).unwrap();

            let offset = schema.fields.len();
            offsets.push(offset);
            if !link.path.is_empty() {
                let through =
                    link.parent != 0 && joins.tables[link.parent - 1].link.path.is_empty();
                if link.reverse || through {
                    let lookup = if link.reverse {
                        offset + link.right
                    } else {
                        offsets[link.parent] + link.left
                    };
                    let target = if through {
                        link.right
                    } else {
                        child.pk_order.field
                    };
                    if schema
                        .names
                        .insert(link.path.clone(), offset + target)
                        .is_some()
                        && joins.aliases.is_none()
                    {
                        return None;
                    }
                    joins.lookups.insert(link.path.clone(), lookup);
                }
                for (name, &index) in &child.names {
                    if schema
                        .names
                        .insert(format!("{}__{name}", link.path), offset + index)
                        .is_some()
                        && joins.aliases.is_none()
                    {
                        return None;
                    }
                }
            }
            for (index, field) in child.fields.iter().enumerate() {
                let mut field = field.clone();
                field.name = format!("{}__{}", link.path, field.name);
                field.attname = format!("{}__{}", link.path, field.attname);
                joins.votes.push(path);
                if !link.reverse && index == link.right {
                    joins.nullable.push(left.nullable);
                    // Django trims the last forward join for author__pk,
                    // including when the source is a through table.
                    schema.columns.push(source.clone());
                    joins.paths.push(paths[link.parent]);
                    field.nullable = nullable[link.parent] || left.nullable;
                } else {
                    joins.nullable.push(field.nullable);
                    schema
                        .columns
                        .push(format!(r#"{alias}."{}""#, field.column));
                    joins.paths.push(path);
                    field.nullable |= path_nullable;
                }
                schema.fields.push(field);
            }
            paths.push(path);
            nullable.push(path_nullable);
            aliases.push(alias.clone());
            if link.parent != 0 {
                joins.tables[link.parent - 1].children |= bit;
            }
            joins.tables.push(Table {
                link,
                alias,
                offset,
                sql,
                nullable: optional,
                children: 0,
            });
        }
        for &index in &joins.selected {
            let table = joins.tables.get(index.checked_sub(1)?)?;
            joins.related |= paths[index];
            let child = &table.link.child;
            // Django groups selected related objects by their own primary
            // keys. This must use the joined key even for a forward link.
            let pk = &child.fields[child.pk_order.field].column;
            write!(joins.related_groups, r#", {}."{pk}""#, aliases[index]).unwrap();
            for field in &child.fields {
                write!(
                    joins.related_columns,
                    r#", {}."{}""#,
                    aliases[index], field.column
                )
                .unwrap();
            }
        }
        joins.prepare_orderings(&mut schema, &paths);
        schema.joins = Some(Arc::new(joins));
        if let Some(keys) = ordering {
            schema.ordering = schema.orders(keys, None)?;
        }
        Some(schema)
    }
}

impl Joins {
    /// Compile related Meta.ordering once, after all public field numbers are fixed.
    fn prepare_orderings(&mut self, schema: &mut Schema, paths: &[u64]) {
        for (table, &path) in self.tables.iter().zip(&paths[1..]) {
            let link = &table.link;
            if link.path.is_empty() {
                continue;
            }
            let mut joined_target = None;
            let expanded = link
                .ordering
                .iter()
                .map(|key| {
                    let descending = key.starts_with('-');
                    let suffix = key.strip_prefix('-').unwrap_or(key);
                    let name = format!("{}__{suffix}", link.path);
                    let field = schema.find(&name)?;
                    let attr = &schema.fields[field];
                    // Recursive ordering by another relation or a cycle needs
                    // Django's full ordering resolver.
                    if (attr.name != attr.attname && attr.name == name)
                        || self.lookups.contains_key(&name)
                    {
                        return None;
                    }
                    // find_ordering_name() recurses from the joined alias.
                    // Ordering by "author" with Meta.ordering = ["pk"] uses
                    // author.id, while an explicit "author__pk" can trim the
                    // join to the local FK. Keep the two SQL columns distinct
                    // for join selection, DISTINCT and GROUP BY.
                    let field = if !link.reverse && field == table.offset + link.right {
                        *joined_target.get_or_insert_with(|| {
                            // Ordering slots follow all addressable fields. They
                            // never participate in lookup or projection binding.
                            let index = schema.fields.len();
                            let target = &schema.fields[field];
                            schema
                                .columns
                                .push(format!(r#"{}."{}""#, table.alias, target.column));
                            schema.fields.push(target.clone());
                            self.paths.push(path);
                            self.votes.push(path);
                            self.nullable.push(link.child.fields[link.right].nullable);
                            index
                        })
                    } else {
                        field
                    };
                    Some(Order::new(None, field, descending))
                })
                .collect();
            self.orderings.insert(link.path.clone(), expanded);
        }
    }

    pub fn lookup(&self, name: &str) -> Option<usize> {
        self.lookups.get(name).copied()
    }

    pub fn can_order(&self, name: &str, relation: bool) -> bool {
        self.orderings.get(name).map_or(!relation, Option::is_some)
    }

    pub fn expand_order(&self, select: &Select, order: &[Order]) -> Option<Vec<Order>> {
        let mut result = None;
        for (i, key) in order.iter().enumerate() {
            let name = key.name.as_ref().filter(|_| key.is_name());
            let items = name.and_then(|name| self.orderings.get(name)?.as_ref());
            // A projected alias takes precedence over related Meta.ordering.
            if let (Some(items), Some(name)) = (items, name)
                && !items.is_empty()
                && !select
                    .projection
                    .as_ref()
                    .is_some_and(|p| p.names.contains(name))
            {
                let result = result.get_or_insert_with(|| order[..i].to_vec());
                result.extend(items.iter().map(|item| Order {
                    descending: item.descending ^ key.descending,
                    ..item.clone()
                }));
            } else if let Some(result) = &mut result {
                result.push(key.clone());
            }
        }
        result
    }

    /// Reused predicates store column numbers, so only append tables.
    pub fn extends(&self, schema: &Arc<Schema>) -> bool {
        let Some(old) = &schema.joins else {
            return Arc::ptr_eq(schema, &self.root);
        };
        Arc::ptr_eq(&old.root, &self.root)
            && self.tables.len() >= old.tables.len()
            && self.tables.iter().zip(&old.tables).all(|(a, b)| {
                let (a, b) = (&a.link, &b.link);
                a.path == b.path
                    && a.parent == b.parent
                    && a.left == b.left
                    && a.right == b.right
                    && a.reverse == b.reverse
                    && a.many == b.many
                    && Arc::ptr_eq(&a.child, &b.child)
            })
    }

    /// Django resolves each new filter using the join types left by earlier
    /// filters. In particular, an INNER join no longer requires a null guard
    /// for a non-null column. New paths still start with their own nullability.
    pub fn prepare_filter<'a>(
        &self,
        expr: &mut Predicate,
        select: Option<&Select>,
        previous: impl Iterator<Item = JoinStep<'a>> + Clone,
        check_guards: bool,
    ) -> Option<()> {
        // An aggregate FILTER resolves its Q against the joined rows.
        // Only queryset filters split negated multi-valued lookups.
        let split = select.is_some() && self.many != 0 && Self::may_split(expr);
        if !check_guards && !split {
            return Some(());
        }
        let mut state = JoinState::default();
        if let Some(select) = select {
            if split {
                self.split_exclude(expr, select, previous.clone())?;
                if !check_guards {
                    return Some(());
                }
            }
            let predicates = previous.filter_map(|step| match step {
                JoinStep::Filter(predicate) => Some(predicate),
                _ => None,
            });
            let (used, required) = self.existing(select, predicates)?;
            self.promote(used & !required, &mut state);
            state.seen = used | required;
        }
        self.apply_votes(expr, false, &mut state);
        Some(())
    }

    fn promote(&self, mut aliases: u64, state: &mut JoinState) {
        while aliases != 0 {
            let i = aliases.trailing_zeros() as usize;
            let bit = 1u64 << i;
            aliases &= !bit;
            let table = &self.tables[i];
            let parent = table.link.parent;
            let parent_outer = parent != 0 && state.outer & (1u64 << (parent - 1)) != 0;
            if state.outer & bit == 0 && (table.nullable || parent_outer) {
                state.outer |= bit;
                aliases |= table.children & state.seen;
            }
        }
    }

    fn apply_votes(&self, expr: &mut Predicate, negated: bool, state: &mut JoinState) -> u64 {
        match expr {
            Predicate::Exists(_) => 0,
            Predicate::Subquery(test) => {
                self.promote(test.paths & !state.seen, state);
                state.seen |= test.paths;
                0
            }
            Predicate::Comparison(test) => {
                let paths = self.path(test.field) | test.rhs_paths();
                self.promote(paths & !state.seen, state);
                state.seen |= paths;
                if test.field >= ALIAS {
                    return 0;
                }
                if negated
                    && !self.nullable[test.field]
                    && self.paths[test.field] & state.outer == 0
                {
                    test.guard = false;
                }
                if negated {
                    0
                } else {
                    self.votes[test.field] | test.rhs_paths()
                }
            }
            Predicate::Test {
                field, op, guard, ..
            } => {
                if *field >= ALIAS {
                    return 0;
                }
                let path = self.votes[*field];
                self.promote(path & !state.seen, state);
                state.seen |= path;
                if negated && !self.nullable[*field] && self.paths[*field] & state.outer == 0 {
                    *guard = false;
                    if *op == Op::InOrNull {
                        *op = Op::In;
                    }
                }
                if (*op == Op::IsNull) == negated {
                    path
                } else {
                    0
                }
            }
            Predicate::Group {
                negated: invert,
                connector,
                children,
            } => {
                let negated = negated ^ *invert;
                let mut any = 0;
                let mut all = u64::MAX;
                for child in children {
                    let vote = self.apply_votes(child, negated, state);
                    any |= vote;
                    all &= vote;
                }
                let (required, optional) = connector.join_votes(negated, any, all);
                self.promote(optional, state);
                state.outer &= !required;
                required
            }
        }
    }

    /// Compare this plan with the joins of a live query, in alias order. Each
    /// pair tells if the join is active, and if it is an INNER JOIN. They
    /// precede the joins that the compiler adds for SELECT or ORDER BY. A live
    /// alias can outlast the predicate that created it.
    pub(super) fn matches_existing<'a>(
        &self,
        select: &Select,
        filters: impl Iterator<Item = &'a Predicate>,
        joins: &[(bool, bool)],
    ) -> bool {
        let Some((used, required)) = self.existing(select, filters) else {
            return false;
        };
        if joins.len() > self.tables.len() {
            return false;
        }
        let (mut active, mut outer) = (0u64, 0u64);
        for (i, (&(live, inner), table)) in joins.iter().zip(&self.tables).enumerate() {
            let bit = 1u64 << i;
            if self.outer(table, required & bit != 0, outer) {
                outer |= bit;
            }
            if live {
                active |= bit;
            }
            if inner == (outer & bit != 0) {
                return false;
            }
        }
        used == active
    }

    fn outer(&self, table: &Table, required: bool, outer: u64) -> bool {
        let parent = table.link.parent;
        parent != 0 && outer & (1u64 << (parent - 1)) != 0 || table.nullable && !required
    }

    /// Nested groups update joins before their parent receives any votes.
    /// A child AND inside XOR can therefore require an INNER join even
    /// though the XOR itself passes no votes to its parent.
    fn requirements(&self, expr: &Predicate, negated: bool) -> Option<(u64, u64)> {
        let mut inner = 0;
        let (used, votes) = self.collect_votes(expr, negated, &mut inner)?;
        Some((used, inner | votes))
    }

    fn collect_votes(
        &self,
        expr: &Predicate,
        negated: bool,
        inner: &mut u64,
    ) -> Option<(u64, u64)> {
        match expr {
            Predicate::Comparison(test) => {
                let paths = self.path(test.field) | test.rhs_paths();
                let votes = if negated || test.field >= ALIAS {
                    0
                } else {
                    self.votes[test.field] | test.rhs_paths()
                };
                Some((paths, votes))
            }
            Predicate::Exists(e) => {
                let path = self.path(e.outer) | e.nullable.map_or(0, |field| self.path(field));
                Some((path, 0))
            }
            // Django joins the path of an OuterRef(), but gives it no vote.
            Predicate::Subquery(test) => Some((test.paths, 0)),
            Predicate::Test { field, op, .. } => {
                if *field >= ALIAS {
                    return Some((0, 0));
                }
                let path = *self.paths.get(*field)?;
                let required = if negated {
                    *op == Op::IsNull
                } else {
                    *op != Op::IsNull
                };
                Some((path, if required { self.votes[*field] } else { 0 }))
            }
            Predicate::Group {
                negated: invert,
                connector,
                children,
            } => {
                let negated = negated ^ invert;
                let mut used = 0;
                let mut any = 0;
                let mut all = u64::MAX;
                for child in children {
                    let (path, needs) = self.collect_votes(child, negated, inner)?;
                    used |= path;
                    any |= needs;
                    all &= needs;
                }
                let (required, optional) = connector.join_votes(negated, any, all);
                *inner = (*inner & !optional) | required;
                Some((used, required))
            }
        }
    }

    /// The joins of one condition in an expression.
    pub fn condition_paths(&self, predicate: &Predicate) -> Option<u64> {
        Some(self.requirements(predicate, false)?.0)
    }

    /// Resolve one condition of an annotation. Return the INNER joins that it makes OUTER.
    /// Django votes on the joins of the condition, then promotes the joins that it requires.
    pub fn promoted<'a>(
        &self,
        fields: &[Field],
        select: &Select,
        previous: impl Iterator<Item = &'a Predicate>,
        condition: &Predicate,
    ) -> Option<u64> {
        let (used, required) = self.existing(select, previous)?;
        let mut state = JoinState::default();
        self.promote(used & !required, &mut state);
        state.seen = used | required;
        let before = state.outer;
        let mut resolved = condition.clone();
        let votes = self.apply_votes(&mut resolved, false, &mut state);
        self.promote(votes, &mut state);
        // Django must compile a condition that leaves a new INNER join,
        // or that needs no null test because an earlier filter made a join INNER.
        (before & !state.outer == 0 && Self::same_guards(fields, &resolved, condition))
            .then_some(state.outer & !before)
    }

    /// Tell if two states of a condition render the same null tests.
    fn same_guards(fields: &[Field], left: &Predicate, right: &Predicate) -> bool {
        let same =
            |field: usize, left, right| left == right || field >= ALIAS || !fields[field].nullable;
        match (left, right) {
            (
                Predicate::Test {
                    field, op, guard, ..
                },
                Predicate::Test {
                    op: other_op,
                    guard: other,
                    ..
                },
            ) => op == other_op && same(*field, guard, other),
            (Predicate::Comparison(left), Predicate::Comparison(right)) => {
                same(left.field, &left.guard, &right.guard)
            }
            (
                Predicate::Group { children, .. },
                Predicate::Group {
                    children: others, ..
                },
            ) => children
                .iter()
                .zip(others)
                .all(|(left, right)| Self::same_guards(fields, left, right)),
            _ => true,
        }
    }

    /// The joins that a filter makes INNER.
    pub fn required(&self, predicate: &Predicate) -> Option<u64> {
        Some(self.requirements(predicate, false)?.1)
    }

    /// Tell if one of these joins can give several rows.
    pub fn is_many(&self, paths: u64) -> bool {
        paths & self.many != 0
    }

    pub fn field_nullable(&self, field: usize) -> bool {
        self.nullable[field]
    }

    pub fn path(&self, field: usize) -> u64 {
        if field >= ALIAS { 0 } else { self.paths[field] }
    }

    /// The joins that a key of ORDER BY needs.
    fn ordered(&self, key: &Order) -> u64 {
        match &key.source {
            Source::Name | Source::Reference => self.path(key.field),
            Source::Expression(expr) => expr.paths,
            Source::Random => 0,
        }
    }

    fn annotations(&self, select: &Select) -> u64 {
        let Some(annotations) = &select.annotations else {
            return 0;
        };
        let mut paths = annotations.comparison_paths;
        for item in &annotations.items {
            if let Some(source) = &item.source {
                paths |= source.paths;
            }
            if let Some(Condition { filter, .. }) = &item.filter {
                for &(field, _) in filter.lookups() {
                    paths |= self.path(field);
                }
            }
        }
        if let Some(groups) = &annotations.groups {
            for &field in groups {
                paths |= self.path(field);
            }
        }
        paths
    }

    pub fn projection(&self, select: &Select) -> u64 {
        select.retained_joins
            | select.projection.as_ref().map_or(0, |p| {
                p.fields
                    .iter()
                    .fold(0, |mask, &index| mask | self.path(index))
            })
    }

    /// Tell if a joined column has a table alias that is not the table name.
    pub fn is_aliased(&self, field: usize) -> bool {
        let table = self.tables.iter().rev().find(|t| t.offset <= field);
        table.is_some_and(|table| table.alias != table.link.child.table)
    }

    /// The SQL of the primary key of each joined table, with the prefix of the other columns.
    pub fn primary_keys(&self) -> impl Iterator<Item = (String, String)> {
        self.tables.iter().map(|table| {
            let key = &table.link.child.fields[table.link.child.pk_order.field].column;
            let prefix = format!("{}.", table.alias);
            (format!(r#"{prefix}"{key}""#), prefix)
        })
    }

    /// The columns of select_related(), in the order of the statement.
    pub fn related_fields(&self) -> impl Iterator<Item = usize> {
        self.selected.iter().flat_map(|&index| {
            let table = &self.tables[index - 1];
            table.offset..table.offset + table.link.child.fields.len()
        })
    }

    /// Name the columns of select_related() after `width` other unnamed columns.
    pub fn named_related_columns(&self, width: usize) -> String {
        let mut sql = String::with_capacity(self.related_columns.len() * 2);
        let columns = self.selected.iter().flat_map(|&index| {
            let table = &self.tables[index - 1];
            let fields = &table.link.child.fields;
            fields.iter().map(|field| (&table.alias, &field.column))
        });
        for (i, (alias, column)) in columns.enumerate() {
            write!(sql, r#", {alias}."{column}" AS "col{}""#, width + i + 1).unwrap();
        }
        sql
    }

    pub fn selects_related(&self) -> bool {
        !self.selected.is_empty()
    }

    /// Select only these attributes of each model of select_related().
    pub fn load(&self, models: &[Vec<String>]) -> Option<String> {
        let mut sql = String::new();
        if models.len() != self.selected.len() {
            return None;
        }
        for (names, &index) in models.iter().zip(&self.selected) {
            let table = &self.tables[index - 1];
            for name in names {
                let mut fields = table.link.child.fields.iter();
                let field = fields.find(|field| field.attname == *name)?;
                write!(sql, r#", {}."{}""#, table.alias, field.column).unwrap();
            }
        }
        Some(sql)
    }

    /// Tell if Django joins the path of a new annotation after all existing tables.
    pub fn can_append<'a>(
        &self,
        select: &Select,
        filters: impl Iterator<Item = &'a Predicate>,
        field: usize,
    ) -> bool {
        let path = self.path(field);
        if path == 0 {
            return true;
        }
        let Some((used, _)) = self.existing(select, filters) else {
            return false;
        };
        let new = path & !used;
        self.aliases.is_none()
            && path & self.many == 0
            && (new == 0 || used >> new.trailing_zeros() == 0)
    }

    pub fn includes_related(&self, field: usize) -> bool {
        self.path(field) & !self.related == 0
    }

    fn existing<'a>(
        &self,
        select: &Select,
        filters: impl Iterator<Item = &'a Predicate>,
    ) -> Option<(u64, u64)> {
        let mut used = self.projection(select) | self.annotations(select);
        let mut required = select
            .annotations
            .as_ref()
            .map_or(0, |a| {
                let fields = a.comparison_fields.iter();
                fields.fold(a.comparison_required, |mask, &i| mask | self.votes[i])
            });
        for expr in filters {
            let (paths, needs) = self.requirements(expr, false)?;
            used |= paths;
            required |= needs;
        }
        let promoted = select.annotations.as_ref().map_or(0, |a| a.promoted);
        Some((used, required & !promoted))
    }

    /// Check that the SELECT and the WHERE clause already use each join of
    /// ORDER BY. ``all`` also rejects a join that no clause uses.
    pub fn covers(
        &self,
        schema: &Schema,
        select: &Select,
        filters: &[&Predicate],
        terminal: Terminal,
        all: bool,
    ) -> Option<()> {
        let (used, _) = self.existing(select, filters.iter().copied())?;
        let order = select.orders(schema, terminal)?;
        let expanded = self.expand_order(select, order);
        let ordered = expanded.as_deref().unwrap_or(order).iter();
        let ordered = ordered.fold(0, |mask, item| mask | self.ordered(item));
        let unused = all && used.count_ones() as usize != self.tables.len();
        (ordered & !used == 0 && !unused).then_some(())
    }

    pub fn append(
        &self,
        sql: &mut String,
        select: &Select,
        filters: &[&Predicate],
        order: &[Order],
        terminal: Terminal,
    ) -> Option<()> {
        let (mut used, required) = self.existing(select, filters.iter().copied())?;
        if let Some(fields) = &select.distinct {
            for &field in fields.iter() {
                used |= self.path(field);
            }
        }
        if let Terminal::Summary(summary) = terminal {
            used |= summary.paths;
        }
        // Django resolves filters and annotations while constructing the query.
        // Only the SQL compiler adds select_related() and ordering-only joins.
        // Each mask contains the whole path, so parents precede their children.
        let related = if select.projection.is_none() && select.keep_columns(terminal) {
            self.related & !used
        } else {
            0
        };
        let mut ordered = 0;
        for item in order {
            let path = self.ordered(item);
            // Django adds the joins of an expression in the order of its columns.
            if item.expression().is_some() && (path & !(used | related | ordered)).count_ones() > 1
            {
                return None;
            }
            ordered |= path;
        }
        let mut outer = 0u64;
        for mut mask in [used, related, ordered & !(used | related)] {
            while mask != 0 {
                let i = mask.trailing_zeros() as usize;
                let bit = 1u64 << i;
                mask ^= bit;
                let table = &self.tables[i];
                if self.outer(table, required & bit != 0, outer) {
                    sql.push_str(" LEFT OUTER JOIN ");
                    outer |= bit;
                } else {
                    sql.push_str(" INNER JOIN ");
                }
                sql.push_str(&table.sql);
            }
        }
        Some(())
    }
}

#[cfg(test)]
mod tests {
    use super::super::plan::Kind;
    use super::super::sql::compile;
    use super::*;

    fn node(version: (u8, u8)) -> Arc<Schema> {
        let id = Field {
            name: "id".into(),
            attname: "id".into(),
            column: "id".into(),
            kind: Kind::Auto,
            nullable: false,
        };
        let parent = Field {
            name: "parent".into(),
            attname: "parent_id".into(),
            column: "parent_id".into(),
            kind: Kind::Auto,
            nullable: true,
        };
        Arc::new(Schema::new("node".into(), vec![id, parent], 0, vec![], version).unwrap())
    }

    fn link(child: &Arc<Schema>) -> Link {
        Link {
            path: "parent".into(),
            parent: 0,
            left: 1,
            right: 0,
            reverse: false,
            many: false,
            child: child.clone(),
            ordering: vec![],
        }
    }

    #[test]
    fn trim_forward_keys_but_select_actual_related_columns() {
        for (version, alias) in [((5, 2), "T2"), ((6, 0), "T2"), ((6, 1), "\"T2\"")] {
            let root = node(version);
            let schema = Schema::join_graph(&root, vec![link(&root)], vec![1], None).unwrap();
            let mut select = Select::default();
            let statement = compile(&schema, &select, &[], Terminal::All).unwrap();
            assert!(
                statement
                    .sql
                    .contains(&format!(r#", {alias}."id", {alias}."parent_id""#))
            );
            assert!(
                statement
                    .sql
                    .contains(&format!(r#"LEFT OUTER JOIN "node" {alias} ON"#))
            );
            assert_eq!(
                compile(&schema, &select, &[], Terminal::Count).unwrap().sql,
                r#"SELECT COUNT(*) AS "__count" FROM "node""#
            );
            select.project(&schema, vec!["parent__pk".into()]).unwrap();
            assert_eq!(
                compile(&schema, &select, &[], Terminal::All).unwrap().sql,
                r#"SELECT "node"."parent_id" AS "parent__pk" FROM "node""#
            );
        }
    }

    #[test]
    fn related_ordering_starts_at_the_joined_alias() {
        for (version, alias) in [((5, 2), "T2"), ((6, 0), "T2"), ((6, 1), "\"T2\"")] {
            let root = node(version);
            let mut parent = link(&root);
            parent.ordering = vec!["pk".into()];
            let schema = Schema::join_graph(&root, vec![parent], vec![], None).unwrap();
            let mut select = Select::default();
            select.project(&schema, vec!["parent__pk".into()]).unwrap();
            select
                .order_by(&schema, vec!["-parent".into(), "parent__pk".into()])
                .unwrap();
            let sql = compile(&schema, &select, &[], Terminal::All).unwrap().sql;
            assert!(sql.contains(&format!(r#"LEFT OUTER JOIN "node" {alias} ON"#)));
            assert!(sql.ends_with(&format!(r#"ORDER BY {alias}."id" DESC, 1 ASC"#)));
            select.order_by(&schema, vec!["parent__pk".into()]).unwrap();
            let trimmed = compile(&schema, &select, &[], Terminal::All).unwrap().sql;
            assert!(!trimmed.contains(" JOIN "));
            assert!(trimmed.ends_with("ORDER BY 1 ASC"));
        }
    }

    #[test]
    fn projected_alias_takes_precedence_over_related_ordering() {
        let root = node((6, 1));
        let mut parent = link(&root);
        parent.ordering = vec!["parent_id".into()];
        let schema = Schema::join_graph(&root, vec![parent], vec![], None).unwrap();
        let mut select = Select::default();
        select.order_by(&schema, vec!["-parent".into()]).unwrap();
        let sql = compile(&schema, &select, &[], Terminal::All).unwrap().sql;
        assert!(sql.ends_with(r#"ORDER BY "T2"."parent_id" DESC"#));
        select.project(&schema, vec!["parent".into()]).unwrap();
        assert_eq!(
            compile(&schema, &select, &[], Terminal::All).unwrap().sql,
            r#"SELECT "node"."parent_id" AS "parent" FROM "node" ORDER BY 1 DESC"#
        );
    }

    #[test]
    fn reject_invalid_graphs_and_unrelated_schema_extensions() {
        let root = node((6, 1));
        let other = node((6, 1));
        let schema = Schema::join_graph(&root, vec![link(&root)], vec![], None).unwrap();
        let joins = schema.joins.as_ref().unwrap();
        assert!(joins.extends(&root));
        assert!(!joins.extends(&other));
        let mut invalid = link(&root);
        invalid.parent = 1;
        assert!(Schema::join_graph(&root, vec![invalid], vec![], None).is_none());
        let mut invalid = link(&root);
        invalid.path = "parent\";".into();
        assert!(Schema::join_graph(&root, vec![invalid], vec![], None).is_none());
        assert!(Schema::join_graph(&root, vec![link(&root)], vec![2], None).is_none());
        assert!(Schema::join_graph(&root, vec![link(&root), link(&root)], vec![], None).is_none());
    }
}
