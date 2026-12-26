//! Render a validated plan as PostgreSQL SQL and positional bind references.

use std::fmt::Write;
use std::ops::Range;

use super::annotations::ALIAS;
use super::plan::{
    Connector, Op, Order, Predicate, Schema, Select, Source, Terminal, implicit_position,
};
use super::predicate::number;
use super::temporal::Transform;

#[derive(Debug, Default)]
pub(super) struct Statement {
    pub sql: String,
    /// Filter number and parameter number within that filter. ALIAS
    /// identifies a parameter from an expanded annotation instead.
    pub binds: Vec<(usize, usize)>,
}

/// A lookup on an annotation repeats its SQL and parameters at each use.
pub(super) struct AliasColumn {
    pub field: usize,
    pub sql: String,
    pub params: Range<usize>,
}

pub(super) enum Clause {
    // Q() has no operands. Even ~Q() contributes no condition.
    Omitted,
    Constant(bool),
    Terms(usize),
}

struct Conditions<'a> {
    schema: &'a Schema,
    statement: &'a mut Statement,
    aliases: &'a [AliasColumn],
}

#[allow(clippy::too_many_arguments)]
pub(super) fn render_test(
    statement: &mut Statement,
    column: &str,
    nullable: bool,
    filter: usize,
    op: Op,
    values: &Range<usize>,
    or: bool,
    negated: bool,
    transform: Option<Transform>,
) -> Option<Clause> {
    let n = values
        .end
        .checked_sub(values.start)?
        .checked_sub(transform.map_or(0, Transform::parameters))?;
    let expected = match op {
        Op::IsNull | Op::IsNotNull | Op::True | Op::False => 0,
        Op::Range => 2,
        Op::In if n == 0 => return Some(Clause::Constant(false)),
        Op::InOrNull if n == 0 => {
            write!(statement.sql, "{column} IS NULL").unwrap();
            return Some(Clause::Terms(1));
        }
        Op::In | Op::InOrNull => n,
        _ => 1,
    };
    if n != expected {
        return None;
    }

    // Negated comparisons must include NULL rows. In an OR, scope this
    // check to the comparison that caused it.
    let include_null = op == Op::InOrNull;
    let guard = !include_null && negated && nullable && !matches!(op, Op::IsNull | Op::IsNotNull);
    let sql = &mut statement.sql;
    if (guard && or) || (include_null && !or) {
        sql.push('(');
    }
    if op == Op::False {
        sql.push_str("NOT ");
    }
    if matches!(
        op,
        Op::IExact | Op::IContains | Op::IStartsWith | Op::IEndsWith
    ) {
        sql.push_str("UPPER(");
    }
    if let Some(transform) = transform {
        sql.push_str(&transform.apply(column));
    } else {
        sql.push_str(column);
    }
    let suffix = match op {
        Op::Eq => " = %s",
        Op::Gt => " > %s",
        Op::Gte => " >= %s",
        Op::Lt => " < %s",
        Op::Lte => " <= %s",
        Op::Range => " BETWEEN %s AND %s",
        Op::True | Op::False => "",
        Op::IsNull => " IS NULL",
        Op::IsNotNull => " IS NOT NULL",
        Op::StartsWith | Op::EndsWith | Op::Contains => "::text LIKE %s",
        Op::IExact => "::text) = UPPER(%s)",
        Op::IStartsWith | Op::IEndsWith | Op::IContains => "::text) LIKE UPPER(%s)",
        Op::Regex => "::text ~ %s",
        Op::IRegex => "::text ~* %s",
        Op::In | Op::InOrNull => {
            sql.push_str(" IN (%s");
            for _ in 1..n {
                sql.push_str(", %s");
            }
            ")"
        }
    };
    sql.push_str(suffix);
    statement.binds.extend(values.clone().map(|i| (filter, i)));
    if guard || include_null {
        if include_null {
            write!(sql, " OR {column} IS NULL").unwrap();
        } else {
            write!(sql, " AND {column} IS NOT NULL").unwrap();
        }
        if include_null == or {
            return Some(Clause::Terms(2));
        }
        sql.push(')');
    }
    Some(Clause::Terms(1))
}

impl Predicate {
    /// Count the IS NOT NULL tests that the plan adds to each comparison.
    pub(super) fn guards(&self, schema: &Schema, negated: bool, tests: &mut Vec<usize>) -> bool {
        match self {
            Self::Subquery(_) => {}
            // Django already replaced this comparison in a resolved query.
            Self::Exists(_) => return false,
            Self::Comparison(test) => tests.push(test.guards(schema, negated)),
            Self::Test {
                field, op, guard, ..
            } => tests.push(usize::from(
                negated
                    && *guard
                    && *field < ALIAS
                    && schema.fields[*field].nullable
                    && !matches!(op, Op::IsNull | Op::IsNotNull),
            )),
            Self::Group {
                negated: invert,
                children,
                ..
            } => {
                return children
                    .iter()
                    .all(|child| child.guards(schema, negated ^ invert, tests));
            }
        }
        true
    }
}

impl Conditions<'_> {
    fn indexed(filter: usize, children: &[Predicate]) -> impl Iterator<Item = (usize, &Predicate)> {
        children.iter().map(move |child| (filter, child))
    }

    /// PostgreSQL has no logical XOR. Django expands it to
    /// (a OR b ...) AND 1 = (CASE ... + CASE ...), and renders each operand
    /// twice. Its sum counts only TRUE operands, not UNKNOWN ones.
    fn xor(
        &mut self,
        filter: usize,
        children: &[Predicate],
        negate: bool,
        negated: bool,
    ) -> Option<Clause> {
        let start = self.statement.sql.len();
        let bind_start = self.statement.binds.len();
        let negated = negated ^ negate;
        let mut terms = 0;
        let mut arity = 0;
        // None means that at least one operand is always true.
        let mut any = Some(false);
        for child in children {
            // Django flattens this group when it builds the condition.
            if matches!(
                child,
                Predicate::Group {
                    connector: Connector::Xor,
                    negated: false,
                    ..
                }
            ) {
                return None;
            }
            let before = self.statement.sql.len();
            let before_binds = self.statement.binds.len();
            if terms != 0 {
                self.statement.sql.push_str(" OR ");
            }
            match self.operand(filter, child, negated)? {
                Clause::Terms(_) => {
                    arity += 1;
                    terms += 1;
                }
                other => {
                    self.statement.sql.truncate(before);
                    self.statement.binds.truncate(before_binds);
                    if let Clause::Constant(value) = other {
                        arity += 1;
                        if value {
                            any = None;
                        }
                    }
                }
            }
        }
        if arity < 2 {
            return None;
        }
        if any.is_none() {
            self.statement.sql.truncate(start);
            self.statement.binds.truncate(bind_start);
            terms = 0;
        } else if terms == 0 {
            // No operand can be true.
            return Some(Clause::Constant(negate));
        }
        if terms > 1 {
            self.statement.sql.insert(start, '(');
            self.statement.sql.push(')');
        }
        if terms > 0 {
            self.statement.sql.push_str(" AND ");
        }
        self.number(filter, 1);
        self.statement.sql.push_str(" = ");
        if arity > 2 {
            self.statement.sql.push_str("(MOD(");
        }
        self.statement
            .sql
            .extend(std::iter::repeat_n('(', arity - 1));
        let mut count = 0;
        for child in children {
            let before = self.statement.sql.len();
            let before_binds = self.statement.binds.len();
            if count != 0 {
                self.statement.sql.push_str(" + ");
            }
            let case = self.statement.sql.len();
            self.statement.sql.push_str("CASE WHEN ");
            match self.operand(filter, child, negated)? {
                Clause::Terms(_) => {
                    self.statement.sql.push_str(" THEN ");
                    self.number(filter, 1);
                    self.statement.sql.push_str(" ELSE ");
                    self.number(filter, 0);
                    self.statement.sql.push_str(" END");
                }
                Clause::Constant(value) => {
                    // A CASE without a condition is only its default.
                    self.statement.sql.truncate(case);
                    self.statement.binds.truncate(before_binds);
                    let cast = self.schema.features.cast_case_default;
                    if cast {
                        self.statement.sql.push('(');
                    }
                    self.number(filter, usize::from(value));
                    if cast {
                        self.statement.sql.push_str(")::integer");
                    }
                }
                Clause::Omitted => {
                    self.statement.sql.truncate(before);
                    self.statement.binds.truncate(before_binds);
                    continue;
                }
            }
            if count != 0 {
                self.statement.sql.push(')');
            }
            count += 1;
        }
        if arity > 2 {
            self.statement.sql.push_str(", ");
            self.number(filter, 2);
            self.statement.sql.push_str("))");
        }
        if negate {
            self.statement.sql.insert_str(start, "NOT (");
            self.statement.sql.push(')');
        } else if terms > 0 {
            self.statement.sql.insert(start, '(');
            self.statement.sql.push(')');
        }
        Some(Clause::Terms(1))
    }

    /// Render one operand of an XOR, with its own parentheses.
    fn operand(&mut self, filter: usize, child: &Predicate, negated: bool) -> Option<Clause> {
        self.group(
            std::iter::once((filter, child)),
            false,
            false,
            None,
            negated,
        )
    }

    fn number(&mut self, filter: usize, value: usize) {
        self.statement.sql.push_str("%s");
        self.statement.binds.push((filter, number(value)));
    }

    fn group<'p>(
        &mut self,
        children: impl Iterator<Item = (usize, &'p Predicate)>,
        or: bool,
        negate: bool,
        parent_or: Option<bool>,
        negated: bool,
    ) -> Option<Clause> {
        let start = self.statement.sql.len();
        let bind_start = self.statement.binds.len();
        if negate {
            self.statement.sql.push_str("NOT (");
        }
        let mut terms = 0;
        let mut constant = None;
        let negated = negated ^ negate;
        for (filter, child) in children {
            let before = self.statement.sql.len();
            let before_binds = self.statement.binds.len();
            if terms != 0 {
                self.statement
                    .sql
                    .push_str(if or { " OR " } else { " AND " });
            }
            let result = match child {
                Predicate::Comparison(operand) => operand.render(
                    self.schema,
                    self.aliases,
                    self.statement,
                    filter,
                    or,
                    negated,
                )?,
                Predicate::Exists(exclusion) => self.schema.joins.as_ref()?.render_exists(
                    self.schema,
                    self.statement,
                    filter,
                    exclusion,
                    false,
                )?,
                Predicate::Subquery(test) => test.render(self.schema, self.statement, filter)?,
                Predicate::Test {
                    field, op, values, ..
                } if *field >= ALIAS => {
                    let column = self.aliases.iter().find(|c| c.field == *field)?;
                    self.statement
                        .binds
                        .extend(column.params.clone().map(|index| (ALIAS, index)));
                    render_test(
                        self.statement,
                        &column.sql,
                        false,
                        filter,
                        *op,
                        values,
                        or,
                        false,
                        None,
                    )?
                }
                Predicate::Test {
                    field,
                    transform,
                    op,
                    values,
                    guard,
                } => render_test(
                    self.statement,
                    self.schema.columns.get(*field)?,
                    self.schema.fields[*field].nullable,
                    filter,
                    *op,
                    values,
                    or,
                    negated && *guard,
                    *transform,
                )?,
                Predicate::Group {
                    negated: invert,
                    connector: Connector::Xor,
                    children,
                } => self.xor(filter, children, *invert, negated)?,
                Predicate::Group {
                    negated: invert,
                    connector,
                    children,
                } => self.group(
                    Self::indexed(filter, children),
                    *connector == Connector::Or,
                    *invert,
                    Some(or),
                    negated,
                )?,
            };
            match result {
                Clause::Terms(count) => terms += count,
                Clause::Constant(value) if value == or => {
                    // A false AND or a true OR discards every previous term.
                    self.statement.sql.truncate(start);
                    self.statement.binds.truncate(bind_start);
                    return Some(Clause::Constant(value ^ negate));
                }
                other => {
                    self.statement.sql.truncate(before);
                    self.statement.binds.truncate(before_binds);
                    if let Clause::Constant(value) = other {
                        constant = Some(value);
                    }
                }
            }
        }
        if terms == 0 {
            self.statement.sql.truncate(start);
            return Some(match constant {
                Some(value) => Clause::Constant(value ^ negate),
                None => Clause::Omitted,
            });
        }
        // Django flattens unnegated groups with the same connector.
        if negate {
            self.statement.sql.push(')');
        } else if terms > 1 && parent_or != Some(or) {
            self.statement.sql.insert(start, '(');
            self.statement.sql.push(')');
        } else {
            return Some(Clause::Terms(terms));
        }
        Some(Clause::Terms(1))
    }
}

pub(super) const RANDOM: &str = "RANDOM()";

impl Select {
    pub(super) fn select_prefix(&self, schema: &Schema, sql: &mut String) {
        sql.push_str("SELECT ");
        if let Some(fields) = &self.distinct {
            sql.push_str("DISTINCT ");
            if !fields.is_empty() {
                sql.push_str("ON (");
                for (i, &field) in fields.iter().enumerate() {
                    if i != 0 {
                        sql.push_str(", ");
                    }
                    if let Some(item) = self.annotations.as_ref().and_then(|a| a.get(field)) {
                        write!(sql, r#""{}""#, item.alias).unwrap();
                    } else {
                        sql.push_str(&schema.columns[field]);
                    }
                }
                sql.push_str(") ");
            }
        }
    }

    /// With DISTINCT ON a column reference binds to the first matching
    /// position, even when several names refer to it. Annotation aliases
    /// bind to their own position. Django adopted this resolution in 6.1.
    pub(super) fn order_position(&self, schema: &Schema, key: &Order, index: usize) -> usize {
        if !schema.features.distinct_first_position || !self.distinct_on() {
            return index;
        }
        let (Some(projection), Some(column)) = (&self.projection, schema.columns.get(key.field))
        else {
            return index;
        };
        projection
            .fields
            .iter()
            .take(index)
            .position(|&field| {
                let source = self
                    .annotations
                    .as_ref()
                    .and_then(|a| a.get(field)?.source.as_ref()?.field)
                    .unwrap_or(field);
                schema.columns.get(source) == Some(column)
            })
            .unwrap_or(index)
    }

    /// PostgreSQL requires each ORDER BY expression in a DISTINCT select.
    /// Django includes these columns in row identity but hides them from users.
    pub(super) fn extra_order_columns(
        &self,
        schema: &Schema,
        terminal: Terminal,
        order: &[Order],
        selected: impl Fn(usize) -> bool,
    ) -> Vec<usize> {
        let mut extra = Vec::new();
        if self.distinct.as_deref() == Some(&[]) {
            let related = schema
                .joins
                .as_ref()
                .filter(|_| self.projection.is_none() && self.keep_columns(terminal));
            for key in order {
                let field = key.field;
                if !selected(field)
                    && !(field < schema.columns.len()
                        && related.is_some_and(|joins| joins.includes_related(field)))
                    && !extra.contains(&field)
                {
                    extra.push(field);
                }
            }
        }
        extra
    }

    fn columns(&self, schema: &Schema, sql: &mut String, subquery: bool, exists: bool) {
        match &self.projection {
            Some(p) if !p.names.is_empty() => {
                let mut first = true;
                for (name, &field) in p.names.iter().zip(&p.fields) {
                    if exists && name == "a" {
                        continue;
                    }
                    if !first {
                        sql.push_str(", ");
                    }
                    write!(sql, r#"{} AS "{name}""#, schema.columns[field]).unwrap();
                    first = false;
                }
                if exists && !first {
                    sql.push_str(", ");
                }
            }
            _ if self.operand => {
                let all: Vec<_> = (0..schema.width()).collect();
                for (i, &field) in self.loaded.as_deref().unwrap_or(&all).iter().enumerate() {
                    if i != 0 {
                        sql.push_str(", ");
                    }
                    write!(sql, r#"{} AS "col{}""#, schema.columns[field], i + 1).unwrap();
                }
                if exists {
                    sql.push_str(", ");
                }
            }
            _ if !subquery => {
                if let Some(fields) = &self.loaded {
                    for (i, &field) in fields.iter().enumerate() {
                        if i != 0 {
                            sql.push_str(", ");
                        }
                        sql.push_str(&schema.columns[field]);
                    }
                } else {
                    sql.push_str(&schema.all);
                }
                if exists {
                    sql.push_str(", ");
                }
            }
            None if self.distinct.is_none() => write!(
                sql,
                r#"{} AS "col1""#,
                schema.columns[schema.pk_order.field]
            )
            .unwrap(),
            _ => {
                // values() and distinct model rows keep every column in a count.
                for (i, column) in schema.columns[..schema.width()].iter().enumerate() {
                    if i != 0 {
                        sql.push_str(", ");
                    }
                    write!(sql, r#"{column} AS "col{}""#, i + 1).unwrap();
                }
            }
        }
    }

    /// The number of columns of a model row that have no name of their own.
    pub(super) fn unnamed_width(&self, schema: &Schema) -> usize {
        self.loaded
            .as_ref()
            .map_or_else(|| schema.width(), |fields| fields.len())
    }

    fn ordering(&self, schema: &Schema, sql: &mut String, order: &[Order], terminal: Terminal) {
        let reverse = self.reversed ^ (terminal == Terminal::Last);
        let position = |key: &Order| {
            let name = key.name.as_ref()?;
            if let Some(p) = &self.projection
                && !p.names.is_empty()
            {
                return p
                    .names
                    .iter()
                    .position(|alias| alias == name)
                    .map(|index| self.order_position(schema, key, index));
            }
            if !self.operand && terminal != Terminal::Count {
                return None;
            }
            // A sliced count adds col1, col2, ... to an unaliased SELECT.
            // Django gives these aliases priority over model field names.
            let width = if self.operand {
                self.unnamed_width(schema)
            } else if self.projection.is_some() || self.distinct.is_some() {
                schema.width()
            } else {
                1
            };
            implicit_position(name, width)
        };
        for (i, key) in order.iter().enumerate() {
            let ordinal = position(key);
            // Django drops repeated SQL expressions regardless of direction.
            if order[..i]
                .iter()
                .any(|previous| previous.field == key.field && position(previous) == ordinal)
            {
                continue;
            }
            sql.push_str(if i == 0 { " ORDER BY " } else { ", " });
            match ordinal {
                Some(index) => write!(sql, "{}", index + 1).unwrap(),
                None if matches!(key.source, Source::Random) => sql.push_str(RANDOM),
                None => sql.push_str(&schema.columns[key.field]),
            }
            key.direction(reverse, sql);
        }
    }
}

/// Render a run of ordinary filters between expression comparisons.
pub(super) fn conjunction(
    schema: &Schema,
    filters: &[&Predicate],
    result: &mut Statement,
    nested: bool,
) -> Option<Clause> {
    annotated_conjunction(schema, filters.iter().copied(), result, nested, &[])
}

pub(super) fn annotated_conjunction<'p>(
    schema: &Schema,
    filters: impl Iterator<Item = &'p Predicate>,
    result: &mut Statement,
    nested: bool,
    aliases: &[AliasColumn],
) -> Option<Clause> {
    Conditions {
        schema,
        statement: result,
        aliases,
    }
    .group(
        filters.enumerate(),
        false,
        false,
        nested.then_some(false),
        false,
    )
}

impl Select {
    /// Django cannot skip an operand that limits the combined rows.
    pub(super) fn no_rows(&self, sql: &mut String) -> bool {
        if self.keep_empty {
            sql.push_str(" WHERE 0 = 1");
        }
        self.keep_empty
    }
}

/// Render the only Q of a WHEN or an aggregate FILTER. The flag tells if Django
/// adds parentheses when it resolves this condition again.
pub(super) fn condition(
    schema: &Schema,
    predicate: &Predicate,
    aliases: &[AliasColumn],
) -> Option<(Statement, Clause, bool)> {
    let mut statement = Statement::default();
    let filters = std::iter::once(predicate);
    let clause = annotated_conjunction(schema, filters, &mut statement, false, aliases)?;
    let Predicate::Group { children, .. } = predicate else {
        return None;
    };
    let [
        Predicate::Group {
            negated,
            connector,
            children,
        },
    ] = children.as_slice()
    else {
        return None;
    };
    let or = *connector == Connector::Or;
    // Django expands an XOR to a new group, which has its own parentheses.
    let single = !negated
        && *connector != Connector::Xor
        && matches!(
            Conditions {
                schema,
                statement: &mut Statement::default(),
                aliases,
            }
            .group(Conditions::indexed(0, children), or, false, Some(or), false)?,
            Clause::Terms(1)
        );
    Some((statement, clause, single))
}

/// Return false if Django would skip execution for an empty result.
pub(super) fn where_clause(
    schema: &Schema,
    filters: &[&Predicate],
    result: &mut Statement,
) -> Option<bool> {
    if !filters.is_empty() {
        let before = result.sql.len();
        result.sql.push_str(" WHERE ");
        match conjunction(schema, filters, result, false)? {
            Clause::Constant(false) => return Some(false),
            Clause::Omitted | Clause::Constant(true) => result.sql.truncate(before),
            Clause::Terms(_) => {}
        }
    }
    Some(true)
}

pub(super) fn limits(select: &Select, terminal: Terminal, sql: &mut String) {
    let remaining = select.high.map(|high| high - select.low);
    let limit = match terminal {
        Terminal::First | Terminal::Last | Terminal::Exists if !select.operand => Some(1),
        // Django uses MAX_GET_RESULTS to detect MultipleObjectsReturned.
        Terminal::Get => Some(remaining.unwrap_or(21).min(21)),
        // Django omits a limit of no rows, because it already has a false WHERE.
        _ => remaining.filter(|&limit| limit != 0),
    };
    if let Some(limit) = limit {
        write!(sql, " LIMIT {limit}").unwrap();
    }
    if select.low != 0 {
        write!(sql, " OFFSET {}", select.low).unwrap();
    }
}

/// Django selects the columns of a DISTINCT subquery again if ORDER BY added others.
pub(super) fn hide_order_columns(
    sql: &mut String,
    start: usize,
    names: impl Iterator<Item = Option<impl AsRef<str>>>,
) {
    let mut outer = String::from("SELECT ");
    for (i, name) in names.enumerate() {
        if i != 0 {
            outer.push_str(", ");
        }
        match name {
            Some(name) => write!(outer, r#""subquery"."{}""#, name.as_ref()),
            None => write!(outer, r#""subquery"."col{}""#, i + 1),
        }
        .unwrap();
    }
    outer.push_str(" FROM (");
    sql.insert_str(start, &outer);
    sql.push_str(") subquery");
}

pub(super) fn compile(
    schema: &Schema,
    select: &Select,
    filters: &[&Predicate],
    terminal: Terminal,
) -> Option<Statement> {
    // annotated_sql compiles each summary.
    if matches!(terminal, Terminal::Summary(_)) {
        return None;
    }
    let sliced = select.is_sliced();
    let order = select.orders(schema, terminal)?;
    let expanded = schema
        .joins
        .as_ref()
        .and_then(|joins| joins.expand_order(select, order));
    let order = expanded.as_deref().unwrap_or(order);
    if select.is_empty() && !select.keep_empty {
        return Some(Statement::default());
    }
    let mut result = Statement {
        sql: String::with_capacity(128 + schema.all.len()),
        binds: Vec::new(),
    };
    let sql = &mut result.sql;
    let subquery = terminal == Terminal::Count && (sliced || select.distinct.is_some());
    if subquery {
        sql.push_str("SELECT COUNT(*) FROM (");
    }
    let start = sql.len();
    let mut hidden = false;
    select.select_prefix(schema, sql);
    match terminal {
        Terminal::Count if !subquery => sql.push_str(r#"COUNT(*) AS "__count""#),
        Terminal::Exists if !select.keep_columns(terminal) => sql.push_str(r#"%s AS "a""#),
        _ => {
            select.columns(schema, sql, subquery, terminal == Terminal::Exists);
            if terminal == Terminal::Exists {
                sql.push_str(r#"%s AS "a""#);
            }
            if select.projection.is_none()
                && !subquery
                && let Some(joins) = &schema.joins
            {
                if select.operand {
                    sql.push_str(&joins.named_related_columns(schema.width()));
                } else {
                    sql.push_str(select.related_columns(joins));
                }
            }
            let selected = |field| match &select.projection {
                Some(p) if !p.names.is_empty() => p.fields.contains(&field),
                _ => field < schema.width(),
            };
            for field in select.extra_order_columns(schema, terminal, order, selected) {
                hidden = true;
                sql.push_str(", ");
                sql.push_str(&schema.columns[field]);
            }
        }
    }
    write!(sql, " FROM {}", schema.source).unwrap();
    if let Some(joins) = &schema.joins {
        joins.append(sql, select, filters, order, terminal)?;
    }

    let end = result.sql.len();
    if select.is_empty() || !where_clause(schema, filters, &mut result)? {
        result.sql.truncate(end);
        result.binds.clear();
        if !select.no_rows(&mut result.sql) {
            return Some(Statement::default());
        }
    }
    let sql = &mut result.sql;
    select.ordering(schema, sql, order, terminal);
    limits(select, terminal, sql);
    if subquery {
        if hidden {
            match &select.projection {
                Some(p) if !p.names.is_empty() => {
                    hide_order_columns(sql, start, p.names.iter().map(Some));
                }
                _ => hide_order_columns(sql, start, (0..schema.width()).map(|_| None::<&str>)),
            }
        }
        sql.push_str(") subquery");
    }
    Some(result)
}

#[cfg(test)]
mod tests {
    use super::super::plan::{Field, Kind};
    use super::*;

    fn field(name: &str, column: &str, kind: Kind, nullable: bool) -> Field {
        Field {
            name: name.into(),
            attname: name.into(),
            column: column.into(),
            kind,
            nullable,
        }
    }

    fn schema(ordering: &[&str]) -> Schema {
        let mut owner = field("owner", "owner_id", Kind::Int4, true);
        owner.attname = "owner_id".into();
        Schema::new(
            "item".into(),
            vec![
                field("id", "code", Kind::Auto, false),
                field("title", "name", Kind::Text, true),
                field("active", "active", Kind::Bool, true),
                owner,
            ],
            0,
            ordering.iter().map(|s| s.to_string()).collect(),
            (6, 1),
        )
        .unwrap()
    }

    fn test(field: usize, op: Op, values: Range<usize>) -> Predicate {
        Predicate::Test {
            field,
            transform: None,
            op,
            values,
            guard: true,
        }
    }

    fn group(negated: bool, or: bool, children: Vec<Predicate>) -> Predicate {
        Predicate::Group {
            negated,
            connector: if or { Connector::Or } else { Connector::And },
            children,
        }
    }

    #[test]
    fn projection_and_ordering_use_resolved_names() {
        let schema = schema(&["-title"]);
        let all = Select::default();
        assert_eq!(
            compile(&schema, &all, &[], Terminal::All).unwrap().sql,
            r#"SELECT "item"."code", "item"."name", "item"."active", "item"."owner_id" FROM "item" ORDER BY "item"."name" DESC"#
        );
        let mut selected = all.clone();
        selected
            .project(&schema, vec!["id".into(), "title".into(), "owner".into()])
            .unwrap();
        assert_eq!(
            compile(&schema, &selected, &[], Terminal::First)
                .unwrap()
                .sql,
            r#"SELECT "item"."code" AS "id", "item"."name" AS "title", "item"."owner_id" AS "owner" FROM "item" ORDER BY 2 DESC LIMIT 1"#
        );
        selected
            .order_by(
                &schema,
                vec![
                    "pk".into(),
                    "-title".into(),
                    "title".into(),
                    "owner_id".into(),
                ],
            )
            .unwrap();
        assert_eq!(
            compile(&schema, &selected, &[], Terminal::Last)
                .unwrap()
                .sql,
            r#"SELECT "item"."code" AS "id", "item"."name" AS "title", "item"."owner_id" AS "owner" FROM "item" ORDER BY "item"."code" DESC, 2 ASC, "item"."owner_id" DESC LIMIT 1"#
        );
    }

    #[test]
    fn deferred_rows_select_a_subset_of_the_columns() {
        let schema = schema(&[]);
        let mut select = Select::default();
        select.loaded = Some([0, 3].into());
        assert_eq!(
            compile(&schema, &select, &[], Terminal::All).unwrap().sql,
            r#"SELECT "item"."code", "item"."owner_id" FROM "item""#
        );
        assert_eq!(
            compile(&schema, &select, &[], Terminal::Count).unwrap().sql,
            r#"SELECT COUNT(*) AS "__count" FROM "item""#
        );
    }

    #[test]
    fn reject_unknown_names_unsafe_identifiers_and_related_ordering() {
        let schema = schema(&[]);
        assert_eq!(schema.find("pk"), Some(0));
        assert_eq!(schema.find("owner_id"), Some(3));
        let mut select = Select::default();
        for name in ["owner__id", "id DESC", "name", "id\"; SELECT 1", "?", ""] {
            assert!(select.order_by(&schema, vec![name.into()]).is_none());
            assert!(select.project(&schema, vec![name.into()]).is_none());
        }
        assert!(select.order_by(&schema, vec!["owner".into()]).is_none());
        assert!(
            select
                .project(&schema, vec!["id".into(), "id".into()])
                .is_none()
        );
        assert!(Schema::new("bad\"table".into(), schema.fields, 0, vec![], (6, 1)).is_none());
    }

    #[test]
    fn terminals_respect_order_and_slice() {
        let schema = schema(&[]);
        let mut select = Select::default();
        select.project(&schema, vec!["pk".into()]).unwrap();
        for (terminal, suffix) in [
            (Terminal::First, " ORDER BY 1 ASC LIMIT 1"),
            (Terminal::Last, " ORDER BY 1 DESC LIMIT 1"),
            (Terminal::Get, " LIMIT 21"),
        ] {
            assert_eq!(
                compile(&schema, &select, &[], terminal).unwrap().sql,
                format!(r#"SELECT "item"."code" AS "pk" FROM "item"{suffix}"#)
            );
        }
        select.order_by(&schema, vec![]).unwrap();
        for terminal in [Terminal::First, Terminal::Last] {
            assert_eq!(
                compile(&schema, &select, &[], terminal).unwrap().sql,
                r#"SELECT "item"."code" AS "pk" FROM "item" LIMIT 1"#
            );
        }
        select.order_by(&schema, vec!["id".into()]).unwrap();
        select.slice(4, Some(12)).unwrap();
        select.slice(3, Some(18)).unwrap();
        assert!(select.is_sliced());
        assert!(select.order_by(&schema, vec![]).is_none());
        assert!(compile(&schema, &select, &[], Terminal::Last).is_none());
        assert_eq!(
            compile(&schema, &select, &[], Terminal::All).unwrap().sql,
            r#"SELECT "item"."code" AS "pk" FROM "item" ORDER BY "item"."code" ASC LIMIT 5 OFFSET 7"#
        );
        assert_eq!(
            compile(&schema, &select, &[], Terminal::First).unwrap().sql,
            r#"SELECT "item"."code" AS "pk" FROM "item" ORDER BY "item"."code" ASC LIMIT 1 OFFSET 7"#
        );
        select.slice(7, None).unwrap();
        assert!(
            compile(&schema, &select, &[], Terminal::Exists)
                .unwrap()
                .sql
                .is_empty()
        );
    }

    #[test]
    fn first_defers_slice_errors_before_simplifying_empty_filters() {
        let schema = schema(&[]);
        let mut select = Select::default();
        select.slice(1, None).unwrap();
        let empty = test(0, Op::In, 0..0);
        assert!(compile(&schema, &select, &[&empty], Terminal::First).is_none());
    }

    #[test]
    fn count_and_exists_keep_the_correct_columns() {
        let schema = schema(&["-title"]);
        let mut select = Select::default();
        let filters = [&test(0, Op::Gt, 0..1)];
        assert_eq!(
            compile(&schema, &select, &filters, Terminal::Count)
                .unwrap()
                .sql,
            r#"SELECT COUNT(*) AS "__count" FROM "item" WHERE "item"."code" > %s"#
        );
        select.slice(2, None).unwrap();
        let exists = compile(&schema, &select, &filters, Terminal::Exists).unwrap();
        assert_eq!(
            exists.sql,
            r#"SELECT %s AS "a" FROM "item" WHERE "item"."code" > %s LIMIT 1 OFFSET 2"#
        );
        assert_eq!(exists.binds, [(0, 0)]);
        assert_eq!(
            compile(&schema, &select, &filters, Terminal::Count)
                .unwrap()
                .sql,
            r#"SELECT COUNT(*) FROM (SELECT "item"."code" AS "col1" FROM "item" WHERE "item"."code" > %s ORDER BY "item"."name" DESC OFFSET 2) subquery"#
        );
        select.project(&schema, vec!["title".into()]).unwrap();
        assert_eq!(
            compile(&schema, &select, &filters, Terminal::Count)
                .unwrap()
                .sql,
            r#"SELECT COUNT(*) FROM (SELECT "item"."name" AS "title" FROM "item" WHERE "item"."code" > %s ORDER BY 1 DESC OFFSET 2) subquery"#
        );
    }

    #[test]
    fn sliced_count_orders_by_generated_aliases() {
        let schema = Schema::new(
            "row".into(),
            vec![
                field("id", "id", Kind::Auto, false),
                field("col1", "col1", Kind::Text, false),
            ],
            0,
            vec!["col1".into()],
            (6, 1),
        )
        .unwrap();
        let mut select = Select::default();
        select.slice(0, Some(1)).unwrap();
        select.project(&schema, vec![]).unwrap();
        assert_eq!(
            compile(&schema, &select, &[], Terminal::Count).unwrap().sql,
            r#"SELECT COUNT(*) FROM (SELECT "row"."id" AS "col1", "row"."col1" AS "col2" FROM "row" ORDER BY 1 ASC LIMIT 1) subquery"#
        );
    }

    #[test]
    fn nested_negation_guards_only_nullable_comparisons() {
        let schema = schema(&[]);
        let filters = [
            &group(
                false,
                false,
                vec![test(2, Op::False, 0..0), test(0, Op::Range, 0..2)],
            ),
            &group(
                true,
                true,
                vec![
                    test(1, Op::Eq, 0..1),
                    test(0, Op::In, 1..3),
                    test(3, Op::IsNull, 3..3),
                    group(true, false, vec![test(1, Op::Gt, 3..4)]),
                ],
            ),
        ];
        let statement = compile(&schema, &Select::default(), &filters, Terminal::Count).unwrap();
        assert_eq!(
            statement.sql,
            r#"SELECT COUNT(*) AS "__count" FROM "item" WHERE (NOT "item"."active" AND "item"."code" BETWEEN %s AND %s AND NOT (("item"."name" = %s AND "item"."name" IS NOT NULL) OR "item"."code" IN (%s, %s) OR "item"."owner_id" IS NULL OR NOT ("item"."name" > %s)))"#
        );
        assert_eq!(
            statement.binds,
            [(0, 0), (0, 1), (1, 0), (1, 1), (1, 2), (1, 3)]
        );
        let exclude = group(
            true,
            false,
            vec![test(2, Op::True, 0..0), test(1, Op::IsNotNull, 0..0)],
        );
        assert_eq!(
            compile(&schema, &Select::default(), &[&exclude], Terminal::Count)
                .unwrap()
                .sql,
            r#"SELECT COUNT(*) AS "__count" FROM "item" WHERE NOT ("item"."active" AND "item"."active" IS NOT NULL AND "item"."name" IS NOT NULL)"#
        );
    }

    #[test]
    fn empty_in_folds_branches_and_removes_unused_binds() {
        let schema = schema(&[]);
        let select = Select::default();
        let never = || {
            group(
                false,
                false,
                vec![test(1, Op::Eq, 0..1), test(0, Op::In, 1..1)],
            )
        };
        let empty = compile(&schema, &select, &[&never()], Terminal::Count).unwrap();
        assert!(empty.sql.is_empty() && empty.binds.is_empty());
        let either = group(false, true, vec![never(), test(1, Op::Eq, 1..2)]);
        let all = group(true, false, vec![never()]);
        let empty_q = group(true, false, vec![]);
        let statement = compile(
            &schema,
            &select,
            &[&either, &all, &empty_q],
            Terminal::Count,
        )
        .unwrap();
        assert_eq!(
            statement.sql,
            r#"SELECT COUNT(*) AS "__count" FROM "item" WHERE "item"."name" = %s"#
        );
        assert_eq!(statement.binds, [(0, 1)]);
        let always = group(false, true, vec![test(1, Op::Eq, 0..1), all]);
        let statement = compile(&schema, &select, &[&always], Terminal::Count).unwrap();
        assert_eq!(statement.sql, r#"SELECT COUNT(*) AS "__count" FROM "item""#);
        assert!(statement.binds.is_empty());
    }

    #[test]
    fn string_lookups_cast_columns_and_bind_patterns() {
        let schema = schema(&[]);
        let filter = group(
            false,
            true,
            vec![
                test(1, Op::StartsWith, 0..1),
                test(1, Op::IContains, 1..2),
                test(1, Op::IExact, 2..3),
            ],
        );
        let statement = compile(&schema, &Select::default(), &[&filter], Terminal::Count).unwrap();
        assert_eq!(
            statement.sql,
            r#"SELECT COUNT(*) AS "__count" FROM "item" WHERE ("item"."name"::text LIKE %s OR UPPER("item"."name"::text) LIKE UPPER(%s) OR UPPER("item"."name"::text) = UPPER(%s))"#
        );
        assert_eq!(statement.binds, [(0, 0), (0, 1), (0, 2)]);
    }
}
